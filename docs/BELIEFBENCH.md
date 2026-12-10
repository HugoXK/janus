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
- ids are unique, and so is `(entity_id, as_of, normalized question)`;
- a required `version` (`1.0.0` today) and a `split` (`dev` here), so a score
  names the pack it was measured on rather than the file path it happened to
  load.

`load_pack(path)` enforces that instead of documenting it. It refuses a pack with
fewer than 100 scenarios, fewer than 5 horizons or 6 tags, a horizon below 10, a
tag below 8 scenarios (a tag repeated inside one scenario counts once), a
scenario without a regime, a provenance that is not `in-repo`, a missing
`version`, or two scenarios that differ only in question whitespace or case. It
also refuses any hit from the contamination conditions in `docs/EVAL.md`. The
message names the failing bucket, or both colliding ids, so the fix is one line
of data.

```sh
janus eval beliefbench --pack core/janus/eval/packs/beliefbench_core.json \
  --manifest beliefbench.manifest.json --json
```

The report carries `pack_id`, `version`, `split`, the scenario count, the
coverage summary, the (empty) contamination report, and one report per baseline
arm. `--json` needs `--manifest`; the manifest and the contamination conditions
are described in `docs/EVAL.md`. Scoring is untouched; the pack is loaded data.

## Dev and holdout splits

Every pack is `split: "dev"` unless its top level says `"holdout"`. The dev pack
is the public corpus: it is what a change is measured against while the work is
being done. The holdout pack is the hidden one, and it is hidden in the only way
a file in this repository can be — with a lock that makes a silent edit
impossible:

- `core/janus/eval/packs/beliefbench_holdout.json` is refused by `load_pack`
  unless the caller passes `--allow-holdout`; the error says so by name
  (`holdout pack requires --allow-holdout`).
- `core/janus/eval/packs/HOLDOUT.sha256` pins the file bytes, one
  `"<sha256>  <filename>"` line per holdout pack, sorted by filename. A holdout
  run verifies the digest **before** any baseline runs. A one-byte edit fails
  with `holdout digest mismatch` and exit 1; editing the pack and updating the
  digest line is allowed, because the digest diff is then visible in review.
  A missing digest file exits 1 naming `HOLDOUT.sha256`.
- A holdout is a sample, not the corpus, so it is exempt from the 100-scenario
  coverage rule — but not from the per-scenario checks, the contamination
  conditions, or the duplicate rule.
- A question may not sit in both packs. The key is the one the duplicate rule
  already uses, `(entity_id, as_of, normalized question)`; a collision is
  reported as the `holdout-overlap` contamination condition, one hit per pair,
  with both scenario ids in the field, and `--require-clean` turns any hit into
  exit 1.

```sh
janus eval beliefbench --pack core/janus/eval/packs/beliefbench_holdout.json \
  --allow-holdout --manifest holdout.manifest.json --json
```

The manifest records `split`, `pack_version` and `holdout_digest_verified`, and
its `subset_rule` names the coverage exemption a holdout run applied instead of a
coverage rule that never ran. `holdout_digest_verified` is `false` on every dev
run, because a dev run never opens the holdout file — corrupting it cannot move a
dev manifest or a dev score. The scores it
produces are for reporting, not for steering: holdout results may not be used for tuning.
Read a failing holdout number, change the model or data path if you
believe it is wrong, then re-evaluate on a holdout that has not been read yet.
Using the number to pick a variant turns the holdout into a second dev set and
retires the only score that was not selected on.

## Adding a live pack

"Live" here means versioned and replaceable, not fetched at runtime: no pack in
this repository arrives over the network, and a run never reads a clock to decide
what it may see. Adding a pack is a data change with four requirements:

1. A new `pack_id` that is not a version of an existing one, plus a `version`
   string and a `split` (`dev` unless it is a hidden holdout).
2. `provenance.authored: in-repo` and fictional entities; third-party benchmark
   text and licensed data are not admitted.
3. An `as_of` on every scenario, with `resolved_at` after it — an unresolved
   question is a different mechanism and is not accepted by this schema.
4. For a holdout, a line in `HOLDOUT.sha256` and a check that no
   `(entity_id, as_of, normalized question)` is already in the dev pack.

Then run the pack through `janus eval beliefbench` with `--manifest`, and commit
the pack, the manifest and the digest line together so a reader can replay the
run from the same commit. Replacing a pack in place is a new `version`, never an
edit: a score that cannot say which questions it was computed on is not a score,
and the manifest is the record that says it.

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
cannot record a hash from one manifest and a timestamp from another. The run
refuses an archive without an `as_of` with the same one-line message as
`janus archive verify --require-as-of`; verify itself answers byte integrity
only and prints `as_of=missing (byte integrity only)` for such an archive.
Usage errors (`--json` without `--manifest`) are decided after the pack is
loaded but before the archive is read, and exit 2; a data error exits 1. A
malformed pack is a data error about the input itself and still exits 1. Text
output prints all three on one `snapshot … as_of=… hash=…` line, `--json` puts
them under a `snapshot` object, and both agree.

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

## Publishing a pack

A pack becomes comparable through a registry entry, not by editing this page.
`docs/PACKS.md` defines the registry format, the `janus eval packs verify`
publication gate, and the multi-pack leaderboard that keeps synthetic, real-data
and holdout results separate.

## Building a real-data pack

The committed corpus is synthetic so it is reproducible without licensed data.
`janus eval beliefbench-build` mints the same schema from an operator price
panel (`date,symbol,close`), one scenario per symbol, fold and horizon:

```sh
janus eval beliefbench-build \
  --prices prices.csv \
  --sectors sectors.csv \
  --pack-id real-core-v1 \
  --out packs/real-core-v1.json
```

- A scenario is fixed at `t` and resolved at `t + horizon` (`1D/1W/1M/3M/1Y`
  are 1/5/21/63/252 sessions). The question is the close at `t`; the outcome is
  `1` when the later close is strictly above it. Evidence carries the `as_of`
  close and its timestamp, never a later row.
- The regime is computed from the trailing 50-session mean and 20-session
  volatility at `t`, so it cannot be chosen after seeing the outcome.
- The same panel produces byte-identical JSON; `provenance.panel_sha256` names
  the exact input.
- The pack is marked `provenance.authored = "operator-supplied"`. It is not
  committed and `load_pack` refuses it unless the reader passes
  `allow_external=True`; `janus eval beliefbench` does that for a real-data pack.
  This project never fetches or redistributes the panel.
- The same coverage rule as the committed pack applies (100 scenarios, five
  horizons, six tags, all three regimes). A short panel exits `1`;
  `--allow-small` writes it for inspection and marks it not publishable.

The builder is a pack writer, not an answer engine. Running
`janus eval beliefbench --pack packs/real-core-v1.json --allow-external` scores
the baselines on the operator's own history; the deterministic failure states
and the manifest are unchanged.
