# Data sources and terms

Janus is local-first and does not redistribute market data. Every adapter is a
client; the user is responsible for the terms of the source they configure.

## Default free stack

| Source | Data | Access | Terms / notes |
| --- | --- | --- | --- |
| Tiingo | EOD prices, news | API key | Free tier is rate-limited; do not redistribute |
| yfinance | Yahoo Finance prices | Unofficial, no key | Delayed/unofficial; fallback only; respect Yahoo's terms. `--interval` adds minute bars, stamped at the bar close in UTC |
| SEC EDGAR | Filings, XBRL facts | Public, no key | Set a descriptive `User-Agent`; 10 req/s; public domain |
| FRED / ALFRED | Macro series, vintages | API key | Attribution: Federal Reserve Bank of St. Louis |
| GDELT | Global news events | Public, no key | Noisy; syndication folded, not counted twice; attribution to the GDELT Project |
| RSS / IR | Company and publisher feeds | Public | Respect robots.txt and publisher terms |

### China and Hong Kong

The three vendors are optional and are not a declared extra, so installing the
project never pulls them in: install the one you use (`uv pip install akshare`,
`tushare` or `baostock`). Each adapter imports its package lazily, so the rest
of the tree works without them.

| Source | Data | Access | Terms / notes |
| --- | --- | --- | --- |
| AkShare | A-share and HK daily bars | Optional `akshare`, no key | Aggregated exchange data; keep locally, do not redistribute |
| Tushare Pro | A-share and HK daily bars | Optional `tushare` + `TUSHARE_TOKEN` | Per-account licence; HK series needs the account's HK permission; keep locally, do not redistribute |
| BaoStock | A-share daily bars | Optional `baostock`, no key | No-token fallback; keep locally, do not redistribute |

Use a `.SH`, `.SZ` or `.HK` suffix (`600519.SH`, `000001.SZ`, `00700.HK`); a
bare six-digit code resolves by the exchange convention, but a bare ticker with
no suffix is refused rather than guessed. The daily bar is stamped at the
exchange close in the exchange zone and converted to UTC, and a vendor row
outside the requested window is dropped.

Each adapter calls the endpoint for its market: AkShare `stock_zh_a_hist` for
A-shares and `stock_hk_hist` for `.HK`, Tushare `pro.daily` and `hk_daily`, and
BaoStock `query_history_k_data_plus` with BaoStock's own exchange-prefixed code
(`sh.600519`, `sz.000001`). BaoStock has no Hong Kong series, so an `.HK` id is
refused with a typed error instead of an empty frame; use AkShare or Tushare for
Hong Kong.

**Volume and amount units:** `volume` is normalised to **shares** and `amount`
to the row's market currency (`CNY` for A-shares, `HKD` for `.HK`), and every
row states `volume_unit: "shares"` and `amount_unit: <currency>`. The vendors
disagree and the conversion lives in the adapter: AkShare reports 成交量 in 手
(100 shares, ×100) and 成交额 in 元; Tushare reports `vol` in 手 (×100) and
`amount` in 千元 (×1000); BaoStock already reports 股 and 元. The same trading
day therefore carries the same `volume` whichever of the three fetched it, which
matters because MCP surfaces `volume` from stored observations.

**Adjustment posture:** all three request unadjusted bars (AkShare `adjust=""`,
Tushare `pro.daily`, BaoStock `adjustflag="3"`). `adj_close` is therefore `null`
and no `split_factor` is written, so a corporate action shows up in the quality
report as `unadjusted_split` until an operator declares the split factor for
that security. The US adapter is the exception: `YFinanceSource` fills
`adj_close` from the vendor's adjusted column.

All three carry the same licence posture: storage allowed, export and share
denied. They are reachable from `janus ingest --source akshare|tushare|baostock`
and from the source registry; MCP exposes no fetch path.

## Multi-market tickers

`YFinanceSource` reads the currency from `janus.markets`: `0700.HK` is stored as
`HKD`, `600519.SS` as `CNY`, and a bare US ticker such as `AAPL` as `USD`. A
dotted ticker whose suffix is not registered (`.HK`, `.SS`) is refused by name
before any fetch; it is never silently labelled USD. Market codes and aliases
(`XHKG`, `HKEX`) resolve to the same registry row.

## Rules

1. **Do not commit or redistribute licensed data.** Tests use small, synthetic
   or public fixtures only.
2. **Cache politely.** The adapters use a local cache and rate limits; do not
   remove them.
3. **Preserve provenance.** Every observation stores `source`, `raw_hash`, and
   `raw_uri` when available.
4. **Point-in-time, not latest.** Use as-filed facts and ALFRED vintages for
   historical views.
5. **No scraping behind a paywall or login.** Do not add adapters that bypass
   access controls.
6. **No investment advice.** Janus is research tooling; it does not recommend
   buys or sells and does not promise returns.

## Attribution

When you publish research that uses these sources, cite the source and the
access date. The project itself ships no data.

## Vendor qualification: FinancialData.Net

Qualification memo only: no adapter, no paid pilot and no vendor API key. Public pages
were first read on 2026-12-10 and re-checked on 2026-12-18; sources are
<https://financialdata.net/faq>, <https://financialdata.net/documentation>,
<https://financialdata.net/pricing>, <https://financialdata.net/terms-of-service>,
<https://financialdata.net/>, <https://financialdata.instatus.com> and the SDK at
<https://github.com/financialdatanet/fdnpy>.

Decision: no-go

Under the current evidence the vendor is not a default source and gets no production
adapter or paid pilot. The decision changes to go only when **all three** conditions
hold; missing any one keeps it no-go:

1. the operator states a concrete need for a commercial-grade HK/international DM EOD
   backup;
2. AkShare/Tushare HK stability or history depth is measured and shown insufficient for
   that need;
3. the vendor answers every question in the matrix below in writing.

### Conflict evidence

1. **No point-in-time fundamentals.** Income-statement samples carry `fiscal_year`,
   `fiscal_period`, `central_index_key` and `period_end_date`, but no `filing_date`,
   acceptance timestamp, accession number or form type; period end or a fixed lag is
   pseudo-PIT, so Janus fundamentals (`published_at`) are not met here. Source:
   <https://financialdata.net/documentation> (accessed 2026-12-18).
2. **Split-adjusted prices only.** FAQ: "stock prices are adjusted for splits". Daily
   price samples carry `trading_symbol`, `date`, `open`, `high`, `low`, `close`,
   `volume`: no `adj_close`, no dividend and no currency; total return needs the
   separate dividends endpoint. Source: <https://financialdata.net/faq> and
   <https://financialdata.net/documentation> (accessed 2026-12-18).
3. **Query-key auth only.** Every URL ends with `?key=API_KEY` (or `&key=API_KEY`), and
   no `Authorization` header is documented; the SDK uses the same query parameter. An
   adapter would have to keep `raw_uri` key-free. Source:
   <https://financialdata.net/documentation> (accessed 2026-12-18).
4. **Licence tiers and price.** Personal-use plans Free ($0), Standard ($29/month) and
   Premium ($69/month) exclude commercial use; Professional ($149/month) adds Internal
   Commercial Use only; Enterprise ($299/month) adds External Commercial Use and Data
   Display & Redistribution. Terms are as-is with no availability commitment and
   liability capped at three months of fees, auto-renewing and non-refundable. Source:
   <https://financialdata.net/pricing> and
   <https://financialdata.net/terms-of-service> (accessed 2026-12-18).

### Coverage

FAQ counts 17,000+ stocks, 22,000+ funds, 5,000+ ETFs, 11,000+ OTC securities and
200,000+ derivatives: roughly 255,000 instruments, most of them derivatives, not a
252k-stock count. The international list names Toronto, London, Frankfurt, Euronext
Paris, Euronext Amsterdam, Tokyo, Hong Kong, Singapore, Switzerland, Australia,
Indonesia, Malaysia, Korea, Brazil, Mexico, India and Bombay. Hong Kong is covered;
Shanghai, Shenzhen and Taiwan are absent, so the A-share leg of #64 stays unsolved.
#754 already shipped optional AkShare/Tushare/BaoStock China/HK EOD
(`docs/DATA_SOURCES.md:17-61`); this vendor would be a paid HK/international backup,
not a gap filler.

### Question matrix

Every answer starts with `answered`, `unanswered` or `not documented` and cites the
public URL and access date (all accessed 2026-12-18).

| Question | Answer |
| --- | --- |
| Authorization header? | not documented: docs specify the key as `?key=API_KEY` / `&key=API_KEY` and show no `Authorization` header — <https://financialdata.net/documentation> (accessed 2026-12-18). |
| Filing date / acceptance timestamp? | not documented: income-statement samples have `fiscal_year`, `fiscal_period`, `period_end_date` and CIK only, with no `filing_date` or acceptance datetime — <https://financialdata.net/documentation> (accessed 2026-12-18). |
| Accession / form type? | not documented: no accession number or form type appears in the fundamental schemas — <https://financialdata.net/documentation> (accessed 2026-12-18). |
| Restatement / vintage? | not documented: docs and FAQ state no as-filed vintage or restatement-retention policy — <https://financialdata.net/documentation>, <https://financialdata.net/faq> (accessed 2026-12-18). |
| HK currency / ISIN? | answered: international company information returns `exchange` and `isin_number` (e.g. `GB00BP6MXD84`); daily prices carry no currency field, and `currency_code` appears only in international statements — <https://financialdata.net/documentation> (accessed 2026-12-18). |
| Dividend-adjusted / total return? | answered: prices are split-adjusted only; samples have no `adj_close` or dividend field, and total return needs the separate dividends endpoint — <https://financialdata.net/faq>, <https://financialdata.net/documentation> (accessed 2026-12-18). |
| Data origin? | not documented: the home page names "trustworthy sources such as the US Securities and Exchange Commission, the Financial Industry Regulatory Authority, etc." with no per-endpoint provenance or method — <https://financialdata.net/> (accessed 2026-12-18). |
| Status page / SLA / uptime? | answered: status page <https://financialdata.instatus.com> reports website and API (v1) 100% uptime for 90 days; home claims 99.9%; terms give no SLA and services are as-is — <https://financialdata.instatus.com>, <https://financialdata.net/terms-of-service> (accessed 2026-12-18). |
| On-prem / self-hosted terms? | not documented: no on-prem or self-hosted deployment term appears in docs, pricing or terms; the offering is a hosted REST API and SDK — <https://financialdata.net/pricing>, <https://financialdata.net/terms-of-service> (accessed 2026-12-18). |
| Redistribution terms? | answered: redistribution needs Enterprise ($299/month, "Data Display & Redistribution"); no functional replica, sub-licence or white-label is allowed, and other plans forbid redistribution — <https://financialdata.net/pricing>, <https://financialdata.net/terms-of-service> (accessed 2026-12-18). |
| Per-endpoint history start? | answered: FAQ gives 10–25 years depending on endpoint, EOD 25+ years and intraday 10+ years; docs say prices >20 years and minute prices >10 years, with no 1964 evidence for fundamentals — <https://financialdata.net/faq>, <https://financialdata.net/documentation> (accessed 2026-12-18). |
| Rate limit / burst? | answered: Free 300 requests/day, Standard 10 requests/s, Premium and Professional 30 requests/s, Enterprise 50 requests/s; per-call record limits are 50–500 rows via `offset` — <https://financialdata.net/documentation>, <https://financialdata.net/pricing> (accessed 2026-12-18). |
| Commercial tier? | answered: Personal Use (Free/Standard/Premium) excludes business use; Professional $149/month is Internal Commercial Use only; Enterprise $299/month adds External Commercial Use and Data Display & Redistribution — <https://financialdata.net/pricing>, <https://financialdata.net/terms-of-service> (accessed 2026-12-18). |
| Coverage / exchanges? | answered: US and international equities on 17 named exchanges including Hong Kong, with no Shanghai, Shenzhen or Taiwan; FAQ counts 17k stocks, 22k funds, 5k ETFs, 11k OTC and 200k derivatives — <https://financialdata.net/faq>, <https://financialdata.net/documentation> (accessed 2026-12-18). |

### Pilot scope (only after go)

20 HK symbols and 10 international DM symbols over 2 years of daily bars, compared with
AkShare/Tushare (HK) and Tiingo/yfinance (US/international). Record six measures:
missing trading days, split adjustment, close timestamp, currency, duplicates/outliers
and rate-limit behaviour. The pilot report carries aggregate metrics only; no vendor raw
rows and no API key are committed or exported (Rules 1, 3 and 5).

### Questions for the vendor

Text only; no message was sent from this PR.

1. Does the API support an `Authorization` header, and is the key accepted there instead
   of the query string?
2. Do fundamental endpoints provide filing date, acceptance datetime, accession number
   and form type, and keep as-filed vintages when a statement is restated?
3. What are the Hong Kong symbol rule, currency, exchange and ISIN returned by the
   symbol and company endpoints?
4. Is there a dividend-adjusted or total-return price field, or only split-adjusted
   close?
5. What is the real history start per endpoint (especially fundamentals and corporate
   actions), and what does "since 1964" refer to?
6. What are the data origin, redistribution rights and the tier for an on-prem or
   self-hosted enterprise deployment?
7. Is there a status page with SLA and uptime history, and what is the rate-limit and
   burst policy?
