# Evaluation: external QA benchmarks

Two kinds of evaluation live in Janus and they answer different questions.

- **BeliefBench** (`docs/BELIEFBENCH.md`) scores probabilities against resolved
  as-of scenarios: it is the forecast harness.
- **FinanceBench** (this page) scores answers against an operator-supplied
  question set: it is a QA benchmark, where an answer is either right or wrong.

`core/janus/eval/beliefbench.py` is untouched by QA scoring. A Brier score over
probabilities cannot be reused for answer match without pretending the two
measure the same thing, so the QA path is a separate module
(`core/janus/eval/financebench.py`) and a separate CLI command.

## No benchmark content is committed

Benchmark files are third-party licensed data. **This repository commits none of
them.** The adapter reads a path the operator supplies:

```sh
janus eval financebench --dataset /path/to/financebench.json --json
```

If the path is missing the command exits non-zero and names the path; it never
falls back to a bundled copy, a download, or an empty result. A dataset that
parses to no items is an error, not a 0% score.

The only committed file is `tests/fixtures/financebench-mini.json`: three
synthetic items with the marker text `Synthetic item:` and no external source or
URL fields. `tests/test_financebench.py` asserts that it is the only
`financebench` file under `tests/fixtures` and that every question in it is
synthetic.

## The subset rule

The scored subset is **the first 50 items in the dataset's released order**, no
filtering by outcome, difficulty or answer type:

```sh
janus eval financebench --dataset /path/to/financebench.json --limit 50 --json
```

`--limit` defaults to 50 and is echoed in the report, so a published number
always states the slice it came from. The report also carries `id_list`: the
sorted ids of the scored items. A report without `id_list` is invalid — that is
what makes "no cherry-picked subset" checkable instead of promised, and sorting
it means two runs over the same file are byte-identical and comparable across
versions. If a dataset release reorders items, the change shows up in the id
list, which is why the ids matter and the row order is not trusted silently.

The dataset JSON is either a list of items or an object with an `items` list.
Each item needs:

```json
{
  "id": "syn-001",
  "question": "Synthetic item: what revenue does ACME report for 2026Q1?",
  "gold": "120.5",
  "as_of": "2026-02-01T00:00:00+00:00"
}
```

`id` is a non-empty string and must be unique in the file; `question` is a
non-empty string; `gold` is a string or a number; `as_of` is a timezone-aware
ISO-8601 timestamp — a naive one is refused rather than assumed UTC.

Uniqueness is a property of the file, not of the scored subset: `load_financebench()`
checks every row's `id` (and that every row is an object) before it keeps the
first `limit` items, so the same file is accepted or refused regardless of
`--limit`. The other fields are validated only for the items that are scored;
a malformed `question` or `gold` beyond the cut is not read.

## The scoring rule

Normalized exact match:

1. Both sides are normalised: surrounding whitespace stripped, internal runs of
   whitespace collapsed to one space, then casefolded. `"Higher"`, `" higher "`
   and `"HIGHER"` are the same answer.
2. If both sides parse as decimals, they are compared numerically with an
   absolute tolerance of `1e-6`. `"120.5"`, `120.50` and `"120.500000"` are the
   same answer; `1.2000001` matches `1.2` and `1.201` does not.
3. A non-numeric answer never matches a numeric gold (or the reverse): `"4"`
   matches gold `4`, `"Higher"` does not.

Only the answer is compared. No partial credit, no fuzzy matching beyond the
rules above; a looser rule is how a benchmark quietly starts agreeing with
itself.

## Arms

Every report names the arm it scored. Two arms are defined:

- `--arm gold` (default) — the **self-check**: the dataset's own answers are
  scored against the scorer. It must be `1.0`. If the scorer cannot reproduce
  the dataset's answers, no number produced by it below that means anything.
- `--arm baseline` — the **majority-answer baseline**: the subset's most common
  gold answer (ties go to the lexicographically smallest normalised answer) is
  applied to every item. Deterministic, and the number a real answerer has to
  beat.

There is no Janus answer path for these items on `main`, so no "Janus vs
baseline" number is published. That is a later card, once an answerer exists;
recording it here keeps the absence explicit instead of implied.

## Reproducing

```sh
uv run janus eval financebench --dataset tests/fixtures/financebench-mini.json --json
```

The fixture is synthetic and exercises parse → as-of stamp → score → report in
CI. The real dataset is operator-supplied and never enters CI.

## FinBen

FinBen uses the same operator-supplied `(id, question, gold, as_of)` shape and
the same subset rule as FinanceBench: the **first 50 items in released order**,
scored by `janus.eval.financebench.score()` — the adapter imports that function
rather than copying the matcher. The CLI is:

```sh
janus eval finben --dataset /path/to/finben.json --json
```

The shared rule compares strings and numbers. FinBen also carries answers that
the rule cannot express — JSON **arrays**, **objects**, **booleans**, and
**null** (for example a multi-turn or structured gold). Those items are excluded
from scoring by that named rule, not silently dropped. The report always carries
`excluded`: the number of first-50 items removed for this reason (0 when nothing
was removed), and `id_list` names only the scored ids. A dataset with no
scorable items after the exclusion exits non-zero instead of reporting a 0%
score.

## BeliefBench contamination and the reproducibility manifest

A BeliefBench score is refused unless its pack passes the structural
contamination conditions, and `--json` output requires a manifest that records
the run. Each hit is reported as `(scenario_id, condition, offending_field)`:

- `answer-in-evidence` — the resolution value's normalized text appears as a
  substring of an `evidence` entry. It applies when the scenario declares
  `resolution.answer`; a bare binary outcome has no answer text to search for.
- `answer-in-question` — the question before the `?` contains the resolution
  word (`up`/`down`, matched as a whole word) or the numeric answer.
- `overlapping-conflict` — two scenarios share `(entity_id, metric)` and their
  half-open `[as_of, resolved_at)` windows overlap while their answers disagree.
  Both scenarios are reported, each naming the other in its `field`.
- `post-as-of-import` — an `evidence` entry has `observed_at` after the
  scenario's `as_of`.
- `holdout-overlap` — the same `(entity_id, as_of, normalized question)` appears
  in both the dev pack and the holdout pack. It is checked by
  `contamination_report(bench, holdout=<dev pack>)` on a holdout run, one hit
  per pair, with both scenario ids in the `field`.

`load_pack` raises `BeliefBenchPackError` naming every triple when a pack has a
hit. `tests/fixtures/beliefbench_contamination/` holds one failing and one
passing fixture per single-pack condition, and
`tests/test_beliefbench_contamination.py` asserts the exact triple. The committed
100+ pack must produce an empty report, and the test runs that report rather than
describing it.

```sh
janus eval beliefbench --pack core/janus/eval/packs/beliefbench_core.json \
  --manifest beliefbench.manifest.json --json
```

The manifest records `pack_id`, `pack_sha256` over the pack file bytes,
`pack_version`, `split`, `holdout_digest_verified`, `scenario_count`, sorted
`scenario_ids`, the SHA-256 of `beliefbench.py` and `baselines.py`, the CLI
version, the `subset_rule` that actually applied, and the exact command. Two
runs over the same pack write byte-identical manifests; changing one byte of the
pack changes `pack_sha256`. Writing over a manifest whose bytes differ prints
that the previous scores are **not comparable** before replacing the record.
`--json` without `--manifest` exits non-zero and names the missing record, so a
number cannot be published without the manifest that makes it reproducible.

`subset_rule` names the rule the run applied rather than the rule in general: a
dev pack records `all scenarios in the pack, coverage rule v1`, while a holdout
pack records `all scenarios in the holdout pack, coverage rule exempt`, because
a holdout sample is exempt from the 100-scenario coverage rule and a manifest
that claimed the coverage rule had run would describe a check that did not.

`manifest_schema_version` is `3`. Version `2` added an optional `snapshot` object
(`snapshot_path`, `snapshot_hash`, `as_of`) for a run pinned with `--snapshot`,
and `--snapshot <archive-dir>` is part of the recorded `command`. Version `3`
adds `pack_id`, `pack_version`, `split` and `holdout_digest_verified`; the first
three were previously implied by the `pack` path, which is exactly the ambiguity
the split rule removes. A version-`2` manifest stays readable — it simply carries
no split fields — and a reading tool must not infer a split from their absence.
`holdout_digest_verified` is `false` on every dev run, including a dev run whose
sibling holdout file happens to be corrupt: a dev run never reads it.

The rule is structural and can produce false negatives: a paraphrase of the
answer in evidence, or an answer derived numerically in a way the pack does not
state, passes. Condition 3 applies only to scenarios that declare a `metric`.
There is no audit of an external model's training data — that cannot be observed
from this repository — and the absence is a stated limitation, not a clean bill
of health. The manifest proves comparability, not correctness.

### Signed leaderboards

A deterministic file still does not prove who published it. `--sign-key` writes
a detached Ed25519 signature over the exact Markdown bytes and leaves the
Markdown unchanged:

```sh
janus eval leaderboard --pack PACK --manifest MANIFEST \
  --out leaderboard.md --sign-key ~/.janus/identity/ed25519.pem
janus eval verify-leaderboard --leaderboard leaderboard.md \
  --signature leaderboard.md.sig.json --public-key "$JANUS_PUBLISHER_KEY"
```

The signature file (`leaderboard.md.sig.json`) carries `version`,
`algorithm: ed25519`, `key_id` (the same short fingerprint the share identity
uses), `markdown_sha256`, and the base64 signature. Verification needs only the
two files and the publisher's raw 32-byte public key in base64 — no pack,
manifest, rerun or network. The key is supplied by the reader, not read from the
signature file: a signature that carries its own key proves only internal
consistency. A wrong key, a mismatched `key_id`, an edited Markdown byte, or a
swapped signature exits `1`.

This proves the bytes and the key, not the identity behind the key. Publishing a
fingerprint out of band, key rotation and revocation are operator policy; the
tool does not claim a score is true, only that a holder of the private key
signed these bytes. Signing is optional and off by default.

## InvestorBench

InvestorBench runs under the same policy: the **first 50 items** in released
order, scored by `janus.eval.financebench.score()`, with the sorted `id_list`
and the same `arm`, `limit`, `n`, `correct` and `accuracy` fields.

```sh
janus eval investorbench --dataset /path/to/investorbench.json --json
```

The shared rule compares strings and numbers. Items whose answer is a JSON
**array**, **object**, **boolean**, or **null** cannot be expressed by it; they
are excluded for that reason — the same `EXCLUDED_ANSWER_TYPES` constant the
FinBen adapter uses, imported rather than restated — and the report carries
`excluded`, the count of first-50 items removed (0 when nothing was removed).
Free text and numeric answers are not excluded: exact match already covers
them, and a wrong answer scores 0 rather than being dropped.

The card assumes stable ids, and a released file may not carry them. When an
item has no `id`, the adapter derives `investorbench-<index>` from its position
so the subset stays auditable; `derived_ids` counts those scored items (0 when
every id came from the file). A derived id that collides with an explicit id is
still a duplicate-id error.

A dataset with no scorable items after the exclusion is an error, not a 0%
score, and a missing path names the path.

## StockBench

StockBench items are scored by the QA harness, and the adapter says so in one
place a test can read:

```python
from janus.eval.stockbench import HARNESS  # HARNESS = "qa"
```

Why `qa`: the operator-supplied JSON has #49's `(id, question, gold, as_of)`
shape, and answer match is the one number this repository can reproduce offline
and deterministically. The forecast harness would need a probability and a
runner that no StockBench arm supplies, so it would publish a figure nobody
produced; the 1.0 / 0.0 self-check this card asks for is accuracy, not a Brier
score. An item that is a time-series outcome rather than a question has no
defined answer arm here, so it is not scored by this adapter.

```python
from pathlib import Path
from janus.eval.stockbench import evaluate

report = evaluate(Path("/path/to/stockbench.json"), arm="gold", limit=50)
```


The same entry point is the `janus eval stockbench` subcommand, with the
FinanceBench option surface:

```sh
uv run janus eval stockbench --dataset /path/to/stockbench.json --limit 50 \
  --arm baseline --json
```

A missing or empty dataset exits non-zero and names the path; it never prints a
0% score. `--arm baseline` scores the subset's most common gold answer, not the
gold map.

`load_stockbench` builds every row before the limit is applied: a malformed
`question`, `gold`, or `as_of` after the first `limit` aborts the run, unlike
`load_financebench`, which validates the file but builds `question`/`gold`/
`as_of` fields only for the scored subset. Both loaders validate ids for the
whole file, so a duplicate id past the limit aborts either one.

The report carries `dataset`, `harness`, `arm`, `limit`, `n`, `correct`,
`accuracy`, the sorted `id_list` of scored ids, and `excluded`: the ids the
subset rule left out of the first 50. StockBench content is never committed; a
missing path raises with the path in the message, and a dataset that parses to
no items is an error rather than a 0% score. `tests/test_stockbench.py` asserts
that this section names the same value as the constant, so the doc and the code
cannot drift.

## Temporal-leakage fuzzing

`core/janus/eval/leakage.py` attacks a point-in-time guard instead of trusting
it. The guard is a callable `(rows, as_of) -> visible rows`; the suite runs six
attacks on a fixture and reports, per attack, whether the guard held:

| Attack | Expected guard behavior |
| --- | --- |
| `future-row` | a row published after `as_of` is absent from the result |
| `restatement` | a revision published after `as_of` does not enter the earlier view |
| `restatement-forward` | the same revision does appear once its publish time passes |
| `duplicate-identical` | the same row id repeated is idempotent |
| `duplicate-conflict` | one key at one published time with two values raises `TemporalConflict` |
| `shuffled-time` | input order does not change the result |

The reference guard (`published_guard`) is exact: it filters on `published_at`,
dedupes row ids, and refuses a conflicting duplicate rather than picking a
value. The report is canonical and sorted, so the same fixture produces the
same digest regardless of input order.

A passing suite is only meaningful if the harness can fail, so the module ships
`leaky_guard`, which ignores `as_of` and conflicts. `janus eval leakage
--leaked` runs the same attacks with it and must exit 1:

```sh
janus eval leakage --fixture tests/fixtures/leakage-clean.json \
  --as-of 2026-01-01T03:00:00+00:00 --json
janus eval leakage --fixture tests/fixtures/leakage-clean.json \
  --as-of 2026-01-01T03:00:00+00:00 --leaked   # negative control, exit 1
```

The fixture is inline JSON (`{"rows":[{"row_id","key","published_at","value"}]}`)
because the harness is generic; the feature store's own `FeatureStore` guard is
then attacked by passing `published_guard` and the materialized rows. A missing
or malformed fixture is an error, and a fixture with no rows is refused instead
of scoring an empty result as clean.

The suite checks the stated attacks, not the absence of every leak path: a pass
is a precondition for trusting a replay, not evidence of forecast skill.

## Multiple testing and deflated metrics

`core/janus/eval/multiple_testing.py` (JAN-131, `#139`) is the floor under a
"best of N" claim. It adds no CLI surface and changes no report shape: it is
three pure functions a caller (today a script, later the baseline report) calls
with numbers it already has.

- `benjamini_hochberg(pvalues, *, q=0.05)` returns `BhResult(rejected,
  adjusted, threshold)`. Rejected hypotheses are indices into the caller's
  vector, ascending; ties in p-value are broken by the original index, so the
  output never depends on a set's iteration order. `adjusted[i]` is the
  step-up adjusted p-value `min_{j >= i} m * p_(j) / j` clamped to `1.0`, and
  `threshold` is the largest rejected p-value (`0.0` when nothing is rejected)
  — the cut the family actually passed, not the nominal `q`.
- `deflated_sharpe(returns, *, trials, benchmark_sr=0.0)` returns
  `DeflatedSharpe(sr, sr_deflated, p_value)`. `sr` is the un-annualised sample
  mean over the sample standard deviation; `sr_deflated` subtracts the
  benchmark and `E[max_N] * sqrt(var_sr)`, the expected best Sharpe a worthless
  strategy shows after `trials` attempts; `p_value` is the one-sided no-skill
  probability of the deflated value. `trials=1` is exactly the identity
  (`sr_deflated == sr - benchmark_sr`).
- `trial_count(*reports)` counts the `BenchmarkReport`s a caller actually ran.
  Two reports with identical serialised content are one trial: duplicates
  cannot inflate the count and so cannot manufacture significance.

Determinism is part of the contract: the same input produces bit-identical
output, so a report generated twice can be compared byte for byte. There is no
randomness, no SciPy dependency, no bootstrap and no permutation test.

Every failure is explicit and names the offender: an empty p-value vector
(`at least one p-value is required`), a p-value outside `[0, 1]` or NaN (the
index is named), `q` outside `(0, 1)` (the value and the interval are named), a
Sharpe sample with fewer than two returns or zero variance, `trials < 1`, and a
non-finite return. Non-finite returns are **refused**, not filtered — the
opposite of `EmpiricalQuantileModel.fit` in `janus.forecast.quantiles`, which
drops them because a quantile of the finite remainder is still a named
quantile. A Sharpe ratio computed after silently dropping a return is a
different statistic from the one the caller asked for.

A p-value family that is larger than the set actually tested over-controls;
one that is smaller under-controls. The caller owns that choice, and
`trial_count` exists so the search space can be stated instead of guessed.

## Trace-level evaluation and judge calibration

A final answer can look cited while its trace used a document from after the
cut. `janus eval trace` scores the trace itself. Input is JSONL, one step per
line:

```json
{"step":1,"tool":"janus_as_of_query","as_of":"2026-06-01T00:00:00+00:00",
 "arguments":{"entity":"ACME"},"claim":"margins guided higher",
 "citations":[{"observation_id":"obs-1","start":0,"end":18,
               "published_at":"2026-05-20T00:00:00+00:00"}],
 "judge_supported":true,"gold_supported":true}
```

`step` must strictly increase; `tool` and `as_of` are required and the stamp
must be timezone-aware. A citation's `published_at` is optional; when present
and later than the step's `as_of`, the step counts as a **lookahead** and the
command exits `1`, whether or not the step carries a `claim` — deleting a
`claim` must not hide a leak. Citation offsets must satisfy `0 <= start < end`.

The report includes:

- `claims`, `cited_claims`, `uncited_claims` and `citation_coverage`;
- `lookahead_claims`, the number of steps citing a document published after
  their `as_of` (claim-bearing or not), so a temporal leak is a number;
- `write_steps` for known mutating tools and `repeated_calls` for consecutive
  identical `(tool, arguments)` pairs;
- `tools`, the step count and `budget_ok` against `--max-steps`;
- judge calibration over steps that carry both `judge_supported` and
  `gold_supported`: a confusion matrix, raw agreement and Cohen's kappa. Kappa
  is `null` when only one class is present, because agreement alone would look
  perfect for a judge that always says supported.

`janus eval trace --trace FILE [--max-steps N] [--json]` prints a `trace_hash`
over every aggregate field except itself plus a digest of the ordered step
content, so the same file and budget produce the same digest and two different
traces cannot collide on equal counts. The evaluator is a pure read: no store, no network, no clock, no
randomness. It measures traceability and calibration, not whether a claim is
true, and it is not investment advice.

## Published numbers

The report with the reproducible baseline and calibration numbers, and the
script that regenerates them, is [TECHNICAL-REPORT.md](TECHNICAL-REPORT.md). Run
`uv run python scripts/reproduce_report.py --check` to prove the page still
matches the code.
