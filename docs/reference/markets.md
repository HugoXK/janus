# Markets reference

`janus.markets` is the single registry for the venues Janus names. It holds
static facts only: a MIC, a timezone, a currency and the Yahoo ticker suffix.
It reads no clock, no store and no network.

```python
from janus.markets import MARKETS, Market, MarketCalendarError, MarketClosed, is_trading_day, known_codes, market_close, resolve_market, session_bounds
```

## `Market`

```python
@dataclass(frozen=True)
class Market:
    mic: str
    timezone: str
    currency: str
    yahoo_suffix: str = ""
```

Construction validates all four fields and raises `ValueError` on a bad row:

- `mic` must be a non-empty uppercase string.
- `timezone` must be a non-empty valid IANA zone; `ZoneInfo` must accept it.
- `currency` must be exactly three uppercase letters.
- `yahoo_suffix` must be a string; when present it must start with `.`.

```python
>>> Market("XHKG", "Asia/Hong_Kong", "HKD", ".HK")
Market(mic='XHKG', timezone='Asia/Hong_Kong', currency='HKD', yahoo_suffix='.HK')
```

## `MARKETS`

The registry has three rows. It is not extended at runtime:

| MIC | Timezone | Currency | Yahoo suffix |
| --- | --- | --- | --- |
| `XNYS` | `America/New_York` | `USD` | `""` |
| `XSHG` | `Asia/Shanghai` | `CNY` | `.SS` |
| `XHKG` | `Asia/Hong_Kong` | `HKD` | `.HK` |

```python
>>> MARKETS["XHKG"].currency
'HKD'
```

## `known_codes`

```python
def known_codes(calendars: CalendarStore | None = None) -> tuple[str, ...]
```

Returns every code `resolve_market()` accepts: registry MICs first, then the
aliases of calendar fixtures whose venue has a registry row. The result is a
tuple sorted with uppercase MICs before aliases, then casefold order. A fixture
venue with no registry row (`XNAS`) and its aliases are not advertised.

With the checkout's `examples/calendars` fixtures:

```python
>>> known_codes()
('XHKG', 'XNYS', 'XSHG', 'hkex', 'hong kong')
```

With an empty fixture root the registry rows are still returned, so a missing
calendar directory never removes a market.

## `resolve_market`

```python
def resolve_market(code: str, *, calendars: CalendarStore | None = None) -> Market
```

Accepts a MIC (`XHKG`) or an exchange alias from the calendar fixtures (`HKEX`,
`Hong Kong`). Matching is case-insensitive and surrounding whitespace is
ignored. The result is always one of the `MARKETS` rows:

```python
>>> resolve_market(" Xhkg ").mic
'XHKG'
>>> resolve_market("HKEX").currency
'HKD'
```

An unknown code is refused, and the message lists every resolvable code:

```python
>>> resolve_market("HKFE")
Traceback (most recent call last):
ValueError: unknown market code 'HKFE'; known codes: XHKG, XNYS, XSHG, hkex, hong kong
```

Nothing defaults to `XNYS`. A caller that wants a US default must choose it
explicitly — no adapter guesses one. `janus.data.yfinance_source.YFinanceSource.fetch`
takes the entity id it is handed, does no ticker-to-market resolution, and labels
every observation `USD` whatever market the id belongs to
(`core/janus/data/yfinance_source.py:28`, `:60`).

## `MarketCalendarError`

```python
class MarketCalendarError(LookupError)
```

Raised when a venue's calendar cannot answer for a date: no fixture for the
MIC, an uncovered year, or an unresolvable code. The message always carries
the MIC (or the code that could not be resolved) and the ISO date, so a caller
can name both instead of receiving a bare `unknown MIC`.

## `MarketClosed`

```python
class MarketClosed(MarketCalendarError, ValueError)
```

Raised when the date is answerable and the venue is closed. `reason` is the
calendar's own (`weekend` or a holiday name), so a weekend is distinguishable
from a holiday without parsing prose.

## `is_trading_day`

```python
def is_trading_day(code: str, day: Date, *, as_of: datetime | None = None, calendars: CalendarStore | None = None) -> bool
```

Whether `code`'s venue holds a session on `day`. `as_of` selects the calendar
revision; the default is the newest fixture the process can see. A weekend,
holiday or half-day is answered from the fixture; a venue with no fixture or
an uncovered year raises `MarketCalendarError` naming both.

## `session_bounds`

```python
def session_bounds(code: str, day: Date, *, as_of: datetime | None = None, calendars: CalendarStore | None = None) -> tuple[datetime, datetime]
```

The venue's session as `(open_utc, close_utc)`. The fixture stores local
`HH:MM` clocks; this converts them with the market's IANA zone, so a
daylight-saving change is the zone's problem and not a second table. A
half-day returns its early close; a closed day raises `MarketClosed`.

## `market_close`

```python
def market_close(code: str, day: Date, *, as_of: datetime | None = None, calendars: CalendarStore | None = None) -> datetime
```

The UTC close instant for `code` on `day` — the moment a price published for
that day becomes visible. Callers that stamp daily observations use this one
definition instead of a per-adapter `23:59:59Z`.

## Boundaries

- This page documents the registry, not adapter behaviour. Data-source terms
  and provenance live in [Data sources and terms](../DATA_SOURCES.md).
- The table is static facts, not a trading calendar. Sessions, holidays and
  half-days come from `CalendarStore` and the fixtures, exposed through
  `is_trading_day`, `session_bounds` and `market_close`; the page names the
  contract, the fixtures hold the data.
- Adding a market is a code change to `MARKETS`, a calendar fixture, and this
  page. Unknown codes are never guessed.
