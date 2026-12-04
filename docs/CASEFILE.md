# Research case files

A case file freezes one `as_of` view of several entities straight from the store:
their published reports, the debriefs behind their forecasts, the source-span
citation of every evidence row, and a snapshot reference per entity. It is a
portable directory written by `build_casefile` and `write_casefile`
(`casefile.json`, `casefile.md` and one Markdown page per entity) that verifies
offline without opening a database.

```sh
janus casefile export --entity ACME --entity BETA \
  --as-of 2026-01-10T00:00:00+00:00 --out runs/case-2026-01-10
janus casefile verify runs/case-2026-01-10
```

## Case file or bundle?

- `janus casefile export` reads the store and freezes a point-in-time research
  dossier: several entities, debriefs, citations, snapshot references, Markdown
  index.
- `janus bundle` signs products you already have on disk (one snapshot, a model
  artifact, forecasts, a report) and hashes every byte for signature-grade
  reproduction.

They chain but never replace each other: hand a case file to a bundle as an
input when a signed distribution is needed. `casefile` does not change the
bundle format, `BUNDLE_VERSION`, or `docs/BUNDLE.md`.

## Layout

```
runs/case-2026-01-10/
  casefile.json          # the archive: canonical JSON + bundle_hash
  casefile.md            # human index: as-of, hash, per-entity counts, debriefs
  entities/<id>.md       # one page per entity, the stored report verbatim
```

`bundle_hash` is the SHA-256 of the canonical JSON of `casefile.json` without its
own `bundle_hash` field and without `excluded_after_as_of`, so tampering with any
archived value **except the audit counters** changes it. The counters are
advisory metadata by design: they record what the cut dropped, they are not
authenticated, and an archive can be edited to zero them without the hash
changing. Treat them as a hint, not as proof.

The hash rule is versioned: `casefile_version` is `2` since #394 (version 1
hashed the counters too). `janus casefile verify` checks the version **before**
the hash, so a version-1 archive reports `unsupported casefile_version: 1` and
never `mismatch` — a format migration is not tampering. Version-1 archives stay
readable as data, they are simply not verifiable by this build.

## Fields

| key | meaning |
| --- | --- |
| `casefile_version` | format version, currently `2` (version 1 archives verify as `unsupported casefile_version`) |
| `as_of` | the only clock in the archive |
| `entities[]` | `{entity_id, status, report}` sorted by `entity_id`; `report` is `build_research_report(...).to_dict()` verbatim, `status` is `insufficient` when no evidence is visible at `as_of` |
| `debriefs` | `{items, orphan_debriefs, skipped}`; items sorted by `(prediction_id, id)`, each with its thesis, entity, attribution, calibration and lessons |
| `citations[]` | `{observation_id, span_id, citation_text}` sorted by observation id; no source span keeps `null` rather than an invented citation |
| `snapshot_refs[]` | `{entity_id, as_of, count, snapshot_hash}` from `JanusService.snapshot` |
| `counts` | totals, including `citations_without_span`, `entities_insufficient` and `orphan_settlements` |
| `excluded_after_as_of` | rows dropped by the cut, per type: `observations`, `theses`, `predictions`, `settlements`, `debriefs`; outside `bundle_hash` |
| `disclaimer` | research tooling, not investment advice |

## Determinism and the clock

- No wall clock, network, RNG or store write: the same store and arguments
  produce byte-identical `casefile.json`, `casefile.md` and entity pages.
- Observations are cut by `published_at`, theses and predictions by `as_of`, and
  debriefs by `created_at` (`Review` has no `as_of` of its own).
- Debriefs reach an entity through `Review.prediction_id → Prediction.thesis_id →
  Thesis.entity_id`. A broken link is counted in `orphan_debriefs` with its skip
  reason; a debrief whose entity is not selected is skipped, not mixed in. The
  `created_at` cut is applied first, before the link is resolved, so a review
  stamped after `as_of` is counted and never inspected.
- Adding rows stamped after `as_of` changes nothing the archive carries: the
  reports, citations, counts and `bundle_hash` are identical. The cut is
  recorded in `excluded_after_as_of` (`observations`, `theses`, `predictions`,
  `settlements`, `debriefs`), which sits **outside** the hash: the archive
  records what it dropped without moving the hash a citation points at.
- A settlement is in view only when its `realized_at` is at or before the cut,
  regardless of when the prediction row's `outcome_id` was written; calibration
  reads the settlement rows at the cut and joins them back through
  `prediction_id`, so it counts only predictions written at or before the cut
  whose settlement was realized at or before it. A settlement whose prediction
  is itself past the cut is counted once, in `predictions`; one whose thesis
  link is missing is counted in `counts.orphan_settlements`.

## Offline verification

`janus casefile verify DIR` recomputes the canonical hash and every file digest
without opening a store: a changed byte, a missing file, an undeclared file or
an entity id that escapes `entities/` fails with exit 1 and names the path. It
checks byte identity of the exported directory, not that a refit would
reproduce the same numbers.

## Exit codes

| code | meaning |
| --- | --- |
| 0 | the case file was written, or verification found no difference |
| 1 | verification failed: a missing file, a changed byte, a bad hash, an unsafe path |
| 2 | bad input: missing `--as-of`, no `--entity`, unknown entity, naive timestamp, `--limit` outside 1–500, `--out` not empty, more than 10 entities |
| 3 | every requested entity has no evidence at `as_of`; nothing is written |

## Limitations

- Calibration is cut-scoped in time: it counts every entity's predictions
  written at or before `as_of` whose settlement was realized at or before it,
  and the same figure is carried into each entity report.
- The archive holds snapshot references, not the snapshot itself; export the
  archive separately if the bytes are needed.
- Up to 10 entities and 50 evidence rows each by default (`--limit`); larger
  sets are a usage error rather than a streaming export.
- No PDF/HTML/zip, no encryption, no signing, no MCP tool, no schedule: those
  are `share/`, `janus bundle` and the `brief` surface.
