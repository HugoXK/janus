# MCP surface

Janus exposes its core as an MCP server. The Python service is transport
independent (`core/janus/mcp/service.py`); the FastMCP wrapper is in
`core/janus/mcp/server.py`.

```bash
uv sync --locked --extra dev --extra mcp
uv run python -m janus.mcp.server
```

The `mcp` extra supports MCP 1.x and 2.x. The server uses `FastMCP` on 1.x and
`MCPServer` on 2.x; CI exercises both.

The default store is the configured SQLite database. Tests inject
`JanusStore(":memory:")` through `build_server(store)`.

## Tools

<!-- BEGIN GENERATED: mcp-tools -->
<!-- Generated from core/janus/mcp/tools/ by scripts/gen_mcp_registry.py;
     do not edit this table by hand. Add a tool file, then run --write. -->

| Tool | `as_of` | Purpose |
| --- | --- | --- |
| `janus_as_of_query` | `required` | Read observations published at or before an as-of time |
| `janus_thesis_create` | `required` | Create a thesis with falsifiers |
| `janus_thesis_list` | `optional` | List theses; one bounded page (see *Bounds on tool inputs and outputs*) |
| `janus_thesis_transition` | `required` | Append a cited, reversible lifecycle transition |
| `janus_thesis_status` | `required` | Lifecycle status and history visible at `as_of` |
| `janus_thesis_verify` | `none` | Recompute a lifecycle chain and evidence hashes |
| `janus_forecast_create` | `required` | Record a forecast before the outcome |
| `janus_forecast_list` | `optional` | List forecasts; one bounded page (see *Bounds on tool inputs and outputs*) |
| `janus_forecast_combine` | `required` | Inverse-Brier weighted stack of a thesis's open forecasts |
| `janus_forecast_settle` | `none` | Resolve a P(up) forecast against prices |
| `janus_portfolio_budget` | `required` | Budget Kelly weights against one drawdown budget and return the risk-budget report |
| `janus_review_debrief` | `none` | Attribution, calibration, and lessons |
| `janus_calibrate` | `optional` | Calibration report over settled predictions |
| `janus_entity_resolve` | `none` | Resolve a ticker, CIK, or name alias |
| `janus_entity_show` | `none` | Show an entity with its aliases |
| `janus_entity_list` | `optional` | List entities in the graph; one bounded page (see *Bounds on tool inputs and outputs*) |
| `janus_persona_list` | `none` | List stored personas and weights; one bounded page (see *Bounds on tool inputs and outputs*) |
| `janus_beliefbench_run` | `none` | Run a baseline over a scenario file |
| `janus_counterfactual_replay` | `none` | Replay a prediction with swapped evidence or persona |
| `janus_persona_tournament` | `none` | Compare all personas on one fixed scenario set |
| `janus_provenance_trace` | `none` | Resolve an observation to its citation and raw source |
| `janus_corporate_actions` | `optional` | List corporate actions, bounded by security and as-of |
| `janus_adjust_price` | `required` | Split-adjusted price with an explicit basis |
| `janus_source_spans` | `optional` | Source spans attached to one observation |
| `janus_source_citation` | `optional` | Citation with span, locator, and excerpt |
| `janus_mcp_approval_list` | `optional` | List write approvals, as of a point in time (admin scope) |
| `janus_mcp_approval_decide` | `none` | Approve or deny a pending write (admin scope) |
| `janus_scenario_tree` | `required` | Generate an up/base/down tree with falsifiers |
| `janus_quantile_forecast` | `none` | Empirical 10/50/90 return quantiles |
| `janus_quality` | `required` | Duplicate/provenance/price/staleness checks for one as-of view |
| `janus_conformal` | `required` | Split-conformal direction sets and return intervals from settled forecasts |
| `janus_calibration_drift` | `required` | Recent-vs-baseline calibration drift report with slice alerts and digest |
| `janus_calibration_online` | `required` | Decay-weighted Platt recalibration and a recent-vs-reference drift alarm |
| `janus_bundle_verify` | `none` | Recompute a research bundle's hashes and embedded snapshot |
| `janus_leakage_fuzz` | `required` | Future-row, restatement, duplicate, and shuffle attacks on a temporal guard |
| `janus_liquidity` | `required` | As-of ADV, spread proxies, impact and position capacity |
| `janus_version` | `none` | Return the Janus version |
| `janus_security_resolve` | `required` | Resolve a symbol to its security master row at an as-of time |
| `janus_universe_members` | `required` | Return the point-in-time members of a universe; one bounded page (see *Bounds on tool inputs and outputs*) |
| `janus_feature_catalog` | `required` | Feature catalog (entries, hidden count and catalog_hash) visible at an as-of time |
| `janus_retrieve_search` | `required` | Search the point-in-time retrieval index for citable chunks visible at as_of |
| `janus_retrieve_cite` | `required` | Cite the exact span of one retrieval chunk visible at as_of |
| `janus_consensus_latest` | `required` | Latest consensus points at as_of as a bounded page on the published or observed clock |
| `janus_consensus_revision` | `required` | Direction and size of the latest consensus revision at as_of |
| `janus_consensus_surprise` | `required` | Score an actual result against the latest consensus estimate at as_of |
| `janus_transcript_turns` | `required` | Point-in-time transcript turns at as_of as a bounded page (published/observed clocks, speaker and section filters) |
| `janus_feature_entry` | `required` | One feature catalog entry (description, owner, lineage, freshness SLO and staleness) visible at an as-of time |
| `janus_feature_values` | `required` | Materialized feature vector (features, hashes and as-of) visible at an as-of time, optionally filtered by names |
| `janus_feature_history` | `required` | Materialization history of one feature at an as-of time, newest first, paginated by limit and offset |
<!-- END GENERATED: mcp-tools -->
A tool declared `optional` accepts `as_of` (one ISO-8601 instant with a
timezone) and, when it is omitted, answers as of now. The current instant is
not reproducible, so a caller that needs to replay a decision must pass the cut
it is replaying; `janus_thesis_list` filters the theses visible at that cut
before it pages, and echoes `requested_as_of` when a cut was given.
One rule for all of them: the stamp must carry a timezone. A naive
`2026-06-01` is refused by name (`as_of must be timezone-aware`) instead of
being read as UTC — `janus_calibrate` used to answer at a different instant
than `janus_thesis_list` for the same argument (#538 N1).
`janus_source_spans` refuses the spans of an observation published after
`as_of`, and `janus_source_citation` refuses to quote that evidence at all
(`evidence_published_after_cut`): what the cut could not see is not handed
back, not even as an excerpt.
`janus_retrieve_search` returns one bounded page (`as_of` UTC-normalized,
`hits`, `limit`, `offset`, `returned`, `has_more`) under the same
`available_at <= as_of` rule as `janus retrieve search`; `janus_retrieve_cite`
refuses a chunk from a document not visible at `as_of`
(`retrieval_document_not_visible`) and reports an unknown chunk as
`retrieval_chunk_not_found`. Both read the index whose server-side path is
`JANUS_RETRIEVAL_INDEX`; no tool argument names a path, and an unset or empty
setting returns `retrieval_index_unavailable`. Both payloads go through the
shared `serve` helper in `core/janus/mcp/text.py` (#939): the search page and
citation carry `provenance`, hit `title`/`text` and citation `excerpt` are
scrubbed and capped at `MAX_SERVED_FIELD_CHARS`, and `truncated_fields` names
each cut. A citation keeps its original `start`/`end` offsets; this closes the
retrieval exception #938 left open.
## Resources

| URI | Payload |
| --- | --- |
| `janus://theses` | First page (bounded, `JANUS_MCP_DEFAULT_LIMIT`) |
| `janus://theses{?as_of}` | That first page cut at `as_of`; echoes `requested_as_of` |
| `janus://forecasts` | First page (bounded, `JANUS_MCP_DEFAULT_LIMIT`) |
| `janus://forecasts{?as_of}` | That first page cut at `as_of`; echoes `requested_as_of` |
| `janus://calibration` | Calibration report |
| `janus://calibration{?as_of}` | That report cut at `as_of`; echoes `as_of` and `requested_as_of` |
| `janus://entities` | Entity graph catalog |
| `janus://entities{?as_of}` | Entities with an observation published at or before `as_of`; echoes `requested_as_of` |
| `janus://provenance` | Citation catalog for known observations |
| `janus://market{?as_of}` | Market dashboard at `as_of`, or an explicit `not_materialized` payload |
| `janus://sector{?as_of}` | Sector dashboard with every sector row at `as_of` |
| `janus://sector/{name}{?as_of}` | Sector dashboard with the named sector row at `as_of` |
| `janus://stock` | Says which template answers a stock read |
| `janus://stock/{entity}{?as_of}` | Stock dashboard for one entity at `as_of`; `{entity}` must match `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$` |
| `janus://features` | Feature catalog at the current instant (bare read) |
| `janus://features{?as_of}` | Feature catalog at `as_of`; same payload as `janus_feature_catalog` |

`janus_calibrate` and `janus://calibration` are the MCP half of the cut (#534);
the CLI half — `janus review calibration --as-of` — is #520, and the two cards
can land separately.

On `mcp` 1.x the `{?as_of}` templates do not compile, so the bare URIs stay and
a client that appends `?as_of=` gets an unknown-resource error rather than a
page that silently answers with now.

The three dashboard resources are **reads over materialized features**, not
live computations: the vector is written by
`janus features materialize --from-store --entity-id <id> --as-of <iso8601>`
after the prices are ingested, and the resource validates it against the
dashboard contract in `core/janus/analysis/dashboards.py`.

The two row-list resources are pages, and they say so. A resource URI takes no
arguments, so the body carries the page envelope — `rows`, `limit`, `returned`,
`has_more`, `uri` — and a body that came back full (`has_more: true`) also
carries `truncated: true` and a `hint` naming the tool that continues it
(`janus_thesis_list` / `janus_forecast_list`) with the `offset` to pass. When
`has_more` is false the `truncated` key is **absent**, so test for the key
rather than for a truthiness value. `JANUS_MCP_DEFAULT_LIMIT` moves the bound
(200 rows by default, `JANUS_MCP_MAX_LIMIT` as the ceiling).

| Resource | Materialized entity id | Required features |
| --- | --- | --- |
| `janus://market` | `panel:market` | `regime`, `breadth`, `volatility`, `indices`; optional `market` (stored MIC, defaults to `XNYS`), `regime_probabilities`, `regime_stability`, `regime_model`, `drift` (the drift block names `regime_source` and `regime_version`) |
| `janus://sector`, `janus://sector/{name}` | `panel:sector` | `benchmark`, `sectors` (one object per sector with `sector`, `relative_return_63d`, `rs_ratio`, `rs_momentum`, `quadrant`, `breadth`) |
| `janus://stock/{entity}` | the entity id itself | whatever the stock dashboard carries, e.g. `close` |

A materialized payload echoes the instant its inputs were computed (`as_of` from
the feature vector), so the same read returns the same bytes. A `not_materialized`
payload has no vector to echo and carries the instant of the read instead, so two
reads of a missing vector are not byte-identical and are not meant to be. A
missing vector, an unknown sector and an entity with no materialization answer
`{"status": "not_materialized", "panel": ..., "entity_id": ..., "hint":
"janus features materialize ..."}` — never a blank payload. An entity id outside
the charset below is refused with a `ValueError` whose message carries the
pattern; on the write side the same refusal is the `EntityIdError` subclass. A
bad sector name and a malformed vector (a missing feature, a non-numeric grid
value, a duplicate sector row) raise a named `ValueError` instead of rendering a
zeroed dashboard; the message names the feature, row and field. The bare
`janus://stock` form cannot answer without an entity, so it names the
`janus://stock/{entity}` template rather than inventing a default.

**Choosing the instant.** On `mcp` 2.x the four dashboard templates above take
an optional `?as_of=` query parameter: an ISO 8601 timestamp with a timezone,
e.g. `janus://market?as_of=2026-01-02T00:00:00Z` or
`janus://sector?as_of=2026-01-02T00:00:00Z` (the bare sector read is a panel
read too, so it takes the same instant). Without it the read uses the current
instant exactly as before, so the plain URIs keep working. The parameter is
validated by the strict parser the calibration resources use: a naive timestamp
is refused with `as_of must be timezone-aware`, an unparseable one names `as_of`
and the expected form, and neither returns a traceback. A future instant is not
refused — it reads the latest vector known at or before it, which is what the
tool surface already does. The payload's `as_of` is always the selected vector's
own stamp, so the same URI returns the same bytes; when the requested instant
differs from that stamp the payload also carries `requested_as_of`, so "when I
asked" and "when the inputs were computed" cannot be confused. A
`not_materialized` payload for a named sector carries the vector's stamp in
`as_of` and the request in `requested_as_of`; a missing vector has nothing to
echo, so there `as_of` is the request instant.

**`mcp` 1.x.** The 1.x SDK has no query templates — its template compiler treats
`{?...}` as a malformed named group — so on 1.x the four dashboard resources are
registered without `as_of`. A client that appends `?as_of=` to one of them gets
an unknown-resource error rather than a page that quietly ignores the instant.
The bare `janus://sector` read is where that generation differs in meaning as
well as in syntax: it cannot name an instant, so it answers with the **newest
materialized** sector board instead of the clock, which makes the same URI
reproducible on a store that has not moved. A store whose newest sector vector
is stamped later than the read clock therefore reads differently on 1.x (that
vector) and 2.x (the last vector at or before now). The named templates keep the
read instant on 1.x — there is nothing else for them to use — and the
`requested_as_of` rules described above apply to them as on 2.x. Everything else
in this section is the same on both generations.

**Decision (`#466`): the split is kept, and it is deliberate.** Two directions
were open — make 1.x ignore the clock entirely, or make 2.x default to `newest`
so both generations agree — and both are rejected as scope they do not deserve.
1.x is the compatibility surface: its resources cannot name an instant, its bare
`sector` read is documented above as "newest materialized", and its named reads
fall back to the read instant because there is nothing else for them to use.
2.x is the main surface and its default is the clock, because a dashboard read
that silently ignores "now" is the surprise this section exists to prevent.
Unifying them means changing the default semantics of one generation, which is a
behaviour change of its own (with its own card, tests and review), not a tidy-up
to be done while touching something else. What the split costs is bounded and
named: it is visible only on a store whose newest vector is stamped later than
the read clock (`tests/test_mcp_dashboard_resources.py` pins the 1.x bare read
against a `2100-01-01` vector, and the tests below pin the 1.x named read to the
clock). Anything that changes either side is a decision, not a refactor.

**Panel identity charsets.** An entity id (`janus://stock/{entity}`) and the
entity ids a hint names must match `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$` — a
closed set, because a URI is caller-chosen and the hint is a command line. The
write side checks the same pattern (`EntityIdError`,
`core/janus/memory/entities.py`), so an id that materializes is an id this
resource can read. A sector name (`janus://sector/{name}`) is a label compared
against the rows the vector publishes, so it may also contain space, `&`, `_`,
`.`, `:` and `-`: `[A-Za-z0-9][A-Za-z0-9 ._:&-]{0,63}`, with no leading,
trailing or repeated space. A client that percent-encodes the space
(`janus://sector/Health%20Care`) addresses the same row as the bare name.

A label containing `%` is refused **by name**, not by the charset: it is the URI
escape marker, so `janus://sector/50%25%20Growth` answers that the label is not
addressable by name and points at the whole panel (`janus://sector`). `%` is not
part of the charset. The transport decodes a template parameter once and the
server does not decode again, so `janus://sector/Health%2520Care` arrives as
`Health%20Care` and is refused by name rather than quietly decoded twice. The
rest of the label charset is closed too: a label with `,` `(` `)` `;` or a quote
(`Food, Beverage & Tobacco`, `Financials (ex-REITs)`, `a"b`) is not addressable
by name and can only be read through the whole panel. `&` and a single `_` are
inside the set (`S&P 500` works).

Three consequences of that closed id set:

1. An escape cannot smuggle a character past the charset: `janus://stock/%5EGSPC`
   decodes to `^GSPC` and is then refused by the charset, not read as an index.
2. `/` cannot appear in a path segment, so a share class uses the data-source
   form as the entity id — `BRK-B`, not `BRK/B`. The `symbol` column may keep
   the exchange spelling; the two columns are stored separately.
3. An index is not a stock entity: `^GSPC` is refused and points at the market
   panel's `indices` (`janus://market`), not at `janus://stock/{entity}`.

Rows written before this rule are not migrated: an id outside the pattern that is
already stored still reads through `janus features show --entity-id`, but it
cannot be materialized again and does not resolve at `janus://stock/{entity}`.
Audit such rows with the read-only `janus entity audit-ids [--strict] [--json] [--db PATH]`, which lists each table carrying an `entity_id` column, its nonconforming count and up to five sorted sample values without modifying or migrating any row.

## Scoped auth and write approvals

The MCP server runs with per-caller tokens and scope checks on every tool and
resource. The implementation is `core/janus/mcp/auth.py`; enforcement lives in
`core/janus/mcp/service.py`, so calling the service directly (bypassing the
FastMCP wrapper) is denied exactly the same way.

**Scopes.** `read` covers observation queries, theses/forecasts/personas
listings, calibration, security and universe lookups, and BeliefBench runs.
`write` covers `janus_thesis_create`, `janus_forecast_create`,
`janus_forecast_settle`, and `janus_review_debrief`. `admin` covers listing and
deciding approvals. Scopes do not imply each other: a caller needs `read`
explicitly and `write` explicitly. A tool or resource with no declared scope is
denied (fail closed), and a test enumerates the registrations and fails when a
declaration is missing.

**Configuration (environment).**

| Variable | Meaning |
| --- | --- |
| `JANUS_MCP_TOKENS` | JSON registry: `{"callers": [{"id": "...", "token": "..." , "scopes": ["read"], "expires_at": "..."}]}`. `token_sha256` may replace `token`. |
| `JANUS_MCP_TOKEN` | Raw token the server process presents (one caller per stdio process). |
| `JANUS_MCP_WRITE_APPROVALS` | `1`/`true`/`yes`/`on` enables the approval path. Writes are disabled otherwise. |
| `JANUS_MCP_APPROVAL_TTL_SECONDS` | Approval lifetime; default `900`. |
| `JANUS_MCP_REQUIRE_SEPARATE_APPROVER` | `1`/`true`/`yes`/`on` (default) refuses an approval the requesting caller decided itself; `0`/`false`/`no`/`off` restores the old behaviour and logs the downgrade once at build time. Any other value is a `ValueError` naming the variable. |
| `JANUS_MCP_AUDIT_READS` | `on` (default) records one `mcp_audit` row per **allowed** read; `off` suppresses allowed rows only — a denial is always recorded. |
| `JANUS_MCP_DEFAULT_LIMIT` | Rows a list-shaped tool returns when the caller omits `limit`; default `200`. |
| `JANUS_MCP_MAX_LIMIT` | Largest `limit` a caller may ask for; default `1000`, hard ceiling `10000`. |
| `JANUS_MCP_MAX_TOOL_FILE_BYTES` | Largest file input a file tool will open; default `8388608` (8 MiB), hard ceiling `67108864` (64 MiB). |
| `JANUS_RETRIEVAL_INDEX` | Server-side path of the JSON retrieval index read by `janus_retrieve_search` and `janus_retrieve_cite`; no tool accepts a path. Unset or empty returns `retrieval_index_unavailable`; a missing, corrupt, or oversized index returns `retrieval_index_invalid`. |

Tokens are hashed with SHA-256 on load and never appear in errors, audit rows,
or tool responses. A missing or bad token fails closed with `token_invalid`; an
expired caller token fails with `token_expired`.

**Approval flow.** The first call to a write tool records a pending approval
(caller, tool, canonical argument hash, `created_at`, `expires_at`) and returns
a typed `approval_required` error with the approval id. An `admin` caller
approves it with `janus mcp approve <id>` (or the `janus_mcp_approval_decide`
tool). The identical call then executes exactly once; a replay returns
`approval_consumed`, changed arguments create a new approval, and a denied or
expired approval returns `approval_denied` / `approval_expired`. No write
happens until the approval is granted.

**Separation of duties.** The approving caller must not be the requesting
caller. A caller holding both `write` and `admin` can decide its own approval
(that is a scope fact, not a bug), but the write is then refused with
`self_approval_refused` before the approval is claimed: the row stays
unexecuted, a fresh pending approval is created for a second admin, and the
refusal carries `code`, `approval_id`, `tool` and `caller_id` — never a token or
a token hash. The refusal is audited as a `denied` row with
`code=self_approval_refused`. `JANUS_MCP_REQUIRE_SEPARATE_APPROVER=0` restores
self-approval for an operator running one token, and the process log states the
downgrade at build time; the least-privilege example keeps two tokens. A
self-*denial* is unchanged, and a pending approval is still
`approval_required`.

**Reading approvals at an instant.** `janus_mcp_approval_list` takes an optional
`as_of`. It is a point-in-time view, not a `created_at` filter: a decision is cut
at `decided_at` and an execution at `executed_at`, so a row created before the
instant but approved after it reads `pending` with no `decided_by`/`decided_at`,
and an execution after the instant reads as not executed. Every row carries
`view` (`current` when `as_of` is omitted, `point_in_time` otherwise) and echoes
the `as_of` it was read at, so a caller never has to guess which question was
answered. The argument fails closed: a naive timestamp, an unparseable one, or
one in the future is refused instead of being read as UTC or silently clamped.

**Least-privilege example.** Give the research agent a caller token with
`["read", "write"]` and keep the `admin` token out of that process; approve
writes from a separate shell:

```bash
export JANUS_MCP_TOKENS='{"callers":[
  {"id":"agent","token":"agent-token","scopes":["read","write"]},
  {"id":"operator","token":"operator-token","scopes":["read","admin"]}]}'
export JANUS_MCP_WRITE_APPROVALS=1

# agent process: write attempt -> approval_required (no data written)
JANUS_MCP_TOKEN=agent-token uv run python -m janus.mcp.server

# operator shell:
JANUS_MCP_TOKEN=operator-token uv run janus mcp approve apv-...
JANUS_MCP_TOKEN=operator-token uv run janus mcp audit --as-of 2026-01-02T03:04:05Z
```

**Audit.** Denials, approval decisions, executions, failed executions, and —
since #424 — **allowed reads** append to `mcp_audit` (time, caller, tool,
decision, code, argument hash, approval id; no secrets). A successful read is
one `decision="allowed"` row naming the tool or resource, written through the
same `AuditLedger.append`, so the append-only triggers and the `(recorded_at,
seq)` ordering apply unchanged. `JANUS_MCP_AUDIT_READS=off` suppresses the
allowed rows only: turning off read noise must never turn off the evidence of a
refused call. Read volume is one row per call, so the table is **bounded**:
`JANUS_MCP_AUDIT_MAX_ROWS` (default `50000`, at least 1, at most 1000000) caps
it, and an append that would exceed the cap deletes the oldest `allowed` rows —
oldest first by `(recorded_at, seq)`, in the same transaction as the insert.
Rows whose decision is anything else (a denial, an approval decision, an
execution) are **never pruned**: evidence outlives the cap, so a table full of
denials stays above it and `janus mcp audit stats` says so. `0` and `off` are
refused rather than read as "keep everything"; pruning is destructive by design,
so export before the cap if you need the rows. A prune writes one
`mcp_audit prune: deleted=<n> remaining=<n> max=<n>` line at `INFO` and bumps the
durable `pruned_total` counter in `mcp_audit_meta` (migration 22).

```bash
janus mcp audit --decision allowed --as-of 2026-01-02T03:04:05Z --json
janus mcp audit --decision denied   # refusals, approvals, failed executions
janus mcp audit stats --json        # rows, allowed, other, max_rows, pruned_total
```

`--decision` takes `allowed`, `denied`, or `all` (the default). `denied` is the
complement of the two success shapes — every row that is not an allowed read, a
successful execution, or an approval — so a refusal cannot be filtered out by
accident. Ordering stays `(recorded_at, seq)` and the JSON output is stable
across runs.

SQLite triggers reject `UPDATE` and every `DELETE` the prune did not issue
(the prune sets a guard row for its own transaction only), so no other code path
can remove an audit row. `janus mcp audit` and `janus mcp approvals` accept
`--as-of` for point-in-time queries and return rows in `(recorded_at, seq)`
order. `janus mcp audit stats` reports `rows`, `allowed`, `other`, `max_rows`
and the durable `pruned_total`, and prints `above max: remaining=<n> > max=<n>`
when non-allowed rows hold the table over the cap.

## Per-caller store isolation

**Status: implemented (#574, #575, #421).** The path rule lives in
`core/janus/mcp/tenancy.py`, and `build_server` resolves the configured token
once, at construction — a per-request decision would let one server write two
stores. Per-caller stores are the **default**: an unset `JANUS_MCP_ISOLATION`
opens `callers/<id>/janus.db`, and `shared` is the explicit escape hatch. One
`server.start` audit row (`decision = store_opened`) is appended to the store
that was opened, carrying the caller id and `sha256(absolute store path)[:12]`:
an operator can match a session to a store without the absolute path, or the
token, entering the ledger. A missing, unknown or expired token fails closed
with `token_invalid` — there is no anonymous fallback and therefore no fallback
to the shared store. The layout below is what the two slices implement
(ADR [decision 7](adr/0005-mcp-scoped-auth.md)).

**Upgrade path first.** An existing install has one `JANUS_HOME/janus.db` with
years of theses, forecasts and an audit chain. Before the default changes under
it, adopt that store into the caller namespace that should own it:

```
janus mcp tenant adopt --caller alice --dry-run   # report the plan; write nothing
janus mcp tenant adopt --caller alice             # copy and prove, then append one audit row
janus mcp tenant status --caller alice            # schema, digest, audit head, active
janus mcp tenant list                             # every namespace and which is active
```

Adoption **copies** (never moves) `settings.database` — or the `--from` path —
into `callers/<id>/janus.db`. It refuses a target that already carries a store
(`tenant_target_exists`), a missing source (`tenant_source_missing`), and a copy
whose schema version, per-table row counts or audit-chain head differ
(`tenant_copy_mismatch`, naming the first table). The copy is staged under a
temporary name and moved into place only after the proof, so a failed proof
leaves no caller store behind. After adoption the legacy file still exists; the
operator deletes it once `tenant status` shows the new namespace is the one the
process opens.

The admin commands read **one** store, chosen by `--db`. With per-caller stores
that is `--db $JANUS_HOME/callers/<id>/janus.db` for a caller's approval queue
or audit trail, or `--db $JANUS_HOME/janus.db` under `shared`; omitting `--db`
still means `settings.database`, which is the shared file and may be empty after
the default flips.

**Configuration.**

| Variable | Meaning |
| --- | --- |
| `JANUS_MCP_ISOLATION` | Unset (or `per-caller`, `1`/`true`/`yes`/`on`, case-insensitive) opens a per-caller database — the default. `shared` (or `0`/`false`/`no`/`off`) keeps the single shared store. Any other value is refused. |

**Layout.** Each caller gets one directory under `$JANUS_HOME` (default
`~/.janus`):

```
$JANUS_HOME/
  callers/
    <caller-id>/
      janus.db
      caller.json
```

`caller.json` carries `{"caller_id": "<raw id>"}` — the id exactly as configured,
not a slug — so a database copied or found on disk can be attributed without
consulting the token registry. The id itself must match
`^[a-z0-9][a-z0-9-]{0,63}$`; a missing, escaping or over-long id is refused by
name, and two ids that collide after slugging are refused as a collision. No
directory is created for a refused id.

**What changes, and what does not.** The switch changes *which file* a tool
call opens, so beliefs, outcomes and calibration are per caller identity: a
caller's calibration score is computed from its own store, never averaged with
another caller's. It does not change `as_of` semantics — a per-store read keeps
the same rule as the shared store, and a payload still states the `as_of` of any
number it prints. No query joins two callers' stores.

**Cutover.** Turning isolation on does not move or re-point the rows already in
`settings.database`: the first isolated start opens a fresh
`callers/<id>/janus.db` per caller, and yesterday's shared store stays where it
is, unread. `janus mcp tenant adopt` is the explicit adoption step; nothing
migrates in the background on first start, and nothing merges two stores. A
caller that was never adopted keeps working with an empty store — a documented
first-run state, not an error.

**Same-OS-user boundary.** Isolation is a tool-boundary control, not OS or
multi-tenant isolation. A process running as the same OS user can open
`callers/<id>/janus.db` directly, and nothing here encrypts the file. The
control stops one MCP caller from reading another caller's store through the
tools; it does not stop the operator's own account. The threat model keeps that
limit explicit (`docs/SECURITY-THREAT-MODEL.md`, "no multi-tenant isolation").

## Bounds on tool inputs and outputs

A token holder is not the only thing a malformed call can affect: the process
that serves the tool is the process that holds the research record, so every
unbounded input is a way to exhaust it. Bounds live in
`core/janus/mcp/limits.py` and are enforced in `core/janus/mcp/service.py`, so
calling `JanusService` directly hits the same gate as the FastMCP wrapper.

| Bound | Default | Override | Refusal |
| --- | --- | --- | --- |
| Rows per call, omitted `limit` | `200` | `JANUS_MCP_DEFAULT_LIMIT` | — |
| Largest `limit` | `1000` | `JANUS_MCP_MAX_LIMIT` | `limit_out_of_range` |
| Largest file input | `8388608` bytes | `JANUS_MCP_MAX_TOOL_FILE_BYTES` | `payload_too_large` |

An out-of-range value is **refused, never clamped**: a caller that asked for
10,000 rows gets `{"error": {"code": "limit_out_of_range", "limit": 10000,
"max": 1000, "message": "…"}}` and can retry with a valid page. A negative
`offset` is `offset_out_of_range`. File tools (`janus_bundle_verify` and both
scenario loaders) follow one contract in one order: **normalise lexically**, then
refuse a path outside the root that capability was configured with before any
`stat` (`path_outside_root`, so the tool is not a host filesystem oracle), then
**resolve** and check the resolved path again (a symlink below the root cannot
escape), then `stat`, then open. `janus_bundle_verify` requires a **strict
descendant**; the two scenario loaders accept the root itself as well as a path
below it. Bundles are confined to
`JANUS_MCP_BUNDLE_ROOT`, or to the store directory when it is unset; scenarios
to `scenarios_root`, which the server sets to the process cwd unless it is built
with another root. A scenario loader with no root at all refuses rather than
reading the host. An
oversized file inside the root costs one syscall and never reaches the parser;
`payload_too_large` names the purpose and the byte ceiling, and is only ever
reported for a path that already passed the root check. Every override is validated at load: a non-integer, a value
below 1, or one above the hard ceiling raises `LimitsConfigError` **naming the
variable**, so a typo in the environment is a startup failure, not a silent
default.

The five row-list tools — `janus_thesis_list`, `janus_forecast_list`,
`janus_persona_list`, `janus_entity_list` and `janus_universe_members` — take
`limit`/`offset` and return the same envelope (`rows`, `limit`, `offset`,
`returned`, `has_more`); `janus_entity_list` now returns the same envelope
instead of a bare list. `has_more` is `true` exactly when the page came back
full, so a full last page says `true` and the next call returns an empty page.
There is no `total` field: counting rows is a second query per page, so page
until `has_more` is false. The `janus://theses` and `janus://forecasts`
resources are unchanged by this: they are already bounded first pages (#493).

`janus_as_of_query` reports the page it applied:

```json
{"rows": [], "limit": 200, "offset": 0, "returned": 0, "has_more": false}
```

so a caller can tell "200 of 5,000" (`has_more: true`) from "all 200". The
default bound is a page, not a loss: pass `offset=DEFAULT_LIMIT` for the next
one.

## Rate limit

A bound on one call is not a bound on how many calls arrive, so the authorizer
keeps one token bucket per **caller id** (`core/janus/mcp/ratelimit.py`). It is
consulted in `require_read`, `require_resource` and `authorize_write`
immediately after authentication and **before** the scope check, so a throttled
caller is told the real reason.

| Variable | Default | Notes |
| --- | --- | --- |
| `JANUS_MCP_RATE_LIMIT_CALLS` | `120` | calls per window, at least 1, at most 100000 |
| `JANUS_MCP_RATE_LIMIT_WINDOW_SECONDS` | `60` | seconds in the window, same bounds |

The bucket starts **full**, so a cold caller may issue `calls` requests back to
back and is limited after that; there is no separate burst parameter. Refill is
`calls / window` tokens per **whole** second of the injected clock with the
remainder carried, so a caller polling faster than the refill interval still
earns tokens and a test can advance a fake clock instead of sleeping.

A refusal is `{"error": {"code": "rate_limited", "retry_after_seconds": 20,
"message": "caller reader is limited to 3 calls per 60s; retry in 20s"}}`:
`retry_after_seconds` is an integer ceiling (`ceil(window / calls)`, at least 1),
never a float and never a timestamp. The throttled call still appends its
`mcp_audit` row with `decision = "denied"` and `code = "rate_limited"` — a
refusal is evidence. Setting a value of `0` is refused at startup rather than
read as "unlimited"; there is no off switch, only a number the operator can
defend.

The budget is **per caller and per process**: two callers with different tokens
are isolated, a restart refills every bucket, and a second process sharing the
token has its own buckets. The pre-auth local path (`JanusService` without an
authorizer, which is what `janus demo` and direct Python use take) is not
limited at all: an unauthenticated local process is outside the token model,
and giving it a fake budget would change existing behaviour without protecting
anything.

**Not included.** No global limiter, no concurrency semaphore, no queue and no
persisted bucket state; `docs/SECURITY-THREAT-MODEL.md` keeps the concurrency
quota as residual risk.

## How served text is shaped

Every tool and resource serves text the caller did not write. `core/janus/mcp/text.py`
does two mechanical things on the way out, and one marker, so a reader can see
what happened:

The consensus tools (`janus_consensus_latest`, `janus_consensus_revision`,
`janus_consensus_surprise`) and `janus_transcript_turns` are on this boundary
since #958: their rows are scrubbed and capped, and the page or response carries
`provenance` (`stored` for latest/revision/turns, `computed` for surprise).

The feature read surface (`janus_feature_catalog`, `janus://features`,
`janus_feature_entry`, `janus_feature_values`, `janus_feature_history`) is on
this boundary since #973: catalog entries, values snapshots and history rows are
scrubbed and capped, and each response or page carries `provenance: stored`.

**Removed format controls.** Each removed code point becomes `U+FFFD`, never
disappears, so the loss is visible and offsets stay stable. Removed: C0 controls
except `\n` and `\t`, `DEL` (`U+007F`), C1 controls (`U+0080`–`U+009F`),
`U+2028`/`U+2029`, the bidi controls `U+200E`/`U+200F`/`U+202A`–`U+202E`/
`U+2066`–`U+2069`, the zero-width set `U+200B`–`U+200D`, and `U+FEFF`. Kept:
every printable character, emoji, combining mark, CJK character and Arabic or
Hebrew *letter*, plus newline and tab. One code point at a time — no regular
expression — so a substring such as `system:` in an observation is data and
survives.

**A capped field.** A single string field keeps at most
`MAX_SERVED_FIELD_CHARS` (`8192`) code points, measured after scrubbing. A
longer value becomes its first 8192 code points plus the literal suffix
`… [truncated <n> chars]`, and the record names the field in
`truncated_fields`. A field at the cap exactly is not truncated; a nested field
is named by its dotted path (`items.0.lesson`).

**A provenance word.** Each served record gains `"provenance"`: `"stored"` for
a record read back as saved (theses, predictions, personas, entities,
observations), `"computed"` for a document this process calculated
(calibration, drift, risk budget, panel documents), `"mixed"` when both
contribute (a debrief's stored lessons plus computed attribution). The marker is
set by the serving method, never stored inside a field, and `provenance_trace`
keeps its lineage document unchanged: "where did this observation come from" is
a different question from "is this record stored or computed".

A document that already owns a `provenance` of its own is not overwritten: the
online calibration report keeps `provenance.prediction_ids`, and the word goes
to `provenance_kind` instead, so a caller can read both. A record already
serving one of the three words is not re-marked.

```json
{"id": "th-1", "statement": "AAPL…won", "horizon": "1M",
 "provenance": "stored"}
```

**What this cannot do.** It is not prompt-injection detection. Ordinary prose
that argues for a wrong conclusion survives intact, because the control is
mechanical; the rule that keeps the model honest is that indicators, features,
calibration and settlement are computed by deterministic software and the model
only reasons over returned data (`CONTRIBUTING.md`, "Principles"). Read the
marker as "where this text came from", not as "this text is safe to obey".
Stored bytes are untouched: a thesis saved with a bidi override keeps that byte
in SQLite, and the audit chain still verifies over the stored payload. This is
the MCP surface only: the CLI `--json` lists read the store directly and keep
their shape (their golden key sets are unchanged).

## Error payloads

Every failure that reaches a caller is reshaped by `core/janus/mcp/errors.py`
into `{"error": {"code": …, "message": …, "correlation_id": …}}`. The message
carries **no absolute path**: the configured roots (home, store directory,
scenarios root) and any remaining absolute token — Unix or Windows — are
replaced with `<path>`. The full text, with the real path, is logged at `DEBUG`
on the `janus.mcp.errors` logger under the same `correlation_id`, so the
operator keeps the diagnostic and the caller does not learn the machine's
layout. `AuthorizationError.to_dict()` is returned verbatim (it already carries
no path), and success payloads never pass through the sanitizer.

| Exception | `code` |
| --- | --- |
| `InvalidBundleInput` | `bundle_input_invalid` |
| `FileNotFoundError` | `path_missing` |
| `IsADirectoryError` | `path_invalid` |
| `PermissionError` | `path_denied` |
| `KeyError` | `key_missing` |
| `InputBoundsError` | its own code (`limit_out_of_range`, `payload_too_large`, …) |
| anything else | `internal_error` |

A caller branches on `code`; the message is for a human reading chat, and the
`correlation_id` is what an operator greps the server log for. A verifier's
"this bundle is not intact" stays a **verdict** (`{"ok": false, "errors": […]}`,
relative names only) rather than becoming an error: "there is nothing here" is
a valid answer to "is this intact?".

**Not included.** OAuth/OIDC, multi-tenant identity, transport encryption,
remote listeners, an approval notification UI, and a general policy engine. The
transport remains local stdio/trusted, so a process that can set the server's
environment can choose its own token; this is documented as residual risk in
`docs/SECURITY-THREAT-MODEL.md`.

## HTTP panel API

`janus serve` exposes the same service over a local JSON API used by the DSH
plugin. It is read-only:

| Route | Payload |
| --- | --- |
| `GET /health` | Version and schema version |
| `GET /openapi.json` | OpenAPI 3.1 contract for the local API |
| `GET /metrics` | Request counters, error count, per-path counts, uptime, latency; optional `?percentile=` (finite 0<q<1) and `?slo_target=` (finite 0<t<=1) append fields, invalid/empty/out-of-range returns 400 `invalid_query` |
| `GET /api/diagnosis` | Row counts visible at `?as_of=`, latest visible row and panel provenance |
| `GET /api/entities` | Entity coverage index: union of entities with observations and entities with visible theses, cut at `?as_of=` |
| `GET /api/as_of` | Observations published at or before `as_of` |
| `GET /api/theses` | Theses and falsifiers, cut at `?as_of=` |
| `GET /api/thesis-status` | One belief's lifecycle status, `since`, cited transitions and chain digest, cut at `?as_of=` |
| `GET /api/forecasts` | Forecast ledger, cut at `?as_of=` |
| `GET /api/calibrate` | Calibration report, cut at `?as_of=` |
| `GET /api/brief` | Brief for one entity |
| `GET /api/narrate` | Offline template narration of a cited entity brief |
| `GET /api/snapshot` | Hash-addressed as-of observation snapshot |
| `GET /api/panels` | Available panels |
| `GET /api/panels/market` | MarketDashboard or `not_materialized` |
| `GET /api/panels/sector` | SectorDashboard or `not_materialized` |
| `GET /api/panels/stock` | StockDashboard or `not_materialized` |

`GET /api/thesis-status` reads the append-only transition log under
`$JANUS_HOME/lifecycle`, not only the thesis row's `status` cache: each entry
carries `from_status`, `status`, `reason`, the cited observation ids and the
digest that binds it to the previous entry. A transition with an `as_of` after
the request's cut is hidden, and a belief with no log reports the row's status
with an empty `history` rather than inventing one.

When `JANUS_API_TOKEN` is set for `janus serve`, every `/api/*` route requires
`Authorization: Bearer <token>`; `/health` remains open for readiness checks.

`--team-tokens FILE` replaces that one shared secret with a scoped table
(`core/janus/mcp/team_auth.py`):

```json
{
  "tokens": {
    "dash":  {"token": "…", "scopes": ["read"], "rate_limit_per_min": 120},
    "agent": {"token": "…", "scopes": ["read", "write"], "rate_limit_per_min": 30},
    "ops":   {"token": "…", "scopes": ["admin"], "rate_limit_per_min": 10}
  }
}
```

Each configured secret must be at least 32 characters long; a shorter one is a
named startup error (`token 'dash' must be at least 32 characters (got 12)`),
never a warning. Each caller gets its own sliding-window counter, so one client
cannot spend another's budget; `admin` implies `read` and `write`. Only the
sha256 of a token is kept after startup, and refusals answer `401` (missing,
malformed or unknown token — one status, so a caller cannot enumerate valid
tokens), `403` with the required scope in `WWW-Authenticate`, or `429` with a
positive `Retry-After`.

Tokens that never resolve share one process-wide bucket instead of a per-token
counter: 100 refusals may burst, then 10 per second refill. Once it is empty,
even a missing or unknown token answers `429` with `Retry-After`, so guessing
costs wall-clock time without ever confirming whether a guess was right. A
valid token keeps its own budget and is unaffected by that bucket.

`--audit-log FILE` appends one JSON line per refusal with `token_id`, the route,
the reason and the status — never the token. A caller whose token matched is
named by its `token_id`; an unknown token has no id, so `token_hash_prefix`
carries the first eight hex characters of an HMAC keyed by a per-process random
salt, which cannot be recomputed from the secret alone. The in-memory ring keeps
the newest 1000 lines, the file rotates to `<name>.1` once appending would pass
1 MiB, and the file is owner-only (`0600`). An empty or malformed token table
refuses to start instead of falling back to open access, and two token ids may
not share one secret.

### OIDC/SSO

An organisation that already runs an identity provider can add an `oidc` block
to the same `--team-tokens` file. The server then accepts an RS256 JWT as a
bearer token beside the static table (or with no static table at all):

```json
{
  "oidc": {
    "issuer": "https://idp.example",
    "audience": "janus",
    "jwks_file": "/etc/janus/idp-jwks.json",
    "role_claim": "roles",
    "clock_skew_seconds": 60,
    "role_map": {
      "janus-viewer":     ["read"],
      "janus-researcher": ["read", "write"],
      "janus-admin":      ["admin"]
    }
  }
}
```

The verifier checks `alg == RS256`, the JWKS `kid`, the signature, `iss`,
`aud`, `exp`, `nbf` and `iat`. `alg: none` and every HMAC-family algorithm are
refused by name: the caller never chooses the verification key. The role claim
may be a string or a list; the union of the mapped scopes is the caller's
scope. A token whose roles map to no scope is a `403 insufficient_role`, not an
empty principal.

Only public key material is read. `jwks` may be an inline object instead of
`jwks_file`; a test or an air-gapped install therefore never reaches the
network. The verifier does not fetch discovery documents and is not an
authorisation server. Each OIDC subject gets its own sliding window at the
default rate limit, keyed by `sub` rather than the token, so a reissued JWT
shares the caller's budget.

Every refused JWT is audited with a specific reason (`jwt_expired`,
`jwt_signature_invalid`, `jwt_audience_mismatch`, `insufficient_role`, …), while
the HTTP reply stays the same `401` body as an unknown static token. A missing
or malformed OIDC block refuses to start.

On a team-mode authorization the response carries `X-Janus-Principal: <token_id>`
next to `X-Request-ID`, so a caller can see which principal answered. CORS is
narrowed to loopback origins: only an `Origin` whose host is `127.0.0.1`,
`localhost` or `::1` is echoed back in `Access-Control-Allow-Origin` (with
`Vary: Origin`), any other origin gets no CORS headers at all, and the wildcard
`*` is never sent. `Access-Control-Allow-Headers` therefore only advertises
`Authorization` to a loopback origin.

The panel exposes only `GET` routes today, so `read` is the only scope any route
demands: a `write` or `admin` token can read, and `write` alone is refused
everywhere until a writing route exists. `--audit-log` requires `--team-tokens`,
because the legacy shared token is not audited.

Panel routes accept `as_of` (a naive instant is refused) and `fixture=1` for
contract-shaped sample data. A fixture answers at the requested instant. The
stock route requires `entity_id`; stock, market and sector each read the latest
feature materialization at or before `as_of`, and an absent vector is an
explicit `not_materialized` payload with the command that would create it.

## Console charts

The no-build console (`core/janus/web/`) uses the same routes. `chart.js` holds
the panel and evidence renderers; `chart-reliability.js` holds the calibration
diagram. `panelChart(panel, payload, asOf)` gates a payload on the selected
instant, drops rows dated after it, and returns one of `ok`,
`not_materialized`, `stale`, `error`; a payload dated before the selector is
drawn with its own `as_of` in the caption. `pointEvidence(payload, key)` lists
the sources attached to a point, or says explicitly that none are attached.
`reliabilityChart(asOf, buckets, labels)` draws stated probability against
observed frequency for settled forecasts; `labels` lets the console pass the
page's own wording while the module fills in the instant and values. None of
them reads a clock, invents an id, or inserts unescaped payload text.

## Panel renderers

`dsh-plugin/src/panel-render.ts` turns a panel descriptor plus whatever the
resource returned into a `PanelView` with one explicit state per row:

| State | When | What the panel shows |
| --- | --- | --- |
| `loading` | before the read resolves | `Loading janus://<panel>` |
| `ok` | a dashboard payload | sections with values, `as_of`/`features_hash` footer |
| `ok` + `empty` | a valid payload with nothing in it | `No data for janus://<panel>` |
| `not_materialized` | `payload.status == "not_materialized"` | `Not materialized: janus://<panel>` plus the payload's hint |
| `error` | a rejected read, invalid JSON, or a malformed payload | `Failed to read janus://<panel>: <reason>` |

`renderPanel(descriptor, payload)` is pure: same descriptor and payload produce
the same bytes, and it never reads a clock. `renderFrom(descriptor, read)`
performs exactly one read and converts a rejection into `error`, so no branch
leaves the panel blank. Three components consume the view — `market`, `sector`
and `stock` from `panelComponents` — and each renders to plain lines, which is
what the headless tests assert.

### Fixture demo (no network, no store)

```bash
cd dsh-plugin
npm run render:fixtures              # ok panels from fixtures/panels.json
npm run render:fixtures -- --not-materialized
node dist/demo.js --file fixtures/panels.json   # same, explicit path
```

The fixture reader is a map lookup over `dsh-plugin/fixtures/panels.json`; an
unknown `janus://` URI throws instead of falling back to a request, and the test
stubs `fetch` to fail if anything tried to use it. `npm test` renders all three
panels from that file and asserts zero network calls.

## Charts and drill-down

`dsh-plugin/src/charts.ts` is the layer above the panel renderer: it draws a
panel payload for exactly one `as_of` and makes every plotted value traceable.
It is pure TypeScript (`tsc` only, no chart library) and produces an inline
`<svg>` string; the same descriptor, payload and options always produce the
same bytes.

Chart lines, one per panel descriptor:

| Descriptor | Charted series | Point key |
| --- | --- | --- |
| `market` (`janus://market`) | `indices` | `indices.<index>` |
| `sector` (`janus://sector`) | `relative_return_63d` per sector | `sectors.<sector>.relative_return_63d` |
| `stock` (`janus://stock`) | every finite entry of `features`, plus `close` | `features.<name>`, `close` |

The sector chart plots the primary series; the other row fields stay in the
panel table. Rows carrying their own `as_of` that is later than the selector
are never drawn and are counted in `dropped`.

### The `as-of` gate

`renderChart(descriptor, payload, {asOf})` returns exactly one of four states:

| State | When | Result |
| --- | --- | --- |
| `ok` | `asOf` and `payload.as_of` are the same instant (parsed, not prefix-compared) | `{svg, series, dropped, provenance}` |
| `stale` | the two instants differ | `{selector, payloadAsOf, message}` |
| `not_materialized` | `payload.status == "not_materialized"` | `{resource, message}` — the same semantics as the panel state |
| `error` | `asOf` missing, `payload.as_of` missing or malformed, or no chartable values | `{message}` naming the reason (`as-of` for a missing selector) |

A chart without a selector is an error, never a chart of "now": the renderer
reads no clock. `svg` carries `as-of=` and the first 12 characters of
`features_hash` in a `<text>` label, and never contains scripts, event
handlers or remote references.

### Drill-down and provenance

`drillDown(payload, pointKey)` returns `{state: "ok", evidence: [...]}` with
each item shaped `{source_id, published_at, as_of, kind}`, sorted by
`published_at` and filtered to `published_at <= payload.as_of` — evidence is
not allowed to come from the future either. Evidence refs come from the
payload's `sources[]` entries whose `points` list contains the key. When there
is nothing to cite the answer is explicit and never an empty success:

```json
{"state": "no_evidence", "pointKey": "indices.NDX", "message": "no evidence for indices.NDX on janus://market"}
```

Panels whose payload has no source references answer `no_evidence` for every
point; that is the honest state, and the point is still visible in the chart.
`renderProvenance(payload)` returns lines beginning `as_of=` and
`features_hash=`, followed by sources sorted by `source_id`; a payload without
`as_of` returns `{state: "error", message: "as-of missing"}` instead of an
empty panel.

### Fixture demo

```bash
cd dsh-plugin
npm run build
npm test        # cron, panel and chart tests, including the negative paths
```

The chart tests build their payloads from `fixtures/panels.json` and add the
`sources[]` evidence refs the fixtures need, so the demo still runs with no
network and no store. The MCP resources keep returning the same
`not_materialized` payloads they returned before: this layer renders, it does
not invent data.

## Notes

- The server is read/write only through explicit tools; resources are read-only.
- `janus_forecast_settle` expects target `direction` or `up`; the probability is
  P(up).
- The MCP dependency is optional; the core library and CLI do not need it.
- `janus_beliefbench_run` is restricted to the server's `scenarios_root`
  (default: the working directory).
- The DSH plugin is a thin shell over this surface; it does not reimplement
  memory or calibration.
- The feature catalog (`feature_catalog`, migration 20) is exposed as the
  `janus_feature_catalog` tool (`as_of` required) and the `janus://features`
  resource; both return the same payload as `janus features catalog --as-of
  <T> --json` (entries, `hidden`, `catalog_hash`). `janus features entry` is
  exposed as `janus_feature_entry` (required `as_of`) with the same payload.
  `janus features show` is exposed as `janus_feature_values` (required `as_of`,
  optional `names`) with the same payload; a cut with no materialized vector or
  a requested name absent from the vector is refused as
  `feature_not_materialized`. `janus features history` is exposed as
  `janus_feature_history` (required `as_of`, optional `limit`/`offset`): the
  same newest-first row objects in a paginated envelope with exact `has_more`,
  an offset past the tail is a legal empty page, and an empty cut is refused as
  `feature_history_not_found`. All four tools and the resource are shaped
  through the served-text boundary above (`provenance: stored`, format controls
  visible as `U+FFFD`, long fields capped and named in `truncated_fields`).
