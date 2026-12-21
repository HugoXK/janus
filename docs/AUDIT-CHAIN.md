# Tamper-evident audit chain

Janus records what it believed before an outcome was known. The audit chain is
the second lock on that record: every prediction, settled outcome, share and
override can be committed to an append-only SHA-256 hash chain, and a later
verification detects a deleted row, a rewritten row, or a settlement pointer
that was moved to another outcome.

It is research tooling. It is not advice and it is not a trading or execution
path.

## What is chained

| Kind | Written by | Source checked on verify |
| --- | --- | --- |
| `prediction` | `PredictionLedger.record` | `prediction` row (immutable fields; `outcome_id` excluded) |
| `outcome` | `PredictionLedger.settle` | `outcome` row plus the `prediction.outcome_id` back-pointer |
| `share` | `AuditChain.record_share` (JAN-043 boundary) | audited payload only |
| `override` | `AuditChain.record_override` | audited payload only |

Each entry stores `seq`, `kind`, `ref_id`, `recorded_at`, a canonical JSON
payload, `prev_hash` and `entry_hash`. `entry_hash` is SHA-256 over the six fields `seq`, `kind`, `ref_id`,
`recorded_at`, `prev_hash`, `payload_json`, each framed as
`<length>:<value>` and concatenated (no delimiter can be forged by a field
value). `payload_json` is compact, key-sorted JSON (`sort_keys=True`,
separators `(",", ":")`). The first entry links to `GENESIS = "0" * 64`.

That framing is **part of the on-disk format**, not an implementation detail:
the same rows hashed with a different framing would look like tampering. The
store therefore records `chain_format_version = 1` in `audit_meta` (migration
15), and `verify`, `export` and `verify_export` compare it before hashing.
Changing the framing requires a new version number, a migration, and a
compatible reader; a mismatch raises `UnsupportedChainVersionError`.

## Verification

```sh
janus audit verify --db ~/.janus/janus.db
janus audit export --out audit-2026-11-28.json
janus audit verify --db ~/.janus/janus.db --checkpoint audit-2026-11-28.json
```

`verify` recomputes every hash, checks sequence continuity, and compares each
chained source row with the payload that was audited. `--require-complete` also
scans `prediction` and `outcome` for rows that have no audit entry. It opens an
existing store read-only: a missing store or one whose schema is behind the
running build is refused with `store_unavailable` (exit 1), without creating or
migrating the store.

## Off-machine anchors {#anchors}

`export` and `--checkpoint` detect truncation only while the checkpoint lives
somewhere the store cannot rewrite. `audit checkpoint` closes that gap by
signing the head with Ed25519 and writing a small anchor a verifier can check
with only a public key:

```sh
# The release job holds the private key; it never enters the store.
janus audit checkpoint --db ~/.janus/janus.db --out audit-anchor.json \
  --key release-ed25519.pem --key-id release-2026

# An auditor needs only the published public key.
janus audit verify --db ~/.janus/janus.db \
  --checkpoint audit-anchor.json --public-key release-ed25519.pub.pem
```

An anchor is JSON with `version`, `algorithm`, `key_id`, `signed_at`, the
`checkpoint` object and a base64 `signature`. The signature covers the canonical
JSON of the other five fields, so changing the head, the key id or the signed-at
time fails with `anchor_signature_mismatch`. `audit anchor --source <export>`
re-signs a checkpoint that was produced earlier, which lets an operator anchor an
export after the fact without re-reading the store.

The key can be a PEM PKCS#8 private key, a raw 32-byte Ed25519 seed, or a path in
`JANUS_AUDIT_KEY`; the public key is PEM or raw. Only Ed25519 is accepted — a key
of another type is refused by name. `--as-of` on `audit checkpoint` anchors a
prefix, so a head that existed on a disputed day can be signed later without
committing to rows appended since.

An anchor is not a timestamp authority. It proves that the holder of the private
key signed this checkpoint; a verifier that needs "not before" freshness must
combine it with an external timestamp or an object-storage immutability policy.

### Scheduled anchors {#scheduled-anchors}

`config/schedule.toml` may also carry an optional `[audit_checkpoint]` table
with `at`, `timezone`, `out` and an optional `key_id`. The outside scheduler can
preview or sign from it:

```sh
janus audit checkpoint --schedule config/schedule.toml --dry-run
janus audit checkpoint --schedule config/schedule.toml --key release-ed25519.pem
```

`out` resolves relative to the schedule file unless it is absolute. `--dry-run`
needs no key, writes nothing and reports the head (`count`, `head_seq`,
`head_hash`), `out`, `as_of` and the resolved timezone. Every run logs one
`audit_checkpoint_run` event carrying `at`, `as_of`, `head_seq`, `head_hash`,
`count`, `out`, `timezone` and `dry_run`; `timezone` is empty on the legacy
`--out` path. The key file path is deliberately **not** in the
table: supply `--key` or `JANUS_AUDIT_KEY`, and `--key-id` wins over the table's
`key_id`. A missing schedule/table or non-regular schedule path, a malformed
`at` (a trailing newline is not part of `HH:MM`) or `timezone`, an empty
`out`/`key_id`, an `out` containing a NUL byte, or any unknown key (including
`key`) is a usage error (exit 2) before the store or output file is touched.

`--as-of <T>` verifies only the contiguous prefix recorded at or before `T`, and
the reported `count`, `head_seq` and `head_hash` are that prefix's head, not the
global one — a row appended (or tampered with) after the cut cannot change what
the record said on the day. The two stronger modes are refused with it rather
than quietly reinterpreted: `--checkpoint` commits a head and comparing it with
a prefix head is meaningless, and "complete" has no defined meaning on a prefix.
Both combinations exit 2 naming both flags. Failures are typed exceptions, not
a boolean:

| Error | Meaning |
| --- | --- |
| `ChainGapError` | a sequence number is missing: a row was deleted |
| `EntryHashError` | a stored entry no longer matches its recomputed hash, or the chain does not link |
| `SourceDriftError` | the live prediction/outcome row (or settlement pointer) differs from the audited payload |
| `SourceMissingError` | an audited source row was deleted |
| `CheckpointMismatchError` | the chain no longer matches an exported checkpoint, e.g. the newest rows were truncated |
| `UnsupportedChainVersionError` | the store or export uses a chain format this build does not read |
| `DuplicateEntryError` | the same `(kind, ref_id, payload)` event is already chained |
| `AuditExportError` | an export is missing, over 50 MiB, not JSON, structurally malformed, or has an unknown export version |

`AuditChain.verify_export(path)` verifies an exported file offline, without a
store. It caps the file at 50 MiB before reading, type-checks the version,
entries and checkpoint, and raises a typed `AuditError` subclass for malformed
input instead of `KeyError`/`TypeError`. It proves internal consistency of the
file and its checkpoint; it cannot compare against live rows.

## Backfill and idempotency

Rows written before migration 9 have no audit entry. `janus audit backfill`
chains them after the fact:

```sh
janus audit backfill --db ~/.janus/janus.db --dry-run --json
janus audit backfill --db ~/.janus/janus.db
janus audit verify --db ~/.janus/janus.db --require-complete
```

- **Order.** Candidates are ordered by `(source timestamp, kind, ref_id)`, so
  two stores with the same rows produce the same chain, independent of SQL
  iteration order. On a store with encryption at rest the sealed fields carry
  per-store nonces, so two encrypted stores agree on the order and on the
  idempotency keys but not on the entry hashes; determinism of the hashes is a
  property of the plaintext store. `prediction` uses `created_at`; `outcome` uses
  `realized_at`. A candidate older than the current head is stamped one
  microsecond after it so `entries(as_of=...)` stays a contiguous prefix; only
  the attestation time moves, never the audited payload.
- **Trust boundary.** A backfilled entry attests to the live source row at
  backfill time, not to what the row said before. History before the backfill
  has weaker guarantees than a row chained inside the ledger transaction.
  Back up the database before the first run.
- **Resumable.** The `backfill_started_at` marker is committed before the first
  append; every entry is committed individually. An interrupted run leaves a
  verifiable prefix and a re-run appends only the remaining rows. A completed
  re-run is a no-op (zero appended, all rows reported as skipped).
- **Idempotency.** Migration 16 adds `audit_event(event_key, seq, kind,
  ref_id)`, where `event_key` is the SHA-256 of canonical
  `(kind, ref_id, plaintext payload)`. A second append of the same event raises
  `DuplicateEntryError` naming the existing `seq` instead of creating a second
  entry. The key covers the plaintext event, not the stored body: on an
  encrypted store every seal draws a fresh nonce, so keying the ciphertext
  would let the same event through twice. Legacy entries are indexed lazily the
  first time a store appends — sealed fields are unsealed to rebuild the same
  key — so a store upgraded from an earlier build gets the guard without
  re-chaining.

`audit backfill --json` emits `{status, dry_run, appended, skipped, count,
skipped_count, backfill_started_at, head_seq, head_hash}`; a dry run computes
the same plan without writing the chain or the marker.



- `recorded_at` is normalized to UTC and is the time Janus appended the event.
  Predictions use the prediction's `created_at`; outcomes use append time.
- `AuditChain.entries(as_of=...)` and `checkpoint(as_of=...)` return a
  **contiguous** prefix: they stop at the first entry recorded after `as_of`.
  Ordering is sequence order, not timestamp order, so a backdated entry cannot
  punch a gap into an exported prefix. A backdated entry appended after the
  stopping point is excluded until the next export.
- The export carries `"version": 1` and `"chain_format_version": 1`;
  `verify_export` rejects unknown versions and malformed structure with typed
  errors.
- The chain entries live in schema migration **9** (`audit_chain`); the
  chain-format marker lives in migration **15** (`audit_meta`) and the
  idempotency index in migration **16** (`audit_event`). Databases created
  before them are migrated on first open; pre-existing rows stay unaudited
  until `janus audit backfill` is run.

## Determinism

For a fixed `(seq, kind, ref_id, recorded_at, payload, prev_hash)` the hash is
byte-identical across runs and machines. Payloads are canonicalized before
hashing and storage, so dict ordering does not matter. The audit entries of the
same event sequence verify to the same head hash; the chain does not depend on
wall-clock ordering.

## Limits (read before relying on it)

- **No signature.** The chain proves internal consistency. A process that can
  write the SQLite file can also drop the triggers and rewrite history; it
  would have to rewrite every following entry to keep verification green, which
  is detectable once a checkpoint exists outside that process.
- **Tail truncation needs an external checkpoint.** Deleting the newest rows
  leaves a shorter, self-consistent chain. Export a checkpoint on a schedule and
  pass it back with `--checkpoint`.
- **Not encryption.** The store is still plaintext and readable by the same OS
  user. The chain detects modification, not disclosure.
- **Observations, theses and reviews are not chained.** Only the four kinds
  above are in scope for JAN-148.
- **Rows written around the ledger API are not chained.** The ledger writes the
  source row and its audit entry in one transaction, so a failed append rolls
  back both. But a direct `INSERT` through the store, or a row that predates
  migration 9, has no entry; a plain `verify` checks chained rows, not
  completeness. Run `janus audit backfill` to chain pre-migration rows, and use
  `--require-complete` when the store is expected to contain only
  ledger-written or backfilled rows.
- **Append-only triggers are defence in depth**, not a security boundary. They
  stop accidental updates and deletes; they do not stop an actor who can run
  arbitrary SQL.

## Operational cost

Verification is O(n) in the number of chained entries: one hash per entry plus
one indexed read of the source row for predictions and outcomes.
`--require-complete` adds one full scan of `prediction` and `outcome`. Exports are
proportional to the prefix size. There is no background job; run
`janus audit verify` after a settlement batch, and export a checkpoint before
long-running research, backups, or sharing a bundle.

## Python surface

```python
from janus.forecast.ledger import PredictionLedger
from janus.memory.audit import AuditChain

ledger = PredictionLedger(store)      # appends prediction/outcome entries
chain = AuditChain(store)
report = chain.verify()               # raises typed errors
checkpoint = chain.export("audit.json")
```

`record_share` and `record_override` are the audit boundary for the sharing and
approval surfaces; they accept a `ref_id` and a JSON payload, so they do not
depend on JAN-043 shipping first.
