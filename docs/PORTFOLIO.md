# Paper portfolio (JAN-100 / #65)

The forecasting loop ends at a probability. This module answers the next
question — how much to hold, what the book is worth, and when a limit is
breached — without touching a broker. It is a **paper** portfolio: events are
recorded, state is replayed, and rebalancing produces a plan rather than an
order.

Nothing here promises a return, and nothing executes. The core loop stays free
and local: an empty account, a hand-written fill, and `janus portfolio size` are
enough to use the whole chain.

## Events are the only fact

Two tables, added by migration `version=17`:

- `portfolio_account(id, currency, opened_as_of, opening_cash_cents)`
- `portfolio_event(event_id, account_id, seq, kind, as_of, payload, digest)`
  with `UNIQUE(account_id, seq)` and an index on `(account_id, as_of)`

`BEFORE UPDATE` / `BEFORE DELETE` triggers abort with
`portfolio_event is append-only`, so a stored event cannot be rewritten. Every
write also appends to the tamper-evident audit chain (`kind =
portfolio_event`) in the same transaction: a failed audit append rolls the fill
back rather than leaving an unchained event.

`PortfolioLedger.state(account, as_of=T)` replays events with `as_of <= T` in
`seq` order. Writes must not move backwards: a fill or mark earlier than the
account's last event is refused. Cash and cost basis are integer cents; the
stored payload digest is recomputed on every read, so a tampered payload is a
`PortfolioIntegrityError` instead of a wrong number.

Long-only is enforced at the write path: `sell` may only reduce an existing
holding, never open a short. Selling the whole position removes it from the
book.

## Sizing

`core/janus/portfolio/sizing.py` is a pure function — no store, no clock, no
RNG:

```
kelly         = (probability * payoff_ratio - (1 - probability)) / payoff_ratio
target_weight = min(max_weight, budget_weight, max(0, fractional_kelly * kelly))
shares        = floor(target_weight * equity / price)
```

A negative Kelly is flat, never short. When `adv_usd` and `participation_rate`
are given, the notional is capped at `participation_rate * adv_usd` (the caller
passes `capacity_bands[].max_notional_usd` verbatim; impact is not recomputed)
and `capacity_capped` is set. `min_notional` flattens a dust position instead of
generating a one-share order.

The card's parameter list omits `equity`, but its own formula and the
`portfolio size` command both need it, so `equity` is a required keyword.
Weights are rounded to 12 decimals, shares are floored with `Decimal` over the
textual inputs (no float dust), and two calls with the same inputs produce
byte-identical `to_dict()` output. `payoff_ratio` is an explicit assumption and
is echoed in the output.

## Rebalancing

`plan_rebalance(state, targets, *, prices, min_trade_notional=0.0,
max_turnover=None, cost_bps=0.0)` normalises target weights to sum to one, then
emits orders sorted by symbol. Trades below `min_trade_notional` are skipped with
`reason: below_min_notional`. A sell is capped at the holding, so a zero target
can only close a position.

With `max_turnover`, whole trades are dropped in ascending `|delta_weight|`
order — the smallest deviation first — until the plan fits, with
`reason: max_turnover`; `truncated` records that it happened. `turnover` is the
sum of planned notional over NAV. The same inputs always produce the same
`plan_hash`.

`cost_bps` is an optional one-way linear fee in basis points (1 bps = 0.0001)
applied to the notional of the final orders, after any `max_turnover` drops:
`estimated_cost = round(sum(order.notional * cost_bps / 10000.0), 6)`. It
never changes turnover or which orders are kept, and zero orders cost `0.0`.
A non-numeric, non-finite or negative `cost_bps` raises `RebalanceError`
(CLI exit `3`). The default `0.0` leaves JSON, text and `plan_hash`
byte-identical to the pre-cost plan; with `cost_bps > 0`
the JSON adds `cost_bps` and `estimated_cost`, `plan_hash` covers both fields,
and text adds an `estimated_cost=` line. The CLI exposes it as
`--cost-bps FLOAT` (default `0.0`); a non-numeric value is a usage error
(exit `2`).

## Limits

`check_limits(state, limits, *, sector_of)` reports five readings:
`max_position_weight`, `max_sector_weight`, `max_gross_exposure`,
`max_drawdown`, and `min_cash_weight`. Each one is a `RiskThreshold` from
`forecast/risk.py` (the same type the model scorecard uses) with the actual
value beside it, in state `ok`, `warn` or `fail`:

- caps warn at 80% of the limit and fail at the limit;
- `min_cash_weight` is `lower_is_worse` and warns at 125% of the floor;
- `ok` is true unless something fails; warnings are listed but do not block.

A held symbol that is missing from `sector_of` is a `ValueError` naming the
symbol, not a silent "unknown" sector. The CLI reads `sector_of` from the limits
file and accepts `--sectors FILE` as an override.

## `as_of` is mandatory on every read

No command falls back to "today". `show`, `rebalance` and `check` require
`--as-of`; a naive timestamp is a usage error (exit 2). Replay at `T` ignores
events after `T`, so appending later fills or marks leaves the `--json` output
for `T` byte-identical, and the same `as_of` twice yields the same
`state_hash`. The JSON output contains no clock reading, path, or random id.

## CLI

| Command | Purpose |
| --- | --- |
| `janus portfolio init ACCOUNT --cash N --as-of T` | open the paper account |
| `janus portfolio fill ACCOUNT SYMBOL buy\|sell QTY --price P --source S --as-of T` | record a fill (`--fees` is an absolute amount) |
| `janus portfolio mark ACCOUNT SYMBOL --price P --source S --as-of T` | record an explicit valuation |
| `janus portfolio show ACCOUNT --as-of T [--report-currency CODE] [--json]` | replay the book, optionally converting NAV to a report currency |
| `janus portfolio history ACCOUNT --as-of T [--report-currency CODE] [--json \| --csv]` | export the NAV series at explicit cuts, optionally converted per cut |
| `janus portfolio size --equity E --probability P --price P --payoff-ratio B --budget-weight W --max-weight M [--adv-usd A --participation R] [--json]` | size one position |
| `janus portfolio budget --prices FILE --as-of T --equity E --forecast SYM=P ... [--from-ledger --ledger-horizon H --db PATH] [--drawdown-budget D --horizon N --confidence C --max-weight M --participation R --shrinkage L\|auto --sectors FILE] [--json]` | spend one drawdown budget across the book |
| `janus portfolio risk --prices FILE --weights FILE --as-of T [--equity E --confidence C --horizon N --window W --min-observations K --factors FILE --stress FILE --sectors FILE] [--json]` | VaR/CVaR, component risk, optional sector roll-up, factor betas and stress for an explicit book |
| `janus portfolio stress-replay --prices FILE --weights FILE --as-of T --start D --end D [--factors FILE] [--json]` | deterministic historical replay of the current weights over a past window, optional factor propagation |
| `janus portfolio rebalance ACCOUNT --targets FILE --prices FILE --as-of T [--cost-bps BPS] [--json]` | plan trades to target weights, optionally estimating linear cost |
| `janus portfolio check ACCOUNT --limits FILE --as-of T [--json]` | evaluate the limits |

Exit codes: `2` for usage or a malformed input file, `3` for an unknown account,
a state conflict, a time that moves backwards, an unknown or invalid currency,
or a missing/unusable FX rate, and `1` when `check` reports a `fail`.

`history` exports the replay at the distinct `portfolio_event.as_of` timestamps
of the account at or before `--as-of`, in ascending order, plus the terminal
`--as-of` (deduplicated when it equals the last event time). Each point is
`state(account_id, as_of=cut)` — no calendar stepping and no second valuation
rule. `--json` returns `{account_id, currency, as_of, points, history_hash}`;
each point carries `as_of`, `nav`, `cash`, `high_water_mark`, `drawdown`,
`unpriced` and `state_hash`. `history_hash` is the SHA-256 of the canonical
JSON of `points` alone (`sort_keys=True, separators=(",", ":")`). `--csv` writes
the RFC4180 rows `as_of,cash,nav,high_water_mark,drawdown,unpriced,state_hash`,
with `unpriced` joined by `;`; combining `--json` and `--csv` is exit `2`.

### Reporting NAV in another currency

`show` and `history` accept `--report-currency CODE` (three-letter uppercase,
e.g. `USD`, `HKD`). Omitting it, or passing the account currency, is an
identity: every field, hash and byte of text/JSON/CSV output matches the
default report; no FX row is required.

For a different report currency, each holding is valued in its own currency —
the security's currency from the cut-visible `SecurityMaster` row, falling back
to the account currency when that instrument has no master row — and cash is
the account currency. Each amount is converted at the `as_of` cut using only
the point-in-time `janus fx` store (`rate()`/`convert()`), so a later rate can
never fill an earlier history point and an earlier rate is never back-filled
into a later one. A direct rate is preferred; the exact inverse of the opposite
pair is accepted. Cross-rates are not synthesized. Missing rates, unknown or
invalid currency codes, and unconvertible amounts raise a typed `FxError` and
exit `3`, naming the pair or symbol; there is no silent `1:1` or zero.

`show` adds `report_currency`, `nav_report`, `cash_report` and sorted/deduped
`fx_rates` (entries `{base, quote, rate, rate_as_of}`) to JSON and names the
report NAV in text. The original replay, `nav`, `cash` and `state_hash` remain
the account-currency values. Each `history` point adds `nav_report` and
`cash_report` converted at that point's own cut; the top level adds
`report_currency` and a sorted/deduped `fx_rates` across the points, and
`history_hash` covers the points as actually reported. Converted `--csv` appends
`report_currency,nav_report,cash_report`; unconverted output is unchanged.

Limits file (`--limits FILE`), with sectors optional but required to check
concentration:

```json
{
  "max_position_weight": 0.2,
  "max_sector_weight": 0.35,
  "max_gross_exposure": 0.95,
  "max_drawdown": 0.2,
  "min_cash_weight": 0.05,
  "sector_of": {"AAPL": "tech", "MSFT": "tech", "XOM": "energy"}
}
```

## Risk budget

Per-name sizing (`## Sizing`) spends each name's own slice of the budget and
never looks at how the names move together. `janus portfolio budget` spends the
drawdown budget as one scarce resource across the whole book:

```
w_i   = min(max_weight, budget_weight, 1/2 * kelly_i, participation * adv_i / equity)
Σ     = sample covariance of daily returns over the trailing window (252 sessions, min 60)
g     = max(1, Σ_i w_i)                            the gross clamp, applied first
h     = w / g                                      the book that is actually held
σ_p   = sqrt(h' Σ h)                               measured on h, never on w
dd    = z(confidence) * σ_p * sqrt(horizon)        z(0.95) = 1.6449
scale = min(1/g, drawdown_budget / dd)             every weight is multiplied by it
risk_contribution_i = w_i (Σ w)_i / (w' Σ w)       sums to 1 over the names held
```

`σ_p` and `dd` describe the gross-scaled book `h`, not the pre-clamp `w`: `σ_p`
is not scale-invariant, so measuring it on `w` would publish the volatility of
a portfolio the report does not return, and `dd` would inherit the gross factor
that was removed. They stay on `h` so `dd` remains the budget arithmetic that
chose `scale`; `scale` maps `h` to the book the report returns. Risk
contributions are recomputed on the final kept book after the post-scale
`min_notional` drop, because scale-invariance does not survive a name leaving
the book.

### Shrinkage

`--shrinkage λ` (default `0.0`) estimates the covariance one step away from the
sample matrix:

```
Σ̂ = (1 - λ) Σ + λ F        F_ij = σ_i σ_j ρ̄   (i ≠ j),   F_ii = σ_i²
```

`ρ̄` is the mean off-diagonal sample correlation, `σ_i` the sample volatility,
so `F` is the constant-correlation matrix and `λ = 1` gives every pair the same
correlation. `--shrinkage auto` fits the Ledoit & Wolf (2004) constant-correlation
intensity on the same aligned return window (columns demeaned, effective sample
size `n = T - 1` matching `ddof=1`), clamped to `[0, 1]`; fewer than three moving
names or a degenerate target returns `λ = 0`, and a name flat over the aligned
window does not contribute a correlation. The fit is deterministic and uses no
data after `--as-of`. The λ actually used is printed and recorded in the report
(`shrinkage_applied`); passing that number back as `--shrinkage λ` reproduces
the auto report byte for byte. `λ = 0` reproduces the unshrunk report byte for
byte: `shrinkage_applied` and `sector_weights` are left out of the digested
payload until the applied value is non-zero or the caller uses `--sectors`, so a
default report keeps slice 1's `budget_hash` — pinned by a literal golden hash
in the test file, taken from the code at `6483e3c`. The report stays
reproducible from its inputs: `auto` records the fitted number, never a random
draw or a clock value.

`--sectors FILE` takes a two-column CSV, `symbol,sector`. It must name every
symbol in the book and nothing else — a missing sector or an unknown symbol is
refused by name rather than bucketed. Each sector is printed with the sum of the
final weights, and a sector above half the book sets `status=concentration` on
the same rule that already looks at a single name.

`cash = 1 - sum(w)`, and the report writes `scale`, `sigma_p`, `dd` and
`budget_hash` so the whole thing can be recomputed from its own inputs. An
input probability is **not a return forecast**: it is a caller-supplied belief,
and the report is a research output, not advice and not an order.

`status` on the report (one field, one order, so a real failure cannot hide
behind a benign one). The first matching row wins, top to bottom — a book that
is both sector-concentrated and capacity-capped reports `concentration`, and the
cap is read from the per-name `status` instead of the headline:

| status | meaning |
|---|---|
| `zero_edge` | every name is flat (probability at or below 0.5, or under `min_notional`); `cli` exits 3 |
| `gross_scaled` | the capped weights summed past 100%; the book was scaled to full investment first, and `1/g` bound at or below the drawdown ratio, so `scale = 1/g` |
| `drawdown_scaled` | `dd` exceeded the budget; every weight was multiplied by `scale < 1` |
| `zero_variance` | at least one name is flat over the aligned window; the book volatility is measured on the names that move, and that name carries no risk and no correlation |
| `concentration` | one name carries more than half of the risk, or `--sectors` puts more than half the book in one sector; warns, never cuts — cutting is a strategy decision |
| `capacity_capped` | at least one name sits exactly at `participation * adv / equity` |
| `ok` | none of the above |

`sized` per name can also be `below_min_notional` (weight 0 with that reason,
never silently dropped), and a thin or flat history raises
`insufficient_history` naming the symbol and the observation count instead of
returning a zero-volatility book.

Four limitations, stated because they change what the number means:

1. **The drawdown is parametric, not a path.** `dd` is a normal-quantile proxy
   over the horizon; it is not a historical drawdown, not a Monte Carlo path,
   and not a worst case.
2. **One window, one covariance.** `Σ` (or its shrunk form `Σ̂`) comes from the
   same trailing window for every name; no regime weighting and no robust
   estimator. `--shrinkage auto` fits the Ledoit-Wolf constant-correlation
   intensity on that one window; it does not choose a window, a regime, or a
   different target.
3. **The Kelly budget is not mean-variance.** Weights come from Kelly plus caps,
   then one common scale; that path is unchanged. `janus portfolio optimize`
   (`core/janus/portfolio/optimizer.py`) is the separate constrained allocator,
   not a silent change to this report.
4. **The budget's sector view is a sum, not a model.** `--sectors` adds weights
   within a sector in the budget report; `janus portfolio risk --sectors` adds
   the additive sector roll-up of parametric VaR described below. Neither is a
   sector covariance model or a sector limit. The same deterministic budget
   report is exposed through the `janus_portfolio_budget` MCP tool, so the CLI
   and MCP share one contract.

## Three limits of the model

1. **No broker and no execution.** There is no broker, no order routing, no
   fill simulation, and no execution path; `fill` records what the caller says
   happened. This is why the module can never claim a realized return.
2. **Long-only, no margin.** The ledger is long-only: no shorts, no financing,
   cash does not earn interest, and the ledger's base account currency is
   single-currency. `portfolio show`/`history --report-currency` can translate
   NAV and cash for reporting using cut-visible FX, but fills, marks, risk
   budgets and rebalance plans remain in the account currency and are not
   converted.
3. **Valuation only from explicit marks.** A position without a mark event is
   valued at its last fill price and named in `unpriced` with `priced: false`;
   it is never silently valued at zero. Prices are never fetched automatically.

Not in scope: robust (non-shrinkage) covariance estimation and return
attribution. Sector risk decomposition is limited to the additive
parametric-VaR roll-up from `janus portfolio risk --sectors`; there is no
sector covariance model or sector limit.
`janus portfolio optimize` adds gross sector caps only, not a sector risk model.
The covariance used by `## Risk budget` is the sample estimator shrunk toward a
constant-correlation target, and the doc says so above.

### Reading the report as data

`--json` prints the report as one object, and `janus_portfolio_budget` on the MCP
server returns the same object: both call `budget_payload(report)`, the exact
dict the digest covers, plus `budget_hash`. So a reader can verify a report by
hashing what it was handed, with no second rule to learn:

```
janus portfolio budget ... --json | python -c 'import hashlib,json,sys; d=json.load(sys.stdin); h=d.pop("budget_hash"); print(h == hashlib.sha256(json.dumps(d, sort_keys=True, separators=(",",":")).encode()).hexdigest())'
```

### Reading the probabilities from the ledger

`--from-ledger` replaces repeated `--forecast SYM=P` with a read of the forecast
ledger, so every probability in the report is attributable to the prediction it
came from. It is a **read**: it writes no rows — nothing is inserted, settled or
back-filled (`--db` still opens the store, which creates and migrates the file if
the path is new).

- The instrument is `Thesis.entity_id` (joined through `Prediction.thesis_id`),
  never `Prediction.target`. `target` says *what* is predicted — `direction`/`up`
  is the repository's P(up) convention — and reading it as a ticker would build a
  book of a company called DIRECTION.
- Candidates are the directional predictions at or before `--as-of` whose
  horizon string equals `--ledger-horizon` and which were **still held at that
  cut**: unsettled, or settled with `outcome.realized_at` after `--as-of`. A
  position settled after T was held at T, so it stays in the T report; one
  settled at or before T is history and is out. `--as-of` is therefore the same
  cut the MCP service makes for settled history, not today's row read late. `--ledger-horizon` is the prediction
  horizon (`5d`); `--horizon` is the drawdown proxy's session count. They are not
  interchangeable and the CLI does not convert between them.
- One probability per symbol: the newest `(created_at, id)` row wins for a single
  model version, and a `created_at` tie is broken by `id` so a replay is
  byte-identical. Two different `model_version`s at the same horizon are
  **refused** with both versions named — averaging would publish a number no
  model produced, and `budget_hash` would then cover it.
- A prediction with `probability is None` is named under `ledger.excluded`; it is
  never read as `0` and never silently dropped. A thesis formed after `--as-of`
  is excluded by name too: a backfilled `as_of` on the prediction does not make a
  position that had not been formed yet into one the book held. A ledger symbol the price panel
  does not carry is named under `ledger.unpriced` and kept out of the sizing.
- `--from-ledger` and `--forecast` are exclusive, `--db` is required (the ledger
  has to be named, not guessed), and a horizon with no prediction held at the cut
  exits `2` rather than publishing an empty book.

The `ledger` key is inside the digest, so the payload still verifies with the
one-liner above — and the `budget_hash` of a ledger report differs from that of
the equivalent typed book, because provenance is part of what was published. The
key names `horizon` as well as `as_of`: a digest that cannot reproduce which rows
it covered is not provenance. Both the text and the `--json` form print that same
ledger-bearing hash — one report, one hash.

The defaults show up in `to_dict()` but not here: `shrinkage_applied` and
`sector_weights` appear only when the applied λ is non-zero (`--shrinkage` above
zero or a non-degenerate `auto` fit) or the caller used `--sectors`, which is
what keeps a default report hashing exactly as slice 1 did. The MCP tool
takes the panel as **CSV text** rather than a path, because an MCP caller has no
filesystem and a path argument would turn a read tool into a file reader; the
arithmetic is the same `risk_budget` call, not a copy.

## Risk attribution: VaR/CVaR, components, factors and stress

`janus portfolio budget` answers *how big may the book be*. `janus portfolio
risk` answers *where does the risk sit, and what breaks it*. It reads a close
panel and an explicit weight vector; it does not size, optimise, recommend or
execute.

```bash
janus portfolio risk \
  --prices prices.csv --weights weights.json \
  --as-of 2026-03-02T00:00:00+00:00 \
  --confidence 0.95 --horizon 20 \
  --factors factors.csv --stress scenarios.json \
  --sectors sectors.csv --json
```

`weights.json` is a symbol → target-weight object. Weights must be finite,
non-negative and sum to at most `1.0`; the remainder is reported as
`cash_weight`. A symbol absent from the panel, a weight above the budget, or a
naive `--as-of` exits `2`. Too little aligned history exits `3`. The repeatable
`--sectors FILE` option takes the same `symbol,sector` CSV as `portfolio
budget`; every held symbol needs a non-empty sector, CSV duplicate/empty rows
are refused naming the file and symbol, and a map entry outside the book is
refused naming the extra symbol(s).

### What the numbers mean

- **Parametric VaR/CVaR** use the sample covariance of aligned daily returns,
  the normal quantile at `--confidence`, and `sqrt(--horizon)` scaling. CVaR is
  the closed-form normal tail mean, not a historical average.
- **Historical VaR/CVaR** compound the weighted daily series and take the loss
  quantile of overlapping `--horizon`-session returns. The two can disagree;
  both are published so a fat tail is visible rather than averaged away.
- **Component VaR** is each name's additive share, `w_i (Σw)_i / σ_p² · VaR`.
  The components sum exactly to the parametric VaR, and `share` sums to `1`
  (or to `0` when the book has no variance).
- **Sector roll-up** (`--sectors`) groups the name rows by sector: `weight` is
  the sum of name weights, `component_var` is the sum of name component VaRs,
  `share` is `component_var / parametric_var` (0.0 for a zero-variance book),
  and `symbols` lists the contributing names. Rows are sorted by sector and
  sum to the portfolio parametric VaR; this is an additive decomposition of
  parametric VaR, not a sector covariance model or a sector limit. Without
  `--sectors`, the payload has no `sectors` key and `risk_hash` is unchanged.
- **Factor betas** come from one OLS regression of the portfolio's weighted
  daily return on an operator-supplied wide factor-return CSV
  (`date,factor1,...`). The report includes R²; a factor panel needs no prices
  and is never fetched.
- **Stress scenarios** apply explicit shocks to the book. A `"*"` shock covers
  every held name; a shock naming a symbol outside the book is refused rather
  than ignored. `worst_historical_day` is always reported as a named scenario,
  with its date, so the worst observed session cannot be lost in an aggregate.

### Point-in-time and determinism

Bars after `--as-of` are dropped before any return is computed; a future bar
cannot move a past report. Names and sector rows are sorted, ties are stable,
and the payload (including `sectors` when `--sectors` is given) carries a
`risk_hash` over every field except itself:

```bash
janus portfolio risk ... --json | python -c 'import hashlib,json,sys; d=json.load(sys.stdin); h=d.pop("risk_hash"); print(h == hashlib.sha256(json.dumps(d, sort_keys=True, separators=(",",":")).encode()).hexdigest())'
```

The same panel, weights and parameters produce the same digest on any machine.
`zero_volatility` is a status, not an error: a flat book reports zero VaR and
zero components rather than dividing by zero.

### Historical stress replay

`historical_stress_replay(prices, weights, *, as_of, start, end, factor_returns=None, factor_betas=None)` (and
`janus portfolio stress-replay`) revalues the **current** weights over `start <= date <= end <= as_of`, dropping
rows after `as_of` so a future bar cannot change the report or `replay_hash`. Naive `as_of`, `end > as_of`, empty
or under-two-observation windows, unknown symbols, invalid weights and missing/non-finite closes fail closed
(`RiskInputError`/`InsufficientRiskHistory`; CLI exits `2`/`3`) naming the offending value; no forward-fill.
Days report `date`, `portfolio_return`, `portfolio_loss` and compounded `cumulative_loss`; the report adds
sorted `symbols`, `window_observations`, worst day/date, `provenance` and `replay_hash`. With `--factors`,
contributions (`beta * factor_return`) plus residual equal the day's return within `1e-12`; without factors
attribution is `null`. Outputs are sorted, RNG- and clock-free, write no store, and are byte-identical across
row order and `PYTHONHASHSEED`.

### Limits

The estimator is still the sample covariance over one trailing window; there is
no regime weighting, robust estimator, EVT or Monte Carlo simulation. Betas are
univariate OLS, not a multi-factor risk model with idiosyncratic covariance.
The sector roll-up is an additive decomposition of parametric VaR, not a
sector covariance model or a sector limit. Stress scenarios remain
caller-authored; replay holds current weights over one historical window via
supplied factor betas, without historical position reconstruction or a
multi-factor risk model. Research only: no order, no broker path.

## Tests

`tests/test_portfolio_sizing.py`, `tests/test_portfolio_ledger.py`,
`tests/test_portfolio_rebalance.py`, `tests/test_portfolio_limits.py`,
`tests/test_portfolio_cli.py`, `tests/test_portfolio_risk.py`, `tests/test_risk_budget.py`,
`tests/test_mcp_portfolio_budget.py`, `tests/test_risk_budget_ledger.py`, and the
`version=17` cases in `tests/test_migrations.py`.
