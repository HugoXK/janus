# Ingestion

The ingestion layer is a set of adapters plus a scheduler, a dead-letter queue,
and post-ingest quality checks. Every observation keeps its source, raw hash, and
publication time.

## Adapters

| Adapter | Input | Notes |
| --- | --- | --- |
| `TiingoSource` | EOD prices | API key, cache, rate limit |
| `YFinanceSource` | Yahoo prices | Unofficial fallback |
| `SECEdgarSource` | Filings and XBRL | Authoritative, as-filed facts |
| `FREDSource` | Macro series | ALFRED vintages |
| `GDELTSource` | Global news articles | Noisy; exact-URL + syndication dedup |
| `GDELTKGSource` | GDELT GKG 2.1 slices | Actors, themes, locations, tone; entity-linked |
| `RSSSource` | RSS 2.0 / Atom | Conditional GET (`ETag` / `If-Modified-Since`), canonical URL dedup |

`RSSSource` revalidates instead of re-downloading. `HttpCache` keeps an
`ETag` / `Last-Modified` beside each body and returns them after the TTL lapses;
the next fetch sends `If-None-Match` / `If-Modified-Since`, and a `304` reuses
the cached bytes while refreshing only the freshness stamp. A fresh TTL hit
makes no request, `200` replaces body and validators, and `404`/`410` drop the
entry so a retracted feed is not served from cache. A `304` with no cached body
is an explicit error, not an empty feed.

A `200` response's `Cache-Control` overrides the global TTL per entry, parsed
case-insensitively and without caring about directive order. `max-age=N` (including
quoted values) is fresh only while its age is strictly less than `N` seconds, so
`max-age=0` revalidates immediately; `no-cache` stores the body and validators but
always revalidates; `no-store` writes nothing and deletes any existing entry.
`no-store` wins over `no-cache`, which wins over `max-age`. Missing, malformed,
negative or non-numeric `max-age` falls back to `HttpCache.ttl_seconds`, and
entries from the older envelope without these fields remain readable. Other
directives are ignored, and a `304` still reuses the cached body while refreshing
the freshness stamp.

RSS/Atom item links use the first Atom `href` with `rel="alternate"` (or no
`rel`), falling back to the first `href` (and to RSS text links). Relative links
resolve against the feed URL; only `http`/`https` links with a host are kept, and
missing, malformed or other-scheme links skip that item without failing the feed.

On `429` and `5xx`, an integer `Retry-After` (delta-seconds) replaces the local
`0.5 * 2**attempt` pause, capped at 60 seconds. Known limits: only the
delta-seconds form is read — an HTTP-date `Retry-After` needs the client clock
to interpret, so it is treated as missing and falls back to the exponential
pause; a value above the cap, a negative number, a non-integer or a non-ASCII
digit is treated the same way, so a hostile header cannot park a CLI for a day;
and the header changes the wait only, never the three-attempt limit. Falling
back over the cap is deliberately *shorter* than the server asked for: honouring
`86400` is the bug, not the fix.

`RSSSource` checks canonical `<scheme>://<host>[:port]/robots.txt` (userinfo stripped,
default ports normalized) once per origin per instance before the first feed network
request, parsing with `urllib.robotparser` for `Janus` (`*` fallback; longest-match
`Allow`/`Disallow`); a fresh `HttpCache` hit makes no request. `200` is evaluated,
`404`/`410`/empty allow; `429`, `5xx`, other statuses and transport errors fail closed
via `DataUnavailable` naming both URLs (feed userinfo stripped). Rules stay in memory only.

`RSSSource.fetch` isolates each feed: a `DataUnavailable` from one feed (HTTP 404/410,
invalid or unsafe XML, exhausted retries, a robots/cache refusal) does not abort the
others. The per-instance `failures` map is reset to `{}` on every `fetch` and records
each failed feed's redacted display URL (all userinfo stripped, then secret query values
masked with `core/janus/logging.py` `redact()`) mapped to its stable reason; healthy feeds'
observations are still returned. When every feed fails, `fetch` raises one
`DataUnavailable` listing the sorted redacted URL/reason pairs. A healthy feed with no
in-window items is not a failure (`fetch` returns `[]` and `failures` stays `{}`).

Adapters return `Observation` objects. They never write to the store directly;
the scheduler owns persistence.

The DOC 2.0 `artlist` surface carries no actor, theme, location or tone
columns, so `GDELTKGSource` reads the surface that does: GKG 2.1 CSV slices,
exactly `https://data.gdeltproject.org/gdeltv2/<YYYYMMDDHHMMSS>.gkg.csv.zip`
(listed by `masterfilelist.txt`). One slice record becomes one `Observation`
with the same id as the DOC adapter would give the same URL
(`gdelt:<entity>:<sha256(url)[:24]>`), and `Observation.value` gains
`actors: [{name, kind, entity_id|null}]`, `themes: [code]`,
`locations: [{name, country_code, lat, lon}]` and
`tone: {raw, scale: "gdelt -100..100"}`; the DOC keys are not removed. Names are
resolved through `EntityGraph`; an unresolved name keeps its raw string and
`entity_id: null`, and only records that mention the entity (by a resolved
person/organization, or by an exact normalized match when no graph is set) are
kept. Missing extraction fields degrade one record at a time: absent
`V2Persons` yields `actors: []`, a truncated `V2Tone` omits `tone` instead of
storing `0.0`, a non-numeric coordinate drops that one location, and a record
with an unusable URL or an undecodable slice payload is skipped and counted in
`skipped_reasons()` rather than aborting the batch.

A published GKG 2.1 slice row has 27 columns and carries a V1 *and* a V2
extraction for each field (`Locations`/`V2Locations`, `Persons`/`V2Persons`,
`Organizations`/`V2Organizations`); on current slices the V1 columns are often
empty. The adapter reads the V2 column when it is populated and falls back to
V1, and pins the coordinate positions by token count because the two location
layouts differ: V1 `type#name#cc#adm1#lat#lon#feature` (7 tokens, lat 4) versus
V2 `type#name#cc#adm1#adm2#lat#lon#feature[#offset]` (8+, lat 5). Themes come
from the V1 `Themes` column, which is the bare code list rather than the
`code,count` V2 form. A published slice that GDELT has not produced yet answers
`404`; that is not an error but it is counted as an `absent slice`, so "nothing
in the window" and "the slice was never published" stay distinguishable. One
verbatim row from the `2026-12-04T12:00Z` slice is pinned as
`tests/fixtures/gdelt_gkg/20261204120000.gkg.sample.tsv`, so the real layout is
tested, not just a synthetic one.

GDELT runs two dedup layers before returning, both in
`core/janus/data/gdelt_enrich.py` and both pure over the article list:

1. **Exact URL** (in the adapter): `sha256(url)[:24]` makes the observation id,
   so the same URL twice in one response is one row.
2. **Syndication**: articles are grouped by `normalize_headline` (casefolded,
   punctuation collapsed). A trailing `- <outlet>` suffix is stripped only when
   the tail names a domain/outlet present in the same batch, so a meaningful
   tail like `... - down 5%` stays in the key; an article with no title is never
   grouped, so missing metadata cannot delete rows. The earliest article in a
   group is the anchor; a later article is folded into
   `anchor.value["syndicated_from"]` when its domain differs from the anchor's
   and it is within 48 hours of the *anchor* (inclusive). The anchor keeps its
   id, url, raw_uri and raw_hash; same-domain repeats and anything past the
   window survive as their own rows with an empty `syndicated_from`.

The same pass sets `value["entity_ids"]` from the `entity_alias` table (word
boundary match on the normalized headline, every matching entity, sorted) and
`value["link_method"]` to `alias_in_title` or `unlinked`, then derives
`confidence`: 0.5 base, −0.1 unlinked, +0.1 when at least two outlets
syndicated the item, clamped to [0, 1] and rounded to two decimals. Pass
`alias_index=` to `GDELTSource` to enable linking; without it every article is
`unlinked`. The stored row therefore never carries the adapter's old constant
0.5 unless that is the calculated value.

The index and the headline go through one function, `normalize_text` (casefold,
every run of non-alphanumerics to one space, trim). `link_entities` normalizes
the mapping it receives, so a hand-written `{alias: entity_id}` dict works as
well as the graph's rows; `EntityGraph.all_aliases()` exposes the stored
`normalized` key, which is the natural index key:

```python
alias_index = {row.normalized: row.entity_id for row in EntityGraph(store).all_aliases()}
source = GDELTSource(alias_index=alias_index)
```

**Rows already stored are not re-derived.** This changes what a *new* `fetch`
returns. Re-fetching a URL replaces that row in place (the id is derived from
the URL), but rows the new pipeline folds away keep their old ids until
retention deletes them; nothing re-dedupes or re-enriches them in place.
`janus retention apply` (see `docs/DATA_MODEL.md`) is the aging path shipped
here — there is no one-shot backfill.

`ingest_window(as_of, lookback_hours=72)` returns `(as_of - lookback, as_of)`
and rejects a naive `as_of`. It is the window helper behind
`janus ingest --as-of ... --lookback-hours ...` and `janus sources poll-run`
below; the scheduler's `run(start, end)` still takes an explicit window.

## Command line

`janus ingest` is the write side. It builds one shipped adapter from its name,
runs it through `IngestionScheduler` (the licence gate, retries, dead letters
and the `ingestion_run` record all still apply), and prints the run summary:

```bash
# Prices: Tiingo needs TIINGO_API_KEY; yfinance needs no key.
janus ingest --source tiingo --entities SPY,QQQ,IWM,XLK,XLF \
  --start 2025-01-01 --end 2026-12-07

# Macro: FRED series ids; --vintage selects an ALFRED vintage.
janus ingest --source fred --entities CPIAUCSL,UNRATE \
  --start 2025-01-01 --end 2026-12-07 --vintage 2026-12-01

# Filings: set SEC_USER_AGENT to a descriptive contact string.
janus ingest --source sec_edgar --entities AAPL,MSFT \
  --start 2025-01-01 --end 2026-12-07

# Feeds: RSS needs at least one --feed (repeatable).
janus ingest --source rss --entities ACME \
  --feed https://example.com/ir/feed.xml \
  --start 2025-01-01 --end 2026-12-07

# China/HK: install akshare/tushare/baostock separately; Tushare also needs TUSHARE_TOKEN.
janus ingest --source akshare --entities 600519.SH,000001.SZ,00700.HK \
  --start 2025-01-01 --end 2026-12-07
janus ingest --source tushare --entities 600519.SH \
  --start 2025-01-01 --end 2026-12-07
```

`--interval` adds intraday yfinance bars:

```bash
janus ingest --source yfinance --entities AAPL \
  --start 2026-02-02 --end 2026-02-02 --interval 5m
```

It accepts `1d` (the default) and `1m/2m/5m/15m/30m/60m/90m/1h`; any other
source rejects a non-daily interval with exit `2` rather than silently ignoring
it. An intraday bar is stamped at its **close** in UTC — 09:30 New York is
14:30 UTC, so a 5-minute bar is `14:35:00Z` — and a vendor index without an
offset is interpreted in `America/New_York` first. A bar whose close is outside
`--start/--end` is dropped, so a vendor's wider response cannot smuggle future
minutes into a point-in-time read. A daily bar is stamped at `23:59:59Z`, so the
same filter drops it when `--end` precedes that instant (`--end
2026-02-02T20:00:00Z` keeps no row for the `2026-02-02` daily bar). An intraday
row cannot feed the daily panel: `janus features materialize --from-store`
refuses a non-daily `interval` with `error [intraday-grain]` and exit `2`
instead of collapsing the day to one bar. The observation id is
`yfinance:price:<entity>:<timestamp>` for intraday and
`yfinance:price:<entity>:<date>` for daily, and `value.interval` names the bar
size. Minute history is short-lived at the vendor and much larger on disk;
retention applies by `observed_at` like every other row. Every value now also
carries `timestamp` and `interval`, daily rows included, so a re-ingest after
this change writes a new `raw_hash` for an unchanged daily bar; the row is
replaced in place by id, which means only a hash-based audit across the upgrade
sees the difference.

Bare `YYYY-MM-DD` window bounds mean the whole UTC day: `--start 2025-01-01`
begins at midnight and `--end 2026-12-07` runs through that day's last instant.
A timestamp that carries a time but no offset is refused. A missing provider key
or an unknown source is exit `2`, a licence refusal is exit `3` and leaves no
observation row, and a per-entity fetch failure is a dead letter with exit `1`
while the rest of the batch is still stored. Add `--json` for the
machine-readable summary.

A rolling window replaces `--start/--end` with one cut and a lookback:

```bash
# Last 72 hours ending at the cut (the default lookback).
janus ingest --source yfinance --entities SPY,QQQ \
  --as-of 2026-12-08T00:00:00Z

# Last 24 hours ending at the cut, machine-readable summary.
janus ingest --source gdelt --entities ACME \
  --as-of 2026-12-08T00:00:00Z --lookback-hours 24 --json
```

`--as-of` is mutually exclusive with `--start/--end`; `--lookback-hours`
(default `72`) requires `--as-of` and must be a positive integer. Mixing them,
passing `--lookback-hours` without `--as-of`, a non-positive or non-integer
lookback, or a naive `--as-of` exits `2` (`typer.BadParameter`). The window is
`ingest_window(T, H) = [T-H, T]`, inclusive at both ends. It uses the same
adapter build, scheduler licence gate, retries, concurrency, dead-letter path
and JSON summary as `--start/--end`; no second write path exists.

### Polling due sources

`janus sources poll-plan --as-of T` is read-only. `janus sources poll-run` is
its execution companion: it reads the same
`IngestionScheduler.poll_plan(as_of=T)` plan, selects only rows with
`due is True` that also match any repeatable `--source NAME` filter, and runs
each one through `IngestionScheduler` over `ingest_window(T, H) = [T-H, T]`
(default `H=72`):

```bash
# Run every due source over the rolling window.
janus sources poll-run --as-of 2026-12-08T00:00:00Z --entities ACME --json

# Run only two due sources with a 24-hour window.
janus sources poll-run --as-of 2026-12-08T00:00:00Z \
  --source yfinance --source gdelt --entities SPY,ACME --lookback-hours 24

# Read-only preview of the due plan.
janus sources poll-run --as-of 2026-12-08T00:00:00Z --dry-run --json
```

A real run requires `--entities` with at least one entity id, because every
shipped adapter fetches per entity; an empty run would record a zero-fetch
`completed` run and advance the source's poll backoff. Omitting `--entities`
(or passing an empty list) without `--dry-run` exits `2` naming `--entities`.
`--dry-run` may omit it.

Each result line (or JSON object) carries the source, window `start`/`end`,
`status`, `run_id`, `fetched`, `stored`, `failed`, `dead_letters`,
`store_failed`, and `refused`; a licence refusal also carries `refusal_code`.
All selected adapters (the due rows matching any `--source` filter) are built
with `build_source()` before the first source runs:
if any selected adapter raises `SourceUnavailable` (unknown source or missing
provider key) or `OSError`, the command exits `2` naming the source, closes any
already-built adapters, and writes no run or observation for any source. A
licence refusal still writes no observation and is reported in the output;
source or store failures exit `1`, and a licence refusal (`3`) takes precedence
when both occur. An all-clear run exits `0`. When nothing is
due (including after filtering), the command exits `0`, prints
`no sources due` or JSON `[]`, and writes no fabricated run record. Unknown
`--source` names exit `2` naming the value before anything runs. One invocation
runs one pass and exits: no daemon, timer or loop; no new tables or migrations;
`poll-plan` output and its exit `3` no-data behavior are unchanged.

`--dry-run` still opens the store and calls the read-only `poll_plan(as_of=T)`
to read the due rows (a new `--db` path gets the schema), then returns before
adapter construction and before the scheduler's run path. It therefore makes no
network or provider-key request and writes no observation,
`ingestion_run`, refusal or dead-letter row. Text lines show `source`, `start`,
`end`, `due=true`, `dry_run=true`; JSON rows carry `source`, `start`, `end`,
`due: true`, and `dry_run: true`. Invalid options and unknown `--source` still
exit `2` under `--dry-run`.

`janus ingest` stores observations; it does not compute dashboards. The second
step materialises the vectors the console reads from *those* rows. For the
default US universe, `janus quickstart --serve --real` runs both steps and
starts the console; the commands below are the explicit form.

```bash
# The market panel: regime, breadth over --universe, volatility, index levels.
janus features materialize --from-store --entity-id panel:market \
  --as-of 2026-12-08T00:00:00+00:00 --benchmark SPY \
  --universe SPY,QQQ,IWM --market XNYS

# The sector rotation map: 11 SPDR ETFs by default, or repeat --sector.
janus features materialize --from-store --entity-id panel:sector \
  --as-of 2026-12-08T00:00:00+00:00 --benchmark SPY \
  --sector XLK=Technology --sector XLF=Financials

# A stock page's price and indicator vector.
janus features materialize --from-store --entity-id ACME \
  --as-of 2026-12-08T00:00:00+00:00 --benchmark SPY
```

`--market` labels the panel's MIC: it defaults to `XNYS` and accepts `XSHG` or
`XHKG` (aliases such as `HKEX` normalize to their MIC), so a panel built from
A-share or HK rows is not rendered as the US market. It is valid only with
`--from-store --entity-id panel:market`; an unknown code exits 2 and names the
known codes and the `as_of` date.

The build only sees rows with `published_at <= --as-of`. Re-running the same
instant over the same rows is idempotent (same `features_hash` and
`source_hash`); a different vector at an already-stored instant is a `conflict`
unless `--allow-revision` says otherwise. The market vector needs 200 visible
closes and the sector vector needs 84 per symbol — a shorter series is a typed
refusal naming the symbol, never a zeroed row. The stored panel echoes its own
`as_of`; the console still applies its own cut on top.

## Blob store

Raw documents are stored by SHA-256 in `core/janus/data/blob.py`. Identical
payloads share one file; `put_json` canonicalizes before hashing. `put()` writes
to a temporary sibling and renames it onto the digest path, so a crash cannot
leave a truncated file at a digest another process may read; a `put()` that
finds an already-corrupt file with the same digest rewrites it. `metrics()`
reports blob count and bytes, `verify()` detects tampering, and `gc(store)`
deletes only blobs that no observation references through `raw_hash` and no
transcript references through `blob_hash`. Deleting one observation therefore
cannot orphan a blob still used by another. The CLI
exposes `janus blob metrics` and `janus blob gc`.

GC has two safety rules:

- **Grace window.** A blob whose mtime is within `BLOB_GC_GRACE` (5 minutes) of
  the scan is `skipped`, not deleted. Ingest writes the blob before the
  observation row that references it, so a GC in that window would otherwise
  delete a file that is about to become referenced. The window is a bound on
  that gap, not a guarantee: **stop ingest before a real `janus blob gc`**.
- **Vanished files.** A path that disappears between the directory scan and its
  `stat`/`unlink` is counted as `vanished` and does not abort the run.

`janus blob gc --dry-run` is distinguishable from a real run in both output
forms: the JSON carries `"dry_run": true`, `deleted`/`bytes_freed` stay zero,
and the candidates appear as `would_delete`/`would_free`; the text line adds
`dry_run=true would_delete=… would_free=…`. Only 64-character lowercase hex
names in a matching two-character parent directory are considered blobs, so a
stray file is neither counted nor deleted.

`LocalBlobStore.delete(digest, store)` refuses with `BlobReferencedError` while
any observation still names the digest; use `janus blob gc` for reference-safe
removal.

### Near-duplicate detection

`LocalBlobStore.near_duplicates(threshold=0.8)` (or pure
`find_near_duplicates(root, threshold=...)`) is an optional, read-only scan for
near-duplicate UTF-8 text blobs; it never writes, merges, or deletes blobs and
leaves `metrics`, `gc`, `delete`, and `EncryptedBlobStore` unchanged. Similarity
is the max of 3-word-shingle Jaccard and smoothed word-edit similarity
`1 - word_edit_distance / (longest_words + 3)` over whitespace-normalized,
case-folded text; raising the threshold only shrinks the reported set. The edit
term covers short texts: from two words up a one-word replacement scores >= 0.8
at the default; one-word blobs only pair when exact and empty/whitespace-only
blobs never group. Sorted digest order makes output independent of
`PYTHONHASHSEED`, insertion and filesystem order; identical bytes share one
digest and never pair. Non-UTF-8 blobs, unreadable files, and full sealed
envelopes (`janus1.<key>.<nonce>.<ct>` / `januswrap1.<nonce>.<ct>`) are skipped;
plaintext with those prefixes is still scanned. Pairwise scoring is O(n^2) time
with no sub-threshold score map; an empty or missing root returns an empty
report. Blobs have no bitemporal column: this snapshots the current directory
with `janus blob metrics` `as_of` semantics (no mtime filtering).

`janus blob near-duplicates [--threshold F] [--json] [--root PATH]` prints
`threshold=… shingle_size=… scanned=… text_blobs=… skipped=… groups=…`, one
`group similarity=<6dp> digests=<d1>,<d2>` line per group, and one
`skipped_digest=<digest>` line per skipped blob; `--json` emits the same fields.
An out-of-range threshold exits 1 with `error [near_duplicates]: …`; an empty store exits 0. No result triggers GC or deletion.

## Scheduler

```python
from janus.data import GDELTSource, IngestionScheduler

result = IngestionScheduler(store, retries=3, max_concurrency=4).run(
    GDELTSource(),
    ["ACME", "BETA"],
    start,
    end,
)
print(
    result.fetched,
    result.stored,
    result.failed,
    result.dead_letters,
    result.store_failed,
)
```

- `max_concurrency` bounds how many `source.fetch` calls run at once and
  defaults to `1`, which keeps the sequential path. Values below 1 are rejected
  by the constructor.
- Only fetching is pooled. Every store write happens on the thread that called
  `run`, after collection, in input entity order, because the SQLite connection
  is single-threaded. Row order and dead-letter order therefore never depend on
  which fetch finishes first; a pooled run holds one run's observations in
  memory until collection ends.
- Persistence writes one entity batch per transaction: `insert_observations`
  commits all of an entity's observations atomically under the connection lock,
  so a failed store write rolls back that entity's batch and leaves no partial
  history for it, while entities already committed are kept. A higher
  concurrency limit therefore shortens wall time only as far as fetching is the
  bottleneck; it is a bound on in-flight provider calls, not a throughput
  promise.
- Retries use exponential backoff unless a response carries an integer
  `Retry-After` (capped at 60s), and an entity's attempts stay sequential
  even when other entities fetch in parallel.
- Exhausted entities go to `ingestion_dead_letter`; `replay` retries them and
  stamps `replayed_at`.
- `ingestion_run` records status and counts for each run. A failing fetch
  increments `failed` and `dead_letters`; a failing store write increments
  `store_failed` only, keeping `dead_letters` source-only, while still writing
  the per-entity dead-letter row for audit. Both counts appear in the
  `ingestion.complete` event. The run ends `failed` when `store_failed` is
  non-zero, `partial` when only source failures occurred, and `completed` when
  every entity was stored.

## Quality checks

```python
from datetime import date

from janus.data.quality import check_observations

report = check_observations(observations, as_of=as_of, max_age_days=7)
if not report.ok:
    raise RuntimeError([issue.code for issue in report.errors])
```

### P0 sources block the brief

`blocking_errors(report, p0_sources=...)` returns only `error` issues whose
`source` is in the caller's P0 set; `assert_brief_allowed(...)` raises
`BriefBlocked` with one stable line per issue naming the source, entity, code,
and message. Warnings and errors from non-P0 sources do not block, and an empty
report passes. The gate is pure: no I/O, no network, no writes. It is owned by
[#74](https://github.com/HugoXK/janus/issues/74); the daily brief's call site is
[#21](https://github.com/HugoXK/janus/issues/21).

Every code and its severity, read off `CHECK_SEVERITIES` in
`core/janus/data/quality.py` (that mapping is the only place a severity is
declared; no caller re-declares it):
| Code | Severity | What it reports |
| --- | --- | --- |
| `duplicate_id` | `error` | the same observation id appears twice |
| `missing_provenance` | `error` | `source` or `raw_hash` is missing |
| `tz_naive_timestamp` | `error` | `published_at` or `observed_at` has no timezone |
| `published_after_ingest` | `warning` | `published_at` is more than `CLOCK_SKEW_TOLERANCE` after `observed_at` |
| `future_timestamp` | `error` | `published_at` is after the as-of time |
| `missing_published_at` | `error` | `published_at` is missing, so order, the as-of boundary and freshness cannot be trusted |
| `missing_price` | `warning` | a price observation has no numeric `close` |
| `non_positive_price` | `error` | `close` is not positive |
| `stale_feed` | `warning` | the entity's latest price is older than `max_age_days` |
| `missing_session` | `error` | the entity has no price observation on an expected session date |

A stale feed and a session gap are both attributable: each issue carries the
`source`, the `entity_id`, and (`stale_feed`) the id of the latest price row it
judged; the message names all three. A skew inside `CLOCK_SKEW_TOLERANCE`, or an
ingest that follows publication, is not reported.

The whole report — every code, not only the clock family — is ordered by
`(source, entity_id, code, observation_id)`, so the same observations in any
input order render identically.

Session gaps need the caller's calendar, because this module does not import
one:

```python
report = check_observations(
    observations,
    as_of=as_of,
    expected_sessions=[date(2026, 1, 2), date(2026, 1, 3)],  # caller's trading calendar
)
```

Coverage is judged per entity, as the card defines it: a `missing_session` needs
the entity to have no price observation at all on that date, whichever source
provided it; dates after `as_of` are not judged, and repeating a date does not
repeat the issue. Non-price observations never satisfy a session.
The session cut is the UTC date of `as_of`; a session date is the UTC date of `published_at`.

`Observation` refuses a naive timestamp at construction (`core/janus/memory/models.py`),
so `tz_naive_timestamp` fires only for a row that reached the check without the
model — a legacy row or one written by hand. It is a guard, not an ingest gate:
new observations cannot be naive.

The freshness map behind `stale_feed` only takes rows with an aware
`published_at`. A naive price row never enters the freshness map, so an entity
with only naive prices never receives stale_feed. That is deliberate: the row is
already an `error`, so a freshness warning would add noise; the consequence is
documented rather than reported separately. A row with no `published_at` at all
stays out of the freshness map for the same reason: it is already a
`missing_published_at` error.

Two price families run over each `(source, entity_id)` series, ordered by
`published_at`:

- **`unadjusted_split`** (`warning`): two adjacent closes move by a factor within
  `SPLIT_RATIO_TOLERANCE` of a common split ratio (1.5, 2, 3, 4, 5, 10, 20, 100,
  or its reciprocal) and neither date carries a `splitFactor`. The message names
  the entity, both dates, and the matched factor. A row with
  `splitFactor != 1` suppresses the warning, so a declared split is not reported.
- **`dividend_as_price`** (`warning`): a price row carries `divCash` (or
  `dividend`) but either no `close` or a `close` equal to the cash amount, while
  the same entity has at least one genuine dividend row (`divCash` with a real
  close). The message names both dates. Tiingo rows carry `divCash` and
  `splitFactor`; no corporate-action table is added.

One outlier family runs over each entity's own trailing window:

- **`outlier_price`** (`warning`): `|close − median| / (1.4826 × MAD) >
  OUTLIER_MAD_THRESHOLD` (3.5) over the previous `OUTLIER_WINDOW` (20) closes.
  The message carries the observed value and the robust bound.
- **`insufficient_sample`** (`warning`): fewer than `OUTLIER_MIN_SAMPLE + 1`
  (11) closes, or a window whose MAD is zero, so no bound can be estimated. An
  entity with a single price row is not warned about: there is nothing to
  evaluate.

The threshold and window are module constants (`OUTLIER_WINDOW`,
`OUTLIER_MIN_SAMPLE`, `OUTLIER_MAD_THRESHOLD`) so a test fails if either changes
silently. The price families feed the same single sort as every other code, so
their rows are byte-stable across input orderings and the report order stays a
function of the row multiset, not of caller order.

The price families are point-in-time checks: they judge a row only when its
`published_at` is aware and at or before `as_of`. A row with a missing or naive
timestamp is already a clock-family error, so it is skipped rather than given a
date nobody can trust — the split and outlier windows never reach forward past
the caller's boundary.

The checks fail closed on provenance and price errors. Feed the report into the
daily brief or the scheduler run report.

## Point-in-time rules

- Store `published_at` (when the world could know) and `observed_at` (when we
  ingested).
- `published_at` is the authoritative clock for `as-of`: `janus_as_of_query`
  defaults to `mode="published"` and keeps rows with `published_at <= as_of`.
  `observed_at` is our own ingest clock; `mode="observed"` filters on it instead.
  The quality check compares the two so a publisher clock that runs ahead of ours
  becomes visible instead of silently widening what an `as-of` query can see.
- Never fill a missing price with a later value.
- For macro, prefer ALFRED vintages.
- For filings, keep as-filed facts and do not overwrite them with restatements.

## Tests

- `tests/test_ingest_cli.py`
- `tests/test_features_from_store.py`
- `tests/test_gdelt.py`
- `tests/test_gdelt_enrich.py`
- `tests/test_rss.py`
- `tests/test_scheduler.py`
- `tests/test_quality.py`
