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
