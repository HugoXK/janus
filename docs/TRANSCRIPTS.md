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
- `blob_hash` is the SHA-256 of the original document stored in the blob store
  when `--document` is supplied, and otherwise equals `payload_hash` because no
  separate document was stored. `payload_hash` and `id` never change: the
  payload still addresses the normalized transcript, while the source string is
  kept so an operator can find the original file.
- Each turn stores `locator` (`turn=<ordinal>;section=<section>`, with `\` and
  `;` inside a section backslash-escaped) and `excerpt_hash` (SHA-256 of the
  normalized text), so a quote can be tied back to the exact turn.
- `observed_at` is the import time and is stable on re-import: the first import
  wins, and a later re-import returns the stored call.

## Storing the original document

```sh
janus transcript import call.json --db janus.db --document raw-call.pdf
janus transcript import call.json --db janus.db --document raw-call.pdf --blob-root /path/to/blobs --json
```

`--document PATH` stores the raw file bytes (any format; stored, not parsed) in
the content-addressed blob store under `--blob-root` (default:
`<JANUS_HOME>/blobs`, the same root `janus blob` uses) and records the
document's SHA-256 as the row's `blob_hash`; identical bytes share one blob
file. Without `--document`, behavior is unchanged: `blob_hash == payload_hash`,
no blob is written, and the output/row are identical to the payload-only path.
`--blob-root` must be a non-empty directory path (empty exits 2 naming the flag).

- **Idempotency and conflicts.** Re-importing the same transcript id with the
  same `blob_hash` (including both default) returns the existing row unchanged,
  preserving its original `observed_at`; identical document bytes store one
  blob. A different `blob_hash` for an existing id (changed document bytes, or
  one import used `--document` and the other did not) exits 2 naming the
  transcript id and both digests, leaving the row and existing blob unchanged.
  The conflict is checked before a new blob is written; a concurrent insert
  race that produces a digest mismatch exits 2 without altering the stored row.
- **Input errors.** Missing, unreadable, directory, zero-byte, or empty
  `--document` exits 2 naming `--document`, writing no row and no blob.
- **Blob GC.** `janus blob gc` keeps a blob referenced by a transcript row
  (`blob_hash`) as well as by an observation (`raw_hash`); only genuinely
  unreferenced blobs are deleted under the existing grace window.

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

## MCP read path

`janus transcript turns` also has a read-scope MCP tool:
`janus_transcript_turns(entity_id, as_of, mode="published", speaker=None, section=None, limit=None, offset=0)`.
It calls `TranscriptStore.turns()` directly, so the two clocks, the
case-insensitive `speaker`/`section` filters and the stable
`published_at, id, ordinal` order are the same as the CLI. `as_of` is required
and timezone-aware, and `mode` is `published` or `observed`; an unknown mode,
an empty identifier or filter, or a naive/unparseable `as_of` is refused with
`transcript_input_invalid` before any query runs.

The result is a bounded page: `{"entity_id", "requested_as_of", "mode", "rows",
"limit", "offset", "returned", "has_more", "provenance"}`, where `rows` are
`TranscriptTurn.to_dict()` passed through the served-text boundary
(`core/janus/mcp/text.py`, see `docs/MCP.md`): format controls in stored
strings (at least `text`, `section`, `speaker`, `role`, `locator`) become
`U+FFFD`, long
fields are capped and named in `truncated_fields`, and `provenance` is
`"stored"`. The CLI list itself is unchanged, stored bytes stay untouched, and
pagination is the same slice of the core list. An omitted `limit` is the
configured page (200 by default) and an out-of-range
`limit` or negative `offset` is refused with `limit_out_of_range` /
`offset_out_of_range`, never clamped. `has_more` says whether another page
exists for the same cut and filters.

A missing transcript at the cut is `transcript_not_found` (the CLI exits 1);
a filter that matches nothing inside a visible call is a legitimate empty page
with `returned: 0`. The tool is read-only, requires the `read` scope, writes
nothing and takes no path argument. Ingest still trims surrounding whitespace;
only the served copy is scrubbed and capped, never the stored transcript.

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
