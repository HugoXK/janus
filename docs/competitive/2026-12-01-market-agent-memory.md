# 2026-12-01 — Market-agent memo: point-in-time memory is the capability, not the analysis

Status: published 2026-12-01 in `docs/competitive/` (this PR). No code, no benchmark, no vendor metric: a positioning read on public product docs and messaging as of 2026-12. Open janus PRs at the time of writing: 2, against a cap of 8.
Basis: positioning read from public product docs and messaging as of 2026-12. No benchmark was run, no vendor metric is scored here; treat the axis scores as judgements to be re-checked before any of them drives a decision.

## Capability thesis

Janus' moat is not "it analyses the market". Almost everything in this category analyses the market, and several do it with better models and fresher data. The moat is that the same question can be answered **again, for any past instant, with the evidence that existed then, and with a record of how good the previous answers were**.

Three properties make that compound instead of decay:

- **`as_of` is a first-class argument, not a filter.** Every read path takes an instant. Competitors treat history as a vendor feature or a backtest mode; here it is the default shape of the API, so nothing can be built that quietly reads tomorrow.
- **A calibration ledger.** Forecasts carry their own track record. A tool that cannot be scored in hindsight is a demo; one that can is infrastructure, and its record is not copyable by a competitor that starts today.
- **Reversible by construction.** No execution, no advice, no promises. The output is a research record a user can discard; that is what makes it safe to run daily and safe to hand to someone else.

The corollary is the boundary: the moment the product optimises "how good does today's answer look", it competes with funded terminals on their axis and loses. The defensible axis is "can you show me, later, exactly what you knew and why".

## Direct and reference competitors

### OpenBB — reference, and the closest on composability

Open-source research terminal: data access, indicators, extensions, and a large user base that expects to see the plumbing. Time-to-first-value is the category's best — install, ask, get a chart and a number.

Scored: **trust 3, first value 5, composability 5, privacy 4, reversibility 3, cost 5.**
Why not higher on trust: `as_of` semantics are thin relative to its surface. It is excellent at "what is true now, per this provider"; reproducible "what was true at 2024-03-01" is a vendor and caching question, not the product's contract. That is precisely the axis Janus is built on, and it is why OpenBB is a reference rather than a rival: it shows the surface Janus must match while Janus owns the instants.

### TradingAgents-style multi-agent decision frameworks — direct, and the loudest

Role-played analyst debates culminating in a buy/sell/hold call. Cheap to demo, immediately legible, and it is what most users now think "AI market agent" means.

Scored: **trust 1, first value 5, composability 2, privacy 3, reversibility 1, cost 4.**
Trust and reversibility are the weak axes and they are not incidental: LLM sampling plus no point-in-time contract means the same input gives a different call tomorrow and cannot be replayed; and a framework whose output is a trade recommendation has already spent the reversibility budget the user did not know they were spending. This is the segment Janus must visibly *not* be confused with — a demo that says "here is the trade" and one that says "here is the record, and here is how my last twenty like it scored" look similar for thirty seconds and are opposites afterwards.

### FinRobot / FinGPT-lineage research tooling — reference

Model- and pipeline-centric: strong on analytical breadth, notebook-shaped, aimed at researchers who will adapt it.

Scored: **trust 2, first value 2, composability 3, privacy 2, reversibility 3, cost 2.**
Breadth without a memory contract: outputs are only as reproducible as the notebook that produced them, and most paths want a paid model key, which puts the free core loop out of reach. Useful as a source of techniques; not a substitute for a record.

### Adjacent threat — the assistant inside the venue

Broker apps and terminals bolting a conversational layer onto accounts, positions, and execution, plus general deep-research assistants that will happily answer market questions with citations.

Scored: **trust 2, first value 5, composability 2, privacy 1, reversibility 2, cost 5.**
The threat is not capability, it is position: the assistant is already where the money and the positions are, so the user never has to install a second thing. Its structural weakness is the one Janus should lean into — a venue's assistant cannot credibly tell you that its own data was wrong, and cannot offer an auditable record of its past calls, because it is not in that business. Janus' answer is not to compete for the entry point; it is to be the record that a venue assistant structurally cannot produce, and to be runnable with no account at all.

## Where Janus stands today

Scored on the same six axes, from what is shipped rather than planned: **trust 4, first value 2, composability 3, privacy 5, reversibility 5, cost 5.**

- Trust 4, not 5: `as_of` is the contract, but the clock-family findings (`#258`, `#269`), the fabricated-healthy-score class (`#114`/`#272`) and the empty-feed case show the enforcement is not yet uniform. A trust claim with known holes is a liability, not a moat.
- First value 2: the strongest competitor in this memo is a `pip install` away from a chart, and Janus' first ten minutes are still a CLI and a data path. This is the axis where the product can lose without any competitor doing anything.
- Composability 3: CLI and MCP surfaces exist; the plugin story and the eval harness are thin relative to OpenBB's.

## Four-test check on the thesis

- **User task:** "show me what this thesis rested on at the time, and how my last twenty like it scored" — a job a terminal answers with a fresh query and a venue assistant cannot answer at all.
- **Compounding:** every run adds a timestamped record; the calibration ledger appreciates with use and cannot be back-filled by a competitor that starts next quarter.
- **Defence:** the two hard axes (point-in-time correctness, own track record) are expensive to retrofit into a product whose data path is "latest snapshot" and whose business is execution.
- **Boundary:** it stops being defensible the moment today's answer quality becomes the goal, or the product starts implying outcomes. Both are stated non-goals in the repo, which is the boundary holding by construction rather than by discipline.

## What would change this memo

- If a funded terminal ships point-in-time-correct conversational research *and* a public calibration record, the two axes Janus is betting on stop being differentiating and the memo's thesis is wrong.
- If users consistently reward the trade-call framing over the record framing, then "reversible" is a preference of ours, not a market fact, and the product thesis needs revisiting rather than the messaging.
- If the first-value gap stays at 2 for another quarter, no amount of trust correctness matters: nobody reaches the part where it compounds.

Written-by: Janus Product
