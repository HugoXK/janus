# The daily brief

`janus brief --as-of <ISO date>` **without an entity** prints the four-section
daily brief from data already stored: regime, breadth, watchlist changes, and
thesis alerts. It is a pure read — no network, no writes, no clock in the body.

```sh
uv run janus brief --as-of 2026-11-28 --watchlist ACME,BETA --benchmark SPY
uv run janus brief --as-of 2026-11-28 --json     # same fields, machine readable
```

`janus brief <entity>` (with an entity) is unchanged: it is the interactive
single-entity view described in `docs/BRIEF_SCHEDULE.md`.

## Options

- `--as-of` — point in time. A bare date means midnight in the configured
  timezone (`Settings.timezone`); a timestamp with an offset is used as written.
  Defaults to now.
- `--watchlist` — comma-separated entity ids. Defaults to `[data] watchlist`
  in the config file.
- `--benchmark` — entity whose price history defines the regime. Defaults to
  `[data] benchmark`, then the first watchlist entity, then `SPY`.
- `--db` — SQLite path. `--json` emits the same facts as a document.

## The four sections

| Section | Reads | Fact |
| --- | --- | --- |
| `regime` | benchmark daily closes | `classify_regime` from 20-day volatility, 50/200 trend, and the breadth value |
| `breadth` | each watchlist entity's closes | share of covered entities above their 200-day moving average |
| `watchlist changes` | every observation kind in the trailing 7 days | count per kind, plus the 7-day close change when prices exist |
| `thesis alerts` | open theses about a watchlist entity | open theses (`active`, `strengthened`, `weakened`) with entity, id, horizon, statement |

A thesis counts only when both `as_of` and `created_at` are at or before the
brief's `as_of`: a belief written later about an earlier date is lookahead.
`thesis alerts` follows the watchlist: a belief about an entity the brief does
not cover is not an alert for it. With no watchlist (no `--watchlist` and no
`[data] watchlist`) the section reads the whole store.

## Sources and determinism

Every fact line ends with `[source=<stored id> as_of=<ISO>]`; aggregates list the
observation ids they were computed from. The same store and the same `as_of`
produce byte-identical text, and `--json` parses to the same value each time.

A known fact also carries an optional `values` object with the same numbers in
machine-readable form — for example `kind=regime`, `volatility`, `trend`,
`breadth`, `benchmark`. An `insufficient data` line carries
`kind: "insufficient"` with the section (`subject`), a stable `reason`
(`no_open_thesis`, `no_watchlist`, `history_short`, `no_recent`) and the factual
parameters behind it (`window`, `checked`, `observations`, `days`). A
`no_open_thesis` line also carries `recorded`, the number of beliefs visible at
the cut that are not in an alerting state; zero and a positive count are
different facts, and the console says so. A `thesis` value carries its
`created_at`, its first `falsifier` with `falsifier_count`, so the reader can
see what would retire it without opening the ledger, and the predictions
recorded against it at the same cut as `probabilities` (up to four, with
`probabilities_total`). An insufficient line
never carries a market value, so a reader cannot mistake an empty section for a
reading. The shape is additive: `text` and `source` remain the contract, and a
consumer that does not recognise a shape ignores it.

There is deliberately **no render timestamp** in the output. The header prints
`render_time=omitted` and explains why: a wall clock would make two runs of the
same question differ, which the determinism requirement forbids. `as_of` is the
only clock the brief has.

## Narration (opt-in, read-only)

`janus narrate --as-of <ISO timestamp> [--watchlist A,B] [--benchmark SPY] [--json]`
turns the same deterministic payload into prose. The default path is an offline
template: one sentence per fact, each carrying that fact's stored source, and no
network call. It is the same brief, not a second answer.

An OpenAI-compatible endpoint can be enabled explicitly:

```bash
export JANUS_NARRATE_BASE_URL=http://127.0.0.1:8000/v1
export JANUS_NARRATE_MODEL=local-model
export JANUS_NARRATE_API_KEY=...        # optional for a local server
janus narrate --as-of 2026-11-28 --watchlist ACME,BETA --strict
```

The model is asked to rephrase only, and its reply is validated against the
payload's facts. A sentence is accepted only when every citation is a fact id in
the payload, every number in it also appears in the cited facts, it shares real
content with those facts, and it does not assert the opposite direction of a
value they state (`risk-on` against a cited `risk-off`, `collapsing` against a
cited `expand`). An invented citation, an uncited number, a sentence that cites
a fact and says nothing about it, or a reversed sentence is refused and listed
with a reason; `--strict` exits 3 when anything was refused or coverage is below
`--min-coverage` (default 0.95). `--input FILE` narrates a saved
`janus brief --json` payload without opening the store.

The support check is a deterministic heuristic — content-token overlap plus a
small polarity lexicon — not entailment. It catches the empty-sentence class and
the reversal class; it cannot catch every misstatement, so a cited sentence can
still misstate the fact it cites. `coverage` measures traceability, not truth:
do not read it as a correctness check and do not report it as one.

What the number counts depends on the path, and the difference matters when the
store is empty. On the provider path it is the share of facts restated by at
least one accepted sentence. On the offline template path every fact gets a
sentence, so that measure would always be `1.000000` and would say nothing on
its own; there `coverage` is the share of facts that rest on stored data,
counted as the facts whose text is not an `insufficient data —` line. A
read-out whose sections all report that nothing is stored therefore carries
`coverage = 0.000000`, a fully backed one carries `1.000000`, and a read-out
with one stored fact among four carries `0.250000`. Both figures are pure
functions of the payload at the requested cut: the same store and the same cut
always give the same number.

### Citation coverage on the committed mini set

`tests/test_narrate.py` measures citation coverage over the committed
`tests/fixtures/financebench-mini.json` through the committed loader. Each item
becomes one fact (the committed question plus its gold answer, the item id as
its stored source), the offline template narrates the payload, and the result is
re-run through the same validator a provider reply meets. Coverage is the share
of item facts restated by an accepted, cited sentence: 3/3 items,
`coverage = 1.000000`, against the `≥ 0.95` bar. The same test drops one citation
and asserts the number falls to `0.666667`, so the bar is pinned from both sides
and the number is not free.

The boundary is deliberate: the provider narrates, it never computes, ranks, or
writes. There is no store handle in the module and no provider SDK in the
default install. The provider key is read from `JANUS_NARRATE_API_KEY` only, not
from a command-line option and never from the payload. Each fact's `text` passes
through the same `redact()` mask boundary as the template path before it is
placed in the provider prompt, so credential-shaped substrings are masked in the
request while citation ids, numbers and direction remain intact. A
prompt-injection string in a stored headline is copied as data and still has to
satisfy the citation validator.

Residual prompt-injection risk, stated because the validator is a heuristic and
not an entailment check: accepted prose is still model prose. A hostile or
confused model can produce a sentence that cites the right fact, adds no number,
shares vocabulary with it, keeps its direction, and nevertheless misstates it.
What that cannot do is change the deterministic brief: the layer has no write
path, no store handle and no order path, so the facts, the forecast and the
settlement path are unchanged. Treat the narration as a reading of the brief,
never as the brief.

## Citation audit

`janus audit citations --as-of <ISO timestamp> [--watchlist A,B] [--benchmark SPY] [--min-coverage 0.66] [--json]`
reads the same four-section payload as `janus brief` and treats every fact line
as one claim. It does not change the brief or write to the store.

Sources appear in three shapes: one observation id (`regime`), a comma-joined
list of ids (`breadth`, `watchlist changes`), and `thesis:<id>` (`thesis
alerts`). Each token is resolved independently, so a mixed source would be
scored by its weakest part:

| ref resolves to | strength |
| --- | --- |
| an exact span (`janus spans list <id>` is non-empty) | 3 |
| a stored observation, or a stored thesis | 2 |
| unresolved | 0 |

`breadth` cites only the latest close while its moving average reads 200 closes
per entity, so every breadth claim is capped at 2 and carries `window_uncited`.
`watchlist changes` cites the first and last close of its 7-day window and is
not capped.

`coverage = cited / (claims - lookahead)` and
`strength_score = sum(strength) / (3 * (claims - lookahead))`. A lookahead claim
(an observation published after `as_of`, or a thesis created after it) leaves
both numerator and denominator and is listed separately. `insufficient data —`
lines are not claims and never enter either denominator. A zero denominator
gives `status=no_claims` with no score — never `0.0` or `nan`. Floats round to 6
places; `audit_hash` is the sha256 of the canonical JSON without itself.

Exit codes: 0 when coverage clears `--min-coverage` and no claim has an
unresolved ref or lookahead; 3 when the audit fails; 2 for a bad argument; 1
when the store cannot be opened.

Limitations:

- Only structured brief fact lines are claims; free text is not parsed.
- Conflict status uses the existing `conflict_key` semantics, so unkeyed
  headlines are not conflicts.
- Breadth's 200-close window is flagged, not cited line by line.
- The score measures citation traceability, not whether a claim is correct, and
  is not investment advice.

## Insufficient data

A section with nothing usable prints one line instead of an empty heading:

```
## breadth
insufficient data — no watchlist entity has 200 daily closes at or before 2026-11-28T00:00:00+00:00 (2 checked)
```

The text names what is missing and what the section would have needed. On an
empty store every section prints such a line and the command still exits 0 —
an empty store is a valid answer to "what did we know", not an error.

`GET /api/narrate` follows the same rule for the cut. An explicit `as_of`
earlier than the store's earliest covered observation is `400 invalid_request`,
because nothing can be read before coverage begins; a store that holds no
observation at all has no coverage to be before, so it answers `200` with the
same four `insufficient` sentences and `coverage` at `0.000000`.

## As-of before coverage

An `as_of` earlier than the store's oldest observation is not a valid question,
so it is an error rather than an empty brief:

```
$ uv run janus brief --as-of 2026-01-01
as-of 2026-01-01T00:00:00+00:00 is earlier than the store's earliest covered date 2026-03-23T21:00:00+00:00; nothing can be rendered before coverage begins
$ echo $?
1
```
