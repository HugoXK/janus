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
max_turnover=None)` normalises target weights to sum to one, then emits orders
sorted by symbol. Trades below `min_trade_notional` are skipped with
`reason: below_min_notional`. A sell is capped at the holding, so a zero target
can only close a position.

With `max_turnover`, whole trades are dropped in ascending `|delta_weight|`
order — the smallest deviation first — until the plan fits, with
`reason: max_turnover`; `truncated` records that it happened. `turnover` is the
sum of planned notional over NAV. The same inputs always produce the same
`plan_hash`.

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
| `janus portfolio show ACCOUNT --as-of T [--json]` | replay the book |
| `janus portfolio size --equity E --probability P --price P --payoff-ratio B --budget-weight W --max-weight M [--adv-usd A --participation R] [--json]` | size one position |
| `janus portfolio rebalance ACCOUNT --targets FILE --prices FILE --as-of T [--json]` | plan trades to target weights |
| `janus portfolio check ACCOUNT --limits FILE --as-of T [--json]` | evaluate the limits |

Exit codes: `2` for usage or a malformed input file, `3` for an unknown account,
a state conflict, or a time that moves backwards, and `1` when `check` reports a
`fail`.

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

`cash = 1 - sum(w)`, and the report writes `scale`, `sigma_p`, `dd` and
`budget_hash` so the whole thing can be recomputed from its own inputs. An
input probability is **not a return forecast**: it is a caller-supplied belief,
and the report is a research output, not advice and not an order.

`status` on the report (one field, one order, so a real failure cannot hide
behind a benign one):

| status | meaning |
|---|---|
| `zero_edge` | every name is flat (probability at or below 0.5, or under `min_notional`); `cli` exits 3 |
| `gross_scaled` | the capped weights summed past 100%; the book was scaled to full investment first, and `1/g` bound at or below the drawdown ratio, so `scale = 1/g` |
| `drawdown_scaled` | `dd` exceeded the budget; every weight was multiplied by `scale < 1` |
| `concentration` | one name carries more than half of the risk; warns, never cuts — cutting is a strategy decision |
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
2. **One window, one covariance.** `Σ` comes from the same trailing window for
   every name; no shrinkage, no regime weighting, no robustness (slice 2).
3. **No optimiser.** Weights come from Kelly plus caps, then one common scale;
   this is not mean-variance, risk parity or a cvxpy solve.
4. **No sector or roll-up view.** Concentration is per name only; sector
   aggregation belongs to slice 2. There is no MCP tool for it.

## Three limits of the model

1. **No broker and no execution.** There is no broker, no order routing, no
   fill simulation, and no execution path; `fill` records what the caller says
   happened. This is why the module can never claim a realized return.
2. **Long-only, no margin.** The ledger is long-only: no shorts, no financing,
   no FX, single currency per account, cash does not earn interest.
3. **Valuation only from explicit marks.** A position without a mark event is
   valued at its last fill price and named in `unpriced` with `priced: false`;
   it is never silently valued at zero. Prices are never fetched automatically.

Not in scope: mean-variance or risk-parity optimisation, covariance shrinkage
and robust estimation, sector roll-up, portfolio attribution, NAV time-series
export, and MCP tools. The covariance used by `## Risk budget` is the plain
sample estimator over one trailing window, and the doc says so above.

## Tests

`tests/test_portfolio_sizing.py`, `tests/test_portfolio_ledger.py`,
`tests/test_portfolio_rebalance.py`, `tests/test_portfolio_limits.py`,
`tests/test_portfolio_cli.py`, `tests/test_risk_budget.py`, and the
`version=17` cases in `tests/test_migrations.py`.
