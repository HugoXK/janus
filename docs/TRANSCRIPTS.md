# Earnings-call transcripts

Transcripts enter Janus as point-in-time evidence, not as a live feed. One JSON
file is one call; the importer derives a content-addressed id, stores speaker
turns with a citation locator, and answers as-of queries by speaker or section.

Research tooling only. No advice, no execution path.

## Input format

```json
{
  "entity_id": "ACME",
  "source": "manual",
  "published_at": "2026-02-01T13:00:00+00:00",
  "turns": [
    {"section": "prepared", "speaker": "CEO", "role": "ceo", "text": "..."},
    {"section": "qa", "speaker": "Analyst A", "role": "analyst", "text": "..."}
  ]
}
```

`entity_id`, `source`, `published_at` and a non-empty `turns` list are required.
Every turn needs `section`, `speaker` and `text`; `role` is optional. Timestamps
must carry an offset — a naive `published_at` is rejected, not guessed.

## Ids and provenance

- `payload_hash` is SHA-256 over canonical JSON of
  `{version, entity_id, source, published_at, turns}`. The transcript id equals
  that hash, so the same content imported twice is one row (idempotent).
- `blob_hash` currently equals `payload_hash`: the importer hashes the payload
  it was given. The column exists so a future blob import can record the stored
  document's hash without a schema change; the source string is kept so an
  operator can find the original file.
- Each turn stores `locator` (`turn=<ordinal>;section=<section>`, with `\` and
  `;` inside a section backslash-escaped) and `excerpt_hash` (SHA-256 of the
  normalized text), so a quote can be tied back to the exact turn.
- `observed_at` is the import time and is stable on re-import: the first import
  wins, and a later re-import returns the stored call.

## Query contract

```sh
janus transcript import call.json
janus transcript turns ACME --as-of 2026-02-01T14:00:00+00:00 --speaker cfo
janus transcript turns ACME --as-of 2026-02-01T14:00:00+00:00 --mode observed
janus transcript turns ACME --as-of 2026-02-01T14:00:00+00:00 --section qa --json
```

- `mode` selects the clock. `published` (the default) filters
  `published_at <= as_of` — what the world could have known. `observed` filters
  `observed_at <= as_of` — what this system had actually ingested. A call
  published before `as_of` but imported after it is returned by `published`
  mode and excluded by `observed` mode; there is no single `as_of` answer, so
  the mode is explicit rather than implied.
- Ordering is deterministic: the selected timestamp, transcript id, then turn
  ordinal.
- Speaker and section filters are case-insensitive.
- **Missing transcript is an error.** If the entity has no call at or before
  `as_of`, `TranscriptNotFoundError` is raised and the CLI exits 1 with a
  message instead of printing an empty list. A filter that matches nothing
  inside an existing call is a legitimate empty result.
- SQLite foreign keys cascade turns when a transcript row is removed; the only
  delete path is the explicit prune below, not automatic expiry.

## Pruning transcripts

`janus transcript prune --before T [--entity ID] [--dry-run] [--json]` is the
only delete path. `--before` is required and timezone-aware (naive or
unparseable exits 2), normalised to UTC. A call is deleted only when **both**
`published_at` and `observed_at` are strictly earlier than the cut; a call
published or first observed at or after it is retained. Matching `transcript`
and `transcript_turn` rows are removed in one transaction (cascade plus explicit
turn deletes), touching no other table. `--dry-run` returns the same counts
with zero writes; `--entity ID` scopes the prune (blank ids exit 2); no match
exits 0 with zero counts and a second prune is a no-op. This is an explicit
operator cut, not observation retention: observation retention still does not
expire transcripts, and re-importing a pruned payload stores a new
`observed_at`.

## Limits and cost

- One JSON document per call; no HTML/PDF parsing and no speaker diarization.
  The source pipeline is responsible for turning audio or filings into turns.
- Text is stored verbatim; redaction and retention rules apply to observations,
  not to these tables. Treat transcripts as sensitive research data, and use
  `janus transcript prune` for an explicit retention cut.
- Import is O(turns) with one index-backed query per lookup; storage is
  proportional to the transcript text plus the 64-byte hashes.
- Schema migration **13** (`transcript`, `transcript_turn`). No existing table is
  rewritten, so an upgrade is additive.
