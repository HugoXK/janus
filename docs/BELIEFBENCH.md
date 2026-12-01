# BeliefBench

BeliefBench is the lookahead-free evaluation harness. A scenario is a historical
question with an `as_of` time and a later `resolved_at` time. The runner must
answer using only evidence available at `as_of`.

## Scenario schema

```json
{
  "id": "aapl-2026-02",
  "entity_id": "AAPL",
  "as_of": "2026-02-01T00:00:00+00:00",
  "resolved_at": "2026-03-01T00:00:00+00:00",
  "question": "Will AAPL be higher in one month?",
  "resolution": {"outcome": 1, "answer": "up"},
  "horizon": "1M",
  "tags": ["mega-cap", "tech"],
  "regime": "risk-on",
  "metric": "direction",
  "evidence": [
    {
      "text": "The 10-K filed before the as-of date.",
      "observed_at": "2026-01-15T00:00:00+00:00"
    }
  ]
}
```

- `resolved_at` must be strictly after `as_of`; the constructor rejects
  otherwise.
- `resolution.outcome` must be 0 or 1 for scoring. `resolution.answer` is the
  optional normalized answer text or number; the contamination rule uses it,
  and a bare outcome falls back to the word `up`/`down`.
- `tags` are optional slices for the report.
- `regime` is `risk-on`, `risk-off` or `mixed`; it defaults to `mixed` for a
  hand-built scenario and is required in a pack.
- `metric` is optional. It is the `(entity_id, metric)` key for the
  overlapping-window condition; scenarios without one are not paired.
- `evidence` entries are strings or `{"text", "observed_at"}` objects.
  `observed_at` is when the document could have been known and is what makes
  the post-as-of import check possible.

## Runner

```python
from janus.eval.beliefbench import BeliefBench, ScenarioResult

bench = BeliefBench.load("scenarios.json")

def runner(scenario):
    # Use only data with published_at <= scenario.as_of.
    return ScenarioResult(
        scenario_id=scenario.id,
        probability=0.7,
        outcome=float(scenario.resolution["outcome"]),
        evidence=("sec:10-k:...",),
    )

report = bench.run(runner)
```

The harness validates the scenario id, probability range, outcome value, and
resolution time. It does not inspect how the runner built its evidence; that is
the agent's responsibility and the reason `as_of` is passed explicitly.

## Report

`BenchmarkReport` contains:

- `n`, `brier`, `log_loss`, `ece`;
- `directional_accuracy` (`P(up) >= 0.5` vs realized outcome);
- `citation_coverage` (share of results with non-empty evidence);
- `by_horizon` and `by_tag` slices.

## Baselines

`janus.eval.baselines.run_baselines(bench)` returns `always_up`, `always_down`,
and `random` reports. A number without a baseline is marketing; every published
result should name the baseline and the sample.

## The committed pack

`core/janus/eval/packs/beliefbench_core.json` is the corpus every reported number
is measured on, which is what makes two versions comparable:

- 108 authored scenarios: 5 horizons at 21-22 each, 8 sector tags at 9-18 each,
  and a regime on every scenario;
- `provenance.authored: in-repo` and fictional entities, so no third-party
  benchmark text and no licensed data is committed;
- ids are unique, and so is `(entity_id, as_of, normalized question)`.

`load_pack(path)` enforces that instead of documenting it. It refuses a pack with
fewer than 100 scenarios, fewer than 5 horizons or 6 tags, a horizon below 10, a
tag below 8 scenarios (a tag repeated inside one scenario counts once), a
scenario without a regime, a provenance that is not `in-repo`, or two scenarios
that differ only in question whitespace or case. It also refuses any hit from the
four contamination conditions in `docs/EVAL.md`. The message names the failing
bucket, or both colliding ids, so the fix is one line of data.

```sh
janus eval beliefbench --pack core/janus/eval/packs/beliefbench_core.json \
  --manifest beliefbench.manifest.json --json
```

The report carries `pack_id`, the scenario count, the coverage summary, the
(empty) contamination report, and one report per baseline arm. `--json` needs
`--manifest`; the manifest and the four contamination conditions are described
in `docs/EVAL.md`. Scoring is untouched; the pack is loaded data.

## Snapshot lineage

A pack run can be pinned to a frozen store with `--snapshot <archive-dir>`, an
archive written by `janus archive export`. The archive is verified before any
scenario runs; the run then records the lineage of the data it named:

| Field | Value |
| --- | --- |
| `snapshot_path` | the archive directory as it was typed — relative stays relative |
| `snapshot_hash` | the manifest's content hash |
| `as_of` | the archive's export timestamp |

`snapshot_hash` and `as_of` come from the same verification read, so a run
cannot record a hash from one manifest and a timestamp from another. Text output
prints all three on one `snapshot … as_of=… hash=…` line, `--json` puts them
under a `snapshot` object, and both agree.

The same three values are written into the manifest: a `snapshot` object beside
`pack_sha256`, and `--snapshot <archive-dir>` inside the recorded `command`.
That is the point of the flag — two runs over two different archives produce
different manifests, so a published score names the exact data it scored and the
recorded command can be replayed as written. The manifest schema version moves
to `2` for this; a version-`1` manifest is still readable and simply has no
`snapshot` object.

The replay guarantee is about the **record**, not the arithmetic: the archive is
verified and named, and the runner does not read it — `run_baselines` takes only
the pack, so the scores are archive-independent by construction. What the
archive pins is which stored rows the run was about, and what a matching hash
and `as_of` let a reader rebuild. A missing or tampered archive exits 1 —
`missing manifest.json`, or the first bad member (`hash mismatch:
observations.json`) — and writes no result file. The archive's format,
compression, and import path are unchanged; this uses them as-is.

## Rules

1. No future data: the runner must respect `scenario.as_of`.
2. No restated data: use as-filed facts.
3. No cherry-picking: report the full scenario set and the baseline.
4. Keep the scenario file and the report in the same commit for reproducibility.
