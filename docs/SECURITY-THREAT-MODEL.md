# Security threat model

Janus is local-first research software. It does not execute trades, holds no
broker credentials, and has no network service listening for inbound
connections. This document covers the three surfaces that do exist — the MCP
boundary, local data at rest, and the sharing/approval surface — and states
honestly which controls are live today.

**Status vocabulary.** Every row uses exactly one of:

- `implemented` — the control exists in shipped code and is exercised.
- `partial` — a control exists but does not cover the whole threat.
- `planned` — designed or backlogged, **not** shipped, protects nothing today.
- `not implemented` — no control exists.

`Status` reflects the code at the base this document was written against
(`54158d0`, the `main` this revision was verified against); every citation
below was re-checked against that tree. A planned control is never described as
preventing anything. The sharing surface (JAN-043) ships a local HMAC baseline,
not a cross-party identity system, and its rows below say so.

## Surface: MCP tools and resources

`core/janus/mcp/server.py` wraps `core/janus/mcp/service.py` in a `FastMCP`
server launched over stdio. 48 tools are registered (including two admin
approval tools); eleven resources are read-only. Since JAN-143 (#151) every
registration declares a scope in `core/janus/mcp/auth.py` and enforcement lives
in the service layer, so calling the service directly is denied as well.

| Threat | Impact | Mitigation | Status | Residual risk |
| --- | --- | --- | --- | --- |
| Any local process can call every MCP tool: the server has no authentication or authorization | Full read/write of the local store through the tool boundary; an actor can record theses and forecasts as the user | Per-caller tokens from `JANUS_MCP_TOKENS` with explicit `read`/`write`/`admin` scopes; a missing registry, missing token, unknown token, or expired token is denied (`core/janus/mcp/auth.py`; `docs/MCP.md`) | partial | Tokens are local environment data: a process that can set the server environment chooses its own token, and there is no transport encryption, OAuth/OIDC, or multi-tenant identity |
| Arbitrary file read through `janus_beliefbench_run`'s `scenarios_path` argument | Read any file the process can open | The resolved path must equal, or sit below, the configured `scenarios_root` (`service.py:172-176`) | implemented | The root defaults to the working directory, so any file below it is loadable; there is no size or schema limit on the scenario file |
| Write tools (`janus_thesis_create`, `janus_forecast_create`, `janus_forecast_settle`, `janus_review_debrief`) mutate the store without authorization | Forged or deleted research history | Writes are disabled unless `JANUS_MCP_WRITE_APPROVALS=1`; a write needs the `write` scope and an approval bound to caller, tool, canonical argument hash, and expiry; execution is exactly-once and an `admin`-scoped caller must decide (`core/janus/mcp/auth.py`, `core/janus/mcp/service.py`) | implemented | A write+admin caller can self-approve only when `JANUS_MCP_REQUIRE_SEPARATE_APPROVER=0`; the default requires a second caller (`self_approval_refused`, audited, approval not consumed), and the process log names the downgrade. Approvals and audit live in the same SQLite file, so direct SQLite edits are outside the control |
| Ledger tampering: a recorded forecast is meant to be immutable | Ex-post rewriting of predictions would destroy calibration evidence | The API has no update or delete path for a prediction; settlement only attaches an outcome (`core/janus/forecast/ledger.py:11-17`, `core/janus/memory/store.py:360-366`). Every prediction and outcome is appended to a SHA-256 audit chain with append-only triggers (`core/janus/memory/audit.py`, migration 9); `janus audit verify` recomputes the chain and compares live rows with the audited payloads (`docs/AUDIT-CHAIN.md`). `janus audit checkpoint --key` signs the head with Ed25519, so a published anchor detects a rewrite with only the public key (`core/janus/memory/audit_sign.py`) | implemented | The chain itself is unsigned: the same OS user can drop the triggers and rewrite the whole chain, and only a previously published anchor detects it. Rows written outside the ledger API and pre-migration rows are not chained; `--require-complete` is an opt-in scan. The `record_share`/`record_override` hooks are tested but not called by production code; they become live when JAN-043 wires the sharing surface |
| Resource disclosure: `janus://theses`, `janus://forecasts`, `janus://calibration` return full store contents | Leak of hypotheses and forecasts to any caller | Resources require an explicit scope, and a denied read is audited; the resource handlers reuse the scoped service methods (`server.py`, `service.py`). Since #493 the two row-list resources return one bounded page and mark a cut (`truncated`/`hint`), but the bound is a size limit, not a disclosure limit | partial | No per-resource redaction: a `read` caller still receives up to `default_limit` full records; field-level filtering is out of scope here |
| Denial of service / resource exhaustion: list tools and `janus_as_of_query` have optional or no limits, and a scenario file is loaded whole | Local process memory or CPU exhaustion | Bounded at the service layer (`core/janus/mcp/limits.py`): one page defaults to 200 rows, `limit` above `JANUS_MCP_MAX_LIMIT` (1000) is refused with `limit_out_of_range` rather than clamped, and file tools `stat` before opening so an input above `JANUS_MCP_MAX_TOOL_FILE_BYTES` (8 MiB) is refused with `payload_too_large` unread. Each override is validated at load (`LimitsConfigError` names the variable). Since #494 the authorizer also keeps a per-caller-id token bucket (`core/janus/mcp/ratelimit.py`, `JANUS_MCP_RATE_LIMIT_CALLS` / `JANUS_MCP_RATE_LIMIT_WINDOW_SECONDS`), consulted before the scope check; a refusal is `rate_limited` with an integer `retry_after_seconds` and still lands in `mcp_audit` | implemented | The budget is per caller and per process: a second process sharing the token gets its own bucket, a restart refills it, and there is still no concurrency quota |
| Untrusted tool output is fed to a reasoning model: observation text, theses and review notes are attacker-influenced data | Prompt injection against the assisting model | Software computes indicators, features, calibration and settlement deterministically; the model only reasons over returned data (`CONTRIBUTING.md`, "Principles" section; `docs/FORECASTING.md`, "LLM role" section). Since #495 served text is also scrubbed of format controls (bidi overrides, zero-width characters, control characters) with each removed code point replaced by U+FFFD, long fields are capped with an explicit marker, and every served record carries `provenance: stored|computed|mixed` (`core/janus/mcp/text.py`); the retrieval search/cite tools added in #923 go through the same helper since #939, so their hit `title`/`text` and citation `excerpt` are scrubbed, capped and marked; the consensus latest/revision/surprise and transcript-turn tools do so since #958; the feature catalog/resource and feature entry/values/history tools do so since #973 | partial | served text is scrubbed of format controls and marked; semantic prompt injection inside ordinary prose is not detectable here and is handled by the deterministic-software rule, not by a filter |
| Error messages can include absolute local paths | Minor information disclosure in logs or chat | Every non-authorization failure is reshaped by `core/janus/mcp/errors.py`: the configured roots and any remaining absolute path token (Unix or Windows) become `<path>`, the payload carries a stable `code` and a `correlation_id`, and the full text with the real path is logged at `DEBUG` under that id | implemented | Narrow claim: a caller that already has filesystem access can read the config. The CLI still prints the operator's own paths, because the operator typed them |
| Repudiation: a denied or executed tool call cannot be attributed after the fact | No evidence of who attempted a write or who approved it | Denials, decisions, executions and — since #424 — allowed reads append to `mcp_audit` with caller, tool, argument hash and approval id; SQLite triggers reject `UPDATE`, and reject `DELETE` except the guarded prune (`core/janus/mcp/auth.py`, migration 22). `JANUS_MCP_AUDIT_READS=off` suppresses allowed rows only, never denials | partial | read rows are bounded by `JANUS_MCP_AUDIT_MAX_ROWS` and pruned oldest-first; denials and decisions are kept; the table is still not hash-chained (JAN-148) |

**Open risks — MCP tools**

- MCP authentication and authorization now exist for the local stdio transport
  (per-caller tokens, scopes, approvals, audit), and per-caller stores are the
  default tool boundary (#421). They are not a hosted identity system: there is
  no OAuth/OIDC on the stdio transport, no transport encryption, and no
  OS-level multi-tenant isolation — a process running as the same OS user can
  open another caller's store file directly. The HTTP panel's `--team-tokens`
  file does accept an RS256 OIDC block with a local JWKS
  (`docs/MCP.md`). A caller holding both `write` and `admin` can self-approve
  only with `JANUS_MCP_REQUIRE_SEPARATE_APPROVER=0` (default requires a second
  caller).
- The ledger now has hash-chain evidence (`docs/AUDIT-CHAIN.md`), but the chain
  itself is not a signature: a same-user actor can drop the append-only triggers
  and
  rewrite the whole chain. Export checkpoints to a separate location when
  truncation or a rewrite must be detectable.
- The MCP audit trail is append-only at the database level but not hash-chained
  or signed, so deletion of the whole file or direct file edits remain outside
  the control.

## Surface: local data at rest

The store is a SQLite database under `$JANUS_HOME` (default `~/.janus`,
`config.py:46-60`). Settings and optional provider keys live in
`config.toml` or the environment (`config.py:18-26,155-200`). HTTP responses
and raw source documents may be cached on disk by `data/cache.py` and
`data/blob.py`.

Fitted model artifacts are a second local data location: `ModelRegistry`
(`core/janus/forecast/registry.py`) writes one canonical JSON document per
artifact to `$JANUS_HOME/models` (default `~/.janus/models`), named by the
SHA-256 of its content and written with an atomic replace. A read re-derives
that address, so an edited artifact is rejected as corrupt instead of used
silently; nothing signs the directory, though, so an artifact placed there by
the same OS user cannot be told apart from a locally fitted one
(`docs/DATA_MODEL.md`, "Model artifacts (files)").

| Threat | Impact | Mitigation | Status | Residual risk |
| --- | --- | --- | --- | --- |
| Provider API keys stored in plaintext in `config.toml` or the environment | Key theft, quota abuse, terms-of-service breach | Environment variables are preferred; `Settings` keeps keys out of `repr` and `redacted()` masks them in CLI output (defined in `core/janus/config.py`; surfaced by `janus config show` in `core/janus/cli.py`) | partial | No keychain or encryption; file permissions depend on the OS umask |
| The SQLite store is readable and writable by any process running as the user | Disclosure of research history; silent tampering with observations, forecasts and reviews | Free-text thesis/prediction/outcome fields are AES-256-GCM sealed under a per-store data key wrapped by the master key (`core/janus/memory/encryption.py`, `store.py`); `janus keys` reports/rotates keys and migrates plaintext rows with a backup | partial | Observation values, features, reviews and model artifacts stay plaintext; a process that can read the environment can read the KEK |
| Raw source documents in the blob store are readable on a copied disk, sync folder or backup | Licensed or personal payload disclosure | `EncryptedBlobStore` seals contents (`janus1.<key_id>.<nonce>.<ciphertext>`) while keeping the plaintext digest as the path; migration and rotation via `janus keys` (`docs/adr/0005-encryption-at-rest.md`) | implemented | Cache files remain plaintext; blob retention/deletion stays manual |
| Licensed market data cached on disk can be copied or redistributed | Terms-of-service breach | Documented policy: respect each provider's terms and do not redistribute licensed data (`SECURITY.md`); the repository ignores `*.db`, `/data/` and `*.parquet` (`.gitignore`) | partial | The cache has no provenance or expiry metadata and nothing enforces the policy |
| Provider credentials echoed in a failed fetch are persisted in the dead-letter row | Credential disclosure from a copied store file, export or backup | `IngestionScheduler._record_dead_letter` masks the error with `logging.redact()` before the INSERT, so the sequential and pooled paths share one masking point (`core/janus/data/scheduler.py`) | implemented | Rows written before this fix are not rewritten; a one-off scrub is a separate decision |
| Secrets committed to the repository | Credential leak in public history | `gitleaks` runs on every push to `main` and every pull request as a blocking job (`.github/workflows/security.yml:15-25`); `.env`, `*.pem` and `*.key` are ignored (`.gitignore`) | implemented | Pattern-based scanning misses novel secret formats; files copied outside the repository are not scanned |
| Environment variables (`JANUS_HOME`, `JANUS_CONFIG`, `JANUS_DB`) redirect reads and writes | An actor able to set the environment chooses which store the process opens | None; this is the local CLI configuration contract | not implemented | Accepted for a single-user local tool: the same actor already runs the process |

### Pre-fix dead-letter rows (one-off cleanup)

Before the write-path fix (`core/janus/data/scheduler.py`, #195), every
`ingestion_dead_letter.error` was stored verbatim, so rows written earlier may
contain provider credentials (`?api_key=…`, `Authorization: Bearer …`). The same
holds for **every export, backup, snapshot or copied SQLite file taken while
those rows existed** — copies are outside the store the command can reach.

A matched credential must be treated as **exposed**:

1. Revoke or rotate it first, recording who rotated, when, and the rotation
   reference. The scrub refuses to apply without that record in the archived
   report.
2. Find and delete or rewrite the copies (exports, backups, snapshots). A scrub
   of the live database **does not clean a copy taken yesterday**, and nothing
   in this repository can reach a copy already moved off the machine.
3. Then run the hygiene pass on the live store:
   `janus dead-letter scrub --dry-run --out report.json` (deterministic, writes
   nothing), review the report, and only then
   `janus dead-letter scrub --apply --report report.json --backup pre-scrub.bak`.
   Apply takes a SQLite backup, refuses a target that fails
   `PRAGMA integrity_check`, re-checks the row set inside the write lock,
   rewrites the reported rows in one transaction, and refuses to report
   success unless the number of rows actually updated matches the report. The
   backup restores to the pre-scrub bytes; `janus dead-letter drill` exercises
   that restore on a scratch store, never on a live database.
   Read the count as **`0 of N inspected rows`**, not as a bare zero: the
   report carries `rows_inspected` beside `rows_to_rewrite`, and only the pair
   distinguishes "inspected and clean" from "invisible to every rule".
   Delete `pre-scrub.bak` once the restore check passes: it contains the
   plaintext the scrub removes by design. The dry-run report and the rotation
   record stay as evidence; the report holds no plaintext, the backup does.
   The real scrub requires the service stopped, or an exclusive SQLite
   transaction: `store.locked()` is a thread lock, so a second *process*
   writing between the in-lock dry-run and the UPDATE would otherwise slip past
   both guards. Apply takes `BEGIN EXCLUSIVE` for that window and refuses when
   it cannot get it, rather than degrading. The required second dry-run is a
   control, not a formality.
   Same-id content drift is an audit-integrity failure, not a leak: masking is
   re-derived from the current content, so the secret is still masked; what
   breaks is that the archived report then describes text that was never
   masked.
4. Keep the dry-run report and the rotation record as evidence that the rewrite
   was the reviewed one. The real-store run is gated on the scrub's own
   fixtures: no live `--dry-run` or `--apply` until the report-hardening tests
   (insert-after-check, delete-after-check, unsound backup) are green. The operator runs the apply; a developer branch does
   not touch a real store.

Masking the value does not undo the disclosure: this section is a statement of
what is known, where it may still exist, and what an operator must do — it does
**not** claim those rows are clean.

**Open risks — local data at rest**

- The listed free-text fields and blob contents are sealed (ADR 0005), and the
  audit chain gives tamper evidence for predictions and outcomes today
  (`docs/AUDIT-CHAIN.md`); the share/override hooks exist and are tested but are
  not called in production until JAN-043 wires the sharing surface. Observation
  values, features, reviews and model artifacts are still plaintext, and the
  chain is detection, not a signature.
- Cache files remain raw provider payloads; blob retention and deletion policy
  is manual. `janus keys status` reports unsealed blobs but does not delete
  them. Blob filenames stay the plaintext SHA-256, so a holder of a candidate
  document can confirm whether it is in the store; content addressing is kept
  deliberately.
- The threat model does not cover the operating system, disk encryption, or
  backups; those are the workflow owner's responsibility.

## Surface: sharing and approvals

`core/janus/share/` implements an approval-first baseline. A share request is
created as `pending`, carries its `as_of`, snapshot hash and request id, and
returns an `ApprovalCard`. Approval is a single guarded update
(`WHERE id = ? AND status = 'pending'`), signs a canonical envelope with
HMAC-SHA256, records an append-only `share_audit` row, and stores the envelope.
The signed body includes the request id, kind, as-of, snapshot hash, payload
hash, payload, and the approver identity/time, so an envelope cannot be moved
to another request or made to claim another approver. Verification requires the
expected request id. The CLI exposes `janus share request|approve|reject|list|verify|accept`,
and the file gate below exposes the gate subcommands; the secret comes from
`JANUS_SHARE_SECRET` and is never stored in the repository.

The file-based bundle path is the asymmetric one and is pinned by tests: a
`BundleRequest` carries `spec_version`, a nonce and an expiry, is signed with the
operator's Ed25519 identity (`core/janus/share/keys.py`, seeded by RFC 8032
vectors in `tests/test_share_keys.py`), and the trust anchor is the *fingerprint*
— a trusted-keys file that carries the right raw key under another label is
`unknown_signer`, not `valid` (`core/janus/share/signing.py`). The gate
(`core/janus/share/flow.py`) only signs a request that is approved and unexpired,
a rejection deletes the request and writes no bundle, and every transition is one
compact JSON line in an append-only, fsynced audit log
(`core/janus/share/audit.py`). That log is also the replay store: an accepted
nonce cannot be accepted twice. The CLI surface is `janus share gate
request|approve|reject|sign|accept`, with exit codes `2` refused gate, `3`
unknown signer and `4` bad signature, expired, revoked, replayed or snapshot
mismatch.

| Threat | Impact | Mitigation | Status | Residual risk |
| --- | --- | --- | --- | --- |
| `janus team audit export` crosses the tenant boundary and copies every caller's audit trail into one operator artifact | One document is a complete activity record for every caller, a better target than any one store, and a leak would expose approval metadata across tenants | `janus team audit export` reads each foreign store through `file:…?mode=ro` with `uri=True` (`core/janus/team_export.py:57-67`) and never calls `open_store`, so it cannot create, migrate or write a store; it projects `argument_hash` rather than tool arguments (`:90`, `:102`); `_label()` resolves each caller workspace-relative and falls back to `stores/<name>` for a store outside the workspace, so no absolute filesystem path leaves the process (`:116-127`); the aggregate and manifest are written through `team.write_json` → `_atomic_write` at owner-only permissions (`:195`, `core/janus/team.py:121-125`) | partial | Nothing enforces that the export is stored or shared under the same handling rules as the stores it projects, and the single aggregate is a better target than any one of them |
| A shared bundle is modified in transit or at rest | The recipient reasons over forged history | Canonical payload hash plus HMAC-SHA256 signature, checked by `ShareSigner.verify`, bound to the request id | implemented | Symmetric HMAC is only as strong as secret distribution |
| Sender or recipient identity is spoofed | A recipient trusts a bundle from the wrong party | Bundle path: Ed25519 signature plus a fingerprint-pinned trust anchor; the carried fingerprint must be derived from the signing key. HMAC path: envelope carries `identity.key_id` and `approval.approved_by` is inside the signature | implemented (bundle) / partial (HMAC) | No published key directory or bot-social handle binding yet; HMAC is symmetric |
| An old, previously valid envelope is replayed | Stale or withdrawn forecasts are presented as current | Bundle path: 24h `expires_at` plus a nonce and an append-only accepted-nonce log, so a second `accept` returns `replayed`; sign refuses an expired approval. The nonce check and the `accepted` line it authorises are one critical section under an exclusive `flock` on `<log>.lock`, so concurrent accepts cannot both see the nonce as absent. HMAC path (#460): `build_envelope` signs a `nonce` (uuid4 hex) and an `expires_at` (24h `APPROVAL_WINDOW`, strictly after `approved_at`), `ShareSigner.check` returns `valid`/`expired`/`invalid_signature`/`malformed` with the signature checked before the clock, and `ShareService.accept` writes the nonce into `share_nonce` (`nonce` primary key, `BEFORE UPDATE`/`BEFORE DELETE` abort triggers) in the same transaction as its `share_audit` `accepted` row — so a second accept is `replayed`, including across processes, and denials write nothing. | implemented | The HMAC nonce store is local SQLite, so the same OS user can drop the triggers and rewrite it, exactly like the audit chain; a log deleted on the bundle side loses the same store. An envelope issued before #460 has no nonce and is refused as `malformed`, so it has to be re-issued rather than accepted once more |
| A revoked HMAC key id or signer fingerprint still signs an acceptable envelope | Withdrawn or compromised bot-social keys keep producing accepted forecasts | HMAC path (#934): `share verify --revoked FILE` / `share accept --revoked FILE` take a caller-supplied JSON array of revoked key ids; `ShareSigner.check` returns `revoked` after the signature and `payload_hash` verify and before the nonce and approval-clock checks (so a forged signature stays `invalid_signature`, while expired+revoked is `revoked`), and `ShareService.accept` returns that denial before writing `share_nonce` or `share_audit`. `share accept` prints `revoked: ...` and exits 4; a bad `--revoked` file exits 2 without opening the store. Bundle path (#931): `share gate accept --revoked FILE` takes a JSON array of 16-character lowercase hex signer fingerprints; `verify_bundle` validates the set and checks the bundle signer fingerprint after the structure, trusted lookup, signature and payload/sender invariants and before the expiry check (so a forged signature stays `invalid_signature`, an untrusted signer stays `unknown_signer`, and expired+revoked is `revoked`), and `accept`/`accept_file` return that denial before the audit critical section, so no `accepted` line or nonce is written and the same bundle stays acceptable once the signer is removed from the revoked list. `gate accept` prints `revoked: ...` and exits 4; a missing, unreadable or malformed `--revoked` file exits 2 before verification with no write. Both `--revoked` loaders read at most 1 MiB (`cap + 1` bytes) before JSON parsing, so a larger file is refused with exit 2 naming the size limit and no audit/nonce write. | implemented (HMAC + bundle paths) | Revocation is caller-supplied local input, with no signed list, distribution or expiry mechanism; a caller who omits `--revoked` gets the previous behaviour. |
| An approval is bypassed or raced | A change that should need sign-off is applied anyway | Bundle path: `sign_approved` refuses unless the request is in `.approved/` and unexpired; a second decision raises; a rejection writes no bundle. `approve` writes a signed approval stamp (`.approved/<id>.approval.json`, `core/janus/share/approval.py`) binding the request id, nonce, snapshot hash, approver, decision time, expiry and any self-approval override, and `sign_approved` requires that stamp; `janus share gate accept --approval PATH` verifies the stamp's signature, expiry and bindings when `--approval` is passed (without it, acceptance keeps its previous behaviour). HMAC path: one `UPDATE ... WHERE status = 'pending'` | implemented (bundle) / partial (HMAC) | A local process can still write `.approved/<id>.json` and its approval stamp by hand; the signature then names the operator's own key, and `gate accept` without `--approval` does not verify the stamp |
| The audit trail is edited or deleted | The local record of who approved what is unreliable | Bundle path: append-only JSONL, `O_APPEND` + fsync per line, `O_NOFOLLOW` and `0600` so a planted link cannot redirect an append; every transition's append takes the same `flock` as the replay check, so a `requested`/`approved`/`rejected`/`signed` line cannot land inside another process's tail repair; bundles and requests are written `mkstemp` + `os.replace` at `0600` in `0700` directories. HMAC path: `share_audit` has `BEFORE UPDATE`/`BEFORE DELETE` triggers that abort | implemented | Neither log is a signed ledger; a same-user process can truncate the JSONL file |
| Sharing leaks licensed data or provider keys | Terms-of-service breach or credential leak | Two boundaries, in order. Licensing: `guard_outbound()` refuses a payload whose named sources are not exportable. Credentials: `core/janus/share/redact.py` refuses a payload carrying a credential-shaped field before the `share_request` INSERT and again before `approve()` signs, under four closed rules — key name (`api_key`, `token`, `client_secret`, `x-api-key`, `*_api_key`, …), a value equal to or containing a configured provider value, a known token shape (GitHub, OpenAI, AWS, Slack, PEM), and nothing else. The refusal names paths, never values, and leaves no `share_request` row and no `share_audit` event | implemented (payload boundary) / partial (delivery) | The rules are name- and shape-based, so an unlabelled secret with no recognisable shape and no matching configured value still passes; the signature covers whatever was let through |

**Damaged audit log — documented recovery, never automatic.** The log is the
only copy of the accepted nonces, so the tool refuses to rewrite it. Two damage
shapes are detected and named rather than silently truncated: a raw NUL in a
line (the `2bd9f2c0` splice joined two records with one; the writer never emits
a NUL) and a line that parses as JSON but is not an audit record (`at`,
`event`, `request_id` and `actor` must be strings). A spliced log is repaired on
a **copy**, only when every NUL-separated part parses as a record, and the
recovered file is written `0600` under a new name — never in place:

```python
import os, shutil
from pathlib import Path
from janus.share.audit import split_nul_splice

log = Path("~/.janus/share/audit.jsonl").expanduser()
copy = log.with_name(log.name + ".copy")
shutil.copy2(log, copy)                      # copy first; never rewrite in place
parts: list[bytes] = []
for line in copy.read_bytes().split(b"\n"):
    split = split_nul_splice(line)           # None unless every part is a record
    parts.extend(split if split is not None else ([line] if line else []))
recovered = log.with_name(log.name + ".recovered")
descriptor = os.open(recovered, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "wb") as handle:
    handle.write(b"\n".join(parts) + b"\n")
# Check a bundle that was mid-append returns "replayed" against the recovered
# file before replacing the original. A spliced line carries no checksum, so a
# non-record half cannot be recovered and must be reported, not guessed.
```

A torn **first** record is different: its nonce bytes never reached disk, so it
**cannot be repaired** — remove the log by hand to start a new replay store, and
treat any bundle that was mid-append as unverified (it may be accepted again).
Deleting a replay store is an operator decision with a security consequence; no
command performs it.

**Open risks — sharing and approvals**

- The HMAC signer is a local baseline, not a cross-party identity system. Do not
  describe a verified envelope as proof of a remote human identity.
- Replay protection is implemented on both paths. The signed-bundle path relies
  on the bundle nonce plus the append-only accepted-nonce log; the HMAC envelope
  path relies on the signed `nonce` and 24h `expires_at` checked by
  `ShareSigner.check` (`core/janus/share/signing.py:96-150,157-237`) with the
  nonce recorded in `share_nonce` by `ShareService.accept`
  (`core/janus/share/service.py:288-344`); the matching replay row is
  `docs/SECURITY-THREAT-MODEL.md:191` in the table above. The remaining limits
  are that both replay stores are local and the HMAC nonce store is local
  SQLite, which is not cryptographically trusted: the same OS user can drop the
  triggers and rewrite it (deleting the bundle log loses its nonces), and an
  envelope issued before #460 has no nonce and is refused as `malformed`.
  The HMAC path has explicit key-id revocation through `--revoked FILE` on
  `share verify`/`share accept` (checked after the signature, before any nonce
  write, exit 4), and the signed-bundle path has signer-fingerprint revocation
  through `share gate accept --revoked FILE` (#931; checked after the signature
  and payload/sender invariants, before the expiry check and before the audit
  critical section, exit 4). Both `--revoked` loaders read at most 1 MiB before
  parsing and refuse larger files with exit 2 without writing. Both are only as
  current as the caller's local list.
- Any future asymmetric signer must keep the same envelope fields (request id,
  approver, approval time) and update this document in the same change; the
  signature must never be reduced to a payload-only attestation.
- The MCP boundary and the sharing boundary must not share an implicit trust
  channel: a bundle received from another party is untrusted input.

## Cross-cutting controls

| Control | Where | Status | Note |
| --- | --- | --- | --- |
| Secret scanning | `gitleaks`, `.github/workflows/security.yml:15-25` | implemented | Blocking; runs on push to `main` and on pull requests |
| Dependency audit | `pip-audit`, `.github/workflows/security.yml:27-47` | partial | Blocking inside the `Security` workflow: the job exports the locked dependency set (`uv export --locked`) and audits it with a pinned scanner, so a finding fails the run. `uv.lock` is committed and every job installs with `uv sync --locked`. It does not block a merge, because `dependency audit` is not a required context (`#488`) |
| Component inventory | `scripts/generate_sbom.py`, advisory `sbom` job | implemented (CycloneDX subset) | Python entries are resolved from `uv.lock` (`--python-lock`, `janus:version_source = "lockfile"`) and npm entries from `dsh-plugin/package-lock.json`; the SBOM digest is recorded in the manifest and checked by `release verify`. The job is advisory in CI, but the release workflow generates and verifies it before publishing |
| Dependency updates | `.github/dependabot.yml` | implemented | Weekly for pip, npm and GitHub Actions; `open-pull-requests-limit: 5` per ecosystem is a ceiling, not the current count |
| Static analysis / fuzzing | `ruff check --select S` over `core/janus` and `scripts`: `make sast` and the blocking `static-analysis` job | implemented (SAST) | A bandit-shaped pattern pack, not taint analysis: it cannot follow a value across functions, so it does not replace review. Every suppression carries a written per-line reason, and `tests/test_sast_gate.py` keeps the job and the make target on one pinned command. The job is red-on-failure and visible, but not a required context in branch protection yet (`#461`). Fuzzing is still not implemented. |
| Reproducible builds | `uv.lock`, `SOURCE_DATE_EPOCH`, the two-build step in `.github/workflows/ci.yml` | implemented (Python) | The lockfile pins the resolved set, and the `build` job builds twice from the same tree and refuses differing digests. The documented exception is a different runner, Python, or build backend: the check is same-environment reproducibility, and there is no remote build attestation |
| Release artifact forgery | `janus release sign-asym` / `verify --sig-asym`, `core/janus/release_asym.py` | implemented | RSASSA-PKCS1-v1_5 / SHA-256 over the manifest file bytes, standard library only; the public key is published and the private key is never committed. The HMAC envelope remains the local baseline. No key directory or automatic rotation: a compromised key is revoked by publishing a new key and re-signing the tag |

The dependency policy behind this table is in `SECURITY.md`.
