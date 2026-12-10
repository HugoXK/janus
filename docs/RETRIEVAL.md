# Point-in-time retrieval and citations

Janus can keep a corpus of filings, transcripts, news and notes and answer a
lexical query **as of a cut**. Every hit carries the exact character span it
came from, so a citation can be checked without trusting the index or
re-reading the source.

It is research tooling. It is not advice and it is not a trading or execution
path.

## Why lexical, not semantic

A research record has to replay. An embedding index depends on a model version,
a provider and a distance function; changing any of them changes the ranking
with no visible diff. This index uses Okapi BM25 with fixed `k1 = 1.5` and
`b = 0.75`, a deterministic tokenizer and a deterministic tie-break. The same
documents and the same query return the same order on every machine, and the
index file has a stable digest.

A semantic channel can be added beside this one later. It must not replace the
citation contract.

## Point-in-time visibility

Each document carries two clocks:

| Field | Meaning |
| --- | --- |
| `published_at` | when the source published it |
| `observed_at` | when Janus first read it (optional) |

A document is **available** at `max(published_at, observed_at)`. A search at
`as_of` only sees documents whose available time is at or before the cut. A
filing published on Monday but backfilled into the store on Friday is invisible
to a query pinned to Wednesday — the later read cannot leak into an earlier
answer.

`--as-of` must be timezone-aware. A naive timestamp is a usage error, never
"assume UTC".

## Documents and chunks

`janus retrieve build` reads one JSON object per line:

```json
{"doc_id":"10k-acme-2025","entity_id":"ACME","source":"sec-edgar",
 "title":"ACME 10-K","url":"https://example.invalid/10k",
 "published_at":"2026-02-14T21:30:00+00:00",
 "observed_at":"2026-02-15T08:00:00+00:00",
 "text":"...full document text..."}
```

`doc_id` must be unique. The text is split into chunks of at most
`--chunk-chars` characters (default 900), snapping to a sentence boundary or
the last whitespace. A chunk stores `start` and `end` offsets into the original
text; the saved index is rejected on load if a stored chunk no longer equals
`text[start:end]`.

## Commands

```sh
# Build an index from a JSONL corpus.
janus retrieve build --input corpus.jsonl --out corpus.index.json

# Query what was available at the cut.
janus retrieve search "guidance margins" \
  --index corpus.index.json \
  --as-of 2026-03-01T00:00:00+00:00 \
  --entity ACME --limit 5 --json

# Render the exact citation behind one hit.
janus retrieve cite 10k-acme-2025#0 --index corpus.index.json --json
```

`search --json` returns `{as_of, hits}`; each hit has `chunk_id`, `doc_id`,
`entity_id`, `source`, `title`, `published_at`, `score`, `start`, `end`, `text`
and a nested `citation`. `cite` returns the citation alone.

## Determinism and limits

- Ranking is BM25 over the query terms; chunks with no matching term are not
  returned. Ties break on `(doc_id, chunk_index)`.
- English and numeric runs are word tokens; CJK characters are one token each.
  There is no stemming, synonym expansion or phrase operator.
- The index is one JSON file. It is capped at 256 MiB on load and rejects an
  unknown `version`, a duplicate `doc_id`, or a chunk that does not match its
  document text.
- The index is not encrypted. Put it under the same retention and access policy
  as the corpus it was built from.
- Retrieval is local and offline. No network call, no embedding provider and no
  model download.

## Not in scope

- Answer generation or summarisation. This card returns spans; narration is a
  separate, opt-in layer.
- Semantic similarity, reranking or query expansion.
- Automatic ingestion. `build` reads an operator-supplied JSONL file; the
  existing source adapters and licence gate remain the write path.
