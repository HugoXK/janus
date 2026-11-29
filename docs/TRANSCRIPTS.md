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
- `blob_hash` records the same content hash for the raw document; the source
  string is kept so an operator can find the original file.
- Each turn stores `locator` (`turn=<ordinal>;section=<section>`) and
  `excerpt_hash` (SHA-256 of the normalized text), so a quote can be tied back
  to the exact turn.
- `observed_at` is the import time and is stable on re-import: the first import
  wins, and a later re-import returns the stored call.

## Query contract

```sh
janus transcript import call.json
janus transcript turns ACME --as-of 2026-02-01T14:00:00+00:00 --speaker cfo
janus transcript turns ACME --as-of 2026-02-01T14:00:00+00:00 --section qa --json
```

- `as_of` filters `published_at <= as_of`; a call published later is not
  knowable and is excluded.
- Ordering is deterministic: `published_at`, transcript id, then turn ordinal.
- Speaker and section filters are case-insensitive.
- **Missing transcript is an error.** If the entity has no call at or before
  `as_of`, `TranscriptNotFoundError` is raised and the CLI exits 1 with a
  message instead of printing an empty list. A filter that matches nothing
  inside an existing call is a legitimate empty result.
- SQLite foreign keys cascade turns when a transcript row is removed; nothing
  in the CLI deletes transcripts.

## Limits and cost

- One JSON document per call; no HTML/PDF parsing and no speaker diarization.
  The source pipeline is responsible for turning audio or filings into turns.
- Text is stored verbatim; redaction and retention apply to observations, not to
  these tables. Treat transcripts as sensitive research data.
- Import is O(turns) with one index-backed query per lookup; storage is
  proportional to the transcript text plus the 64-byte hashes.
- Schema migration **13** (`transcript`, `transcript_turn`). No existing table is
  rewritten, so an upgrade is additive.
