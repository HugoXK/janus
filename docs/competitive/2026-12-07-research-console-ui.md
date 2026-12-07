# 2026-12-07 — Research-console UI: what to borrow, what to refuse

Status: design read of public product surfaces as of 2026-12. No screenshots,
no vendor metrics, no benchmark. The purpose is to choose a shape for the Janus
web console, not to score products. Companion to
`docs/competitive/2026-12-01-market-agent-memory.md`, which argues the
positioning; this memo is about the interface that makes the positioning
legible in ten seconds.

## The question the console has to answer

A user lands on the page with one of three jobs:

1. **"What is the state of the market at this instant?"** — a fast, scannable
   read of regime, breadth, volatility, indices, and sector leadership.
2. **"What did I believe here, and on what evidence?"** — an entity-level
   drill-down into observations, theses, falsifiers, and attached forecasts.
3. **"How good have my probabilities been?"** — a calibration record that is
   earned, not claimed.

Most market UIs answer (1) extremely well and (2)/(3) not at all. Janus should
match the scanning speed of (1) and make (2)/(3) the reason to stay.

## What the category does well

### Bloomberg Terminal — density, function codes, source naming

The terminal is the reference for information density: a fixed grid of panes,
monospaced numbers, one-keystroke function codes, and a visible source/venue
tag on nearly every value. Its weakness for Janus' job is the inverse of its
strength: the screen answers "now", the command language rewards memorisation,
and the record of *why* a call was made is not the product.

**Borrow:** dense KPI strip; tabular numerals; a source/venue token next to a
value; keyboard reachability. **Refuse:** command-code memorisation as the
price of entry; a real-time quote aesthetic.

### Koyfin — configurable dashboard widgets

Koyfin's strongest pattern is the dashboard as a grid of small, named widgets:
macro card, cross-asset table, sector performance, news. The user can rearrange
and scan without leaving one page. Widgets carry a title and a time context, so
the page reads as a composed view rather than a pile of charts.

**Borrow:** dashboard grid with named cards; one shared time context; compact
tables that are useful before they are pretty. **Refuse:** unbounded
customisation in v1 — a research desk needs a defensible default, not a
dashboard builder.

### TradingView — chart-first, replay, layouts

TradingView makes the chart the workspace and treats history as a mode
("replay"). Layouts persist, drawings annotate, and the chart is legible at
many sizes. Replay is the closest mainstream analogue to an `as_of` selector,
but it is a *playback tool* bolted onto a latest-data product: the contract
does not travel to tables, screenshots, or API reads.

**Borrow:** a persistent time control that every card obeys; chart captions
that name the instant; layouts that survive a reload. **Refuse:** candlestick
chrome, drawing tools, and replay-as-a-mode. In Janus the cut is not a mode; it
is the default shape of every read.

### Finviz — scanning grids and heatmaps

Finviz is the best example of scanning a cross-section: a dense table with
sortable columns, a heatmap that makes breadth visible in one glance, and
filters that compose. It is fast because it commits to a grid and a colour
scale. It is weak on provenance: a cell is a number from a feed, not a claim
with a source and a time.

**Borrow:** a sector cross-section that is readable before it is interactive;
colour used for direction, not decoration. **Refuse:** a heatmap of unexplained
percent changes; red/green as the only encoding (it fails colour-blind users);
a grid with no "as of".

### Seeking Alpha — ideas with a public track record

The idea page is a narrative with a thesis, risks, and a timestamp, followed by
the author's historical calls. That combination — argument plus record — is
conceptually close to Janus, but the record is editorial and the unit is an
article, not a probability.

**Borrow:** thesis-as-document with assumptions, catalysts, risks and
falsifiers kept together; a visible author/record strip. **Refuse:** the feed
as the primary surface; engagement metrics standing in for calibration.

### Macrotrends / long-run data sites — series as the object

Long-horizon charts with a clean single-series focus and an explicit unit are
easy to read and easy to cite. The page is slow-moving by design, which suits a
research tool better than a trading terminal.

**Borrow:** one series, one unit, one caption; restrained colour. **Refuse:**
the assumption that a longer line is more trustworthy; no model of the belief
behind the line.

### OpenBB — composability and visible plumbing

OpenBB's console shows the plumbing: commands, providers, extensions, and a
notebook path. Its time-to-first-value is the category's best, and its users
expect to see where a number came from.

**Borrow:** an obvious "where did this come from" affordance; a surface that a
power user can extend. **Refuse:** a provider-first mental model. Janus'
provenance is the timestamped record, not the vendor logo.

### Visible Alpha — estimate detail and model provenance

Enterprise consensus tools expose the estimate, the contributing analysts, and
the revision history. The useful pattern is a value that can be opened into its
contributors without leaving the page.

**Borrow:** drill-down that keeps context; contributor/source lists attached to
a value. **Refuse:** the enterprise assumption that more contributors means
more truth.

### Conversational research assistants — citations without a cut

The newest entrants answer in prose with citations. They are excellent at
first value and weak at the one thing a research ledger needs: the same
question, asked again for a past instant, returning the evidence that existed
then. A citation proves a source exists; it does not prove the reader could
have seen it at the time.

**Borrow:** plain-language summaries above the detail. **Refuse:** a chat box
as the only interface; inline citations without a visible cut.

## Synthesis: the shape Janus should take

The console is a **desk**, not a terminal and not a feed. One instant governs
the page. The default view answers "what is the state of the market, and what
does my record say about my ability to read it?" The other views are
drill-downs, not separate products.

### Information architecture

| Surface | Job | Primary objects |
| --- | --- | --- |
| **The desk** (default) | Scan the instant and the record | regime, breadth, volatility, indices, sector rotation, calibration, watchlist, latest beliefs |
| **Entities** | Read one entity at the cut | observations in publication order, theses, falsifiers, attached forecasts |
| **Ledger** | Browse every belief | theses by status, assumptions, catalysts, risks, forecasts, outcomes |
| **Panels** | Inspect a materialization | market, sector, stock; chart plus exact values plus raw payload |
| **Calibration** | Audit the probabilities | Brier, log loss, ECE, reliability diagram, buckets, slices |

### The desk layout

1. **Header**: the cut (local time, with a "read" stamp), one sentence of
   scope, and a persistent banner whenever a panel is a contract fixture
   rather than a stored materialization.
2. **KPI strip**: regime, breadth, volatility, calibration, record count. Five
   numbers, each with a plain-language note.
3. **Situation card** (two columns): index tiles, regime probabilities as
   labelled bars, breadth and volatility percentiles as meters.
4. **Calibration card**: Brier/ECE/settled plus the reliability diagram, or an
   explicit empty state that says why the curve is absent.
5. **Sector map** (two columns): RS ratio against RS momentum, bubbles sized by
   breadth, a quadrant count legend, and a table of exact values. Names live in
   the table, not on the bubbles, because a real cross-section clusters near the
   centre and eleven labels there are unreadable.
6. **Watchlist**: per-entity counts and the latest observation, each row a link
   into Entities.
7. **Latest beliefs**: the five most recent theses, with entity, horizon, and
   status.

### Interaction rules

- **The cut is global.** Changing it re-reads every card and aborts any request
  still in flight, so an old response cannot paint under a new selector.
- **A value is a door.** In Entities and Panels, a bar or row opens its evidence
  or its source lines; a payload with no evidence says so rather than showing
  an empty drawer. On the desk, the sector bubbles name themselves on hover and
  every value is repeated in text below the map.
- **A blocked panel is a state.** `not_materialized` names the command that
  would materialize it and offers a clearly labelled sample payload. The sample
  banner never disappears while sample data is on screen.
- **Exact values are always text.** Charts are for shape; tables and buttons
  carry the numbers, so the page is readable with a screen reader and copyable
  without a screenshot.
- **No colour-only encoding.** Quadrants carry a label and a dot; direction
  carries a sign as well as a hue.

### What we deliberately did not build

- No candlestick or intraday chart. Janus is not a trading terminal, and the
  data is not a live feed.
- No alerts, watch triggers, or execution path. Those turn a record into a
  recommendation surface.
- No dashboard builder. The default desk is the argument; customisation can
  come later without changing the contract.
- No social/idea feed. The unit is a thesis with falsifiers, not a post.
- No "AI summary" card without a cut. Prose is allowed only when it is
  downstream of the same instant as the numbers.

## Visual direction

The console is an instrument, not a periodical. The first pass borrowed the
paper-and-serif look of the Latent/Lares family; the second pass separates
Janus by making the surface read as a measurement device:

- A cool graphite field with a faint engineering grid, hairline rules and
  square edges. No paper texture, no italic serif, no warm cream ground.
- Display sans for headings, monospace for every numeral, identifier and
  kicker. The wordmark is tracked monospace; the two-faced mark is teal.
- Teal is the record, copper for market state, red only for a genuine lag or
  alert. Each card carries one accent and a named `as_of`.
- A hero horizon: beliefs visible on the left, the cut in the middle, open and
  settled probabilities on the right. It states the product's two directions —
  looking back at what was believed, looking forward to what is unresolved — in
  one glance.
- Boxed panels on the grid rather than rule-separated columns, so the page
  reads as a console at a distance and as a table up close.
- A sticky top bar, a five-column KPI strip with a two-pixel rule above it, and
  numbers in tabular monospace; no gradient fills.

## Language and theme

Both are preferences of the reader, not of the data:

- Every chrome string ships both readings as `data-en`/`data-zh`. Choosing 中文
  relabels navigation, filters, buttons, empty states, placeholders, aria text,
  chart axes and date ranges, and persists in `janus.locale`. Status words and
  panel names are localised at render time; tickers, source ids and belief
  statements stay exactly as recorded.
- Dates are formatted deterministically for the chosen language rather than by
  the browser's locale, so the same cut reads the same on two machines.
- Light and dark are the same instrument in two readings. A `theme.js` boot
  script resolves a stored choice or the system preference before the
  stylesheet paints; the masthead toggle persists an explicit choice in
  `janus.theme`. All colours are named tokens, and the strict `style-src
  'self'` policy is preserved.

## Follow-up: from one desk to a console

The first pass proved the desk. It did not yet answer the second question a
researcher asks — *what else do I hold, and what did I believe about it?* A
single scene with one chart per asset class repeats the same shape and leaves
the coverage, the entity record and the belief itself as sidebars. The second
pass therefore adds scenes rather than more cards:

- **Entities** is a coverage table built from `/api/entities`, which unions
  observation-bearing and belief-bearing entities at the same cut. It is the
  answer to "what can I open?", not a second watchlist.
- **Entity** is a record page: a stored price path (never a quote), a timeline
  that merges observations and beliefs with a filter, the forecast book, and
  provenance. Counts say "stored rows visible at this cut".
- **Thesis** is a belief page: the four argument blocks, the probabilities
  attached to it, and older/newer navigation. A belief that is not visible at
  the cut says so instead of borrowing today's row.
- **Search** (`/`, `⌘K`) is the fast path across sections, panels, entities and
  beliefs. It is an index over data already fetched at the cut, so it cannot
  reveal a later record.
- **Hash routes** make every scene linkable (`#/entity/ACME`, `#/thesis/<id>`)
  and carry `?as_of=`. A shared link re-reads the same cut; it does not replay a
  screenshot.

The rule that survives is the one that mattered: one instant, one provenance
line, and a visible empty state. Multi-scene does not mean multi-truth.

## What would change this design

- If users consistently start from a ticker rather than the market, the desk
  should yield to a search-first landing page.
- If the calibration ledger stays empty in real use, the calibration card should
  shrink to a single line and the sector map should take the space.
- If a real-time data path lands, the desk must not quietly become a quote
  screen: the cut stays explicit, and any live value is labelled as such.
- If mobile use dominates, the sector table becomes the primary surface and the
  map moves behind a disclosure.

Written-by: Janus Product
