# Trading calendars

`janus calendar` answers one venue-day question: **was the venue open, and
between which times?** It reads an on-disk exception table and never guesses. A
date the data cannot answer is `unknown`, which is not the same answer as
`closed` — see [Unknown is not closed](#unknown-is-not-closed).

## File format

One file per venue per knowledge date: `calendars/<MIC>/<retrieved-at>.json`
(the default directory is `$JANUS_CALENDAR_DIR`, else `./calendars`; override
with `--calendar-dir`). `examples/calendars/` ships three files that pin the
format, not authoritative market data — they leave out the optional
`"authoritative"` flag on purpose, so every answer computed from them is a
sample and says so in the CLI.

```json
{
  "mic": "XHKG",
  "name": "Hong Kong Stock Exchange",
  "exchange_aliases": ["HKEX", "XHKG", "Hong Kong"],
  "timezone": "Asia/Hong_Kong",
  "retrieved_at": "2025-11-20T00:00:00Z",
  "source_uri": "https://www.hkex.com.hk/Market-Data/Trading-Calendar",
  "authoritative": true,
  "covered_years": [2026],
  "default_session": {"open": "09:30", "close": "16:00", "breaks": [["12:00", "13:00"]]},
  "holidays": [{"date": "2026-02-17", "name": "Lunar New Year Day 1"}],
  "half_days": [{"date": "2026-02-16", "close": "12:00", "name": "Lunar New Year Eve"}]
}
```

A venue-year is a handful of exception lines a human can check against the
exchange notice, not 250 computed session rows. `mic` must equal the directory
name; times are `HH:MM`; every date is `YYYY-MM-DD`; `retrieved_at` must carry a
timezone. `default_session.breaks` is a list of `[open, close]` pairs; each pair
must open before it closes and must sit inside `open`–`close`, because a break
outside the session would be silently dropped and render a continuous session.
A malformed file is a usage error (exit 2) naming the file and the offending
field, never a traceback.

### Authoritative or sample

`"authoritative"` is optional and defaults to `false`; it accepts JSON booleans
only, so `"true"`, `1` and `null` are usage errors naming the field. Write
`true` only when the rows were checked against the notice in `source_uri`.

A file that does not declare it is a **sample**: `source_uri` is where the
format came from, not a transcription of that notice, and the answer says so
rather than reading as provenance. The human line carries `sample` between the
retrieval date and the source:

```
XHKG 2026-02-17 closed — Lunar New Year Day 1 (retrieved 2025-11-20, sample, source https://...)
```

`--json` reports the same fact as `"authoritative": false`; a declared-true
file omits the word in the text and reports `true`. Machine-readable callers
should branch on that key, not on the word. Shipping samples instead of a
transcribed year is deliberate: a hand-copied schedule cannot be audited against
the notice it claims, and it goes stale every January.

## Resolution rule (ordered, deterministic)

For `(MIC, date, as_of)`:

1. Newest file with `retrieved_at <= as_of`. None → insufficient data, and the
   message names the earliest `retrieved_at`; the newest file is never used.
   `retrieved_at` is the knowledge time the file declares: it is not checked
   against the reader's clock, and a stamp in the future is not an error. Such a
   file is simply not eligible for an earlier `as_of` — that read is
   insufficient data, never a downgrade to an older file and never an error.
2. `date.year` must be in `covered_years` → otherwise insufficient data, naming
   the covered years.
3. Saturday/Sunday → `closed`, reason `weekend`.
4. Date in `half_days` → `session` with that close.
5. Date in `holidays` → `closed` with the holiday name.
6. Otherwise → `session` with `default_session` (breaks rendered as spans).

Weekend is checked **after** version selection on purpose: an unknown venue must
not fail open just because the date happens to be a Saturday.

`as_of` changes the answer, not just the filter: `examples/calendars/XHKG`
declares 2026-12-24 as a normal session at `2025-11-20`, then revises it to a
half-day at `2026-01-15`. With `--as-of 2025-12-01` the answer is
`09:30–16:00`; with `--as-of 2026-02-01` it is `09:30–12:00 half-day`.

## CLI

```sh
janus calendar session --mic XHKG --date 2026-02-17
# XHKG 2026-02-17 closed — Lunar New Year Day 1 (retrieved 2025-11-20, sample, source https://...)

janus calendar sessions --mic XHKG --from 2026-02-13 --to 2026-02-24 [--json]
```

`--exchange HKEX` resolves through `exchange_aliases`, case-insensitively; an
alias claimed by two different venues is a usage error naming both files.
`--json` emits the same values as objects (`mic`, `date`, `status`, `reason`,
`open`, `close`, `breaks`, `timezone`, `retrieved_at`, `source_uri`,
`authoritative`).

Exit codes: `0` answered, `2` bad input (unknown MIC/alias, malformed date or
file, range over 731 days), `3` insufficient data (no version at or before
`as_of`, year outside `covered_years`). `sessions` prints every date in the
range, ascending, and exits 3 if any row is `unknown`.

## Reading a session from Python

`janus.markets` resolves a MIC, exchange alias or bare market code and exposes
the same answer in UTC, so a caller does not re-implement the local-clock
conversion:

```python
from datetime import date
from janus.markets import is_trading_day, market_close, session_bounds

is_trading_day("XHKG", date(2026, 2, 16))          # True (half-day)
session_bounds("XHKG", date(2026, 2, 16))          # (01:30Z, 04:00Z)
market_close("XHKG", date(2026, 1, 5))             # 08:00Z
```

- The venue's `timezone` is the registry row; the local `HH:MM` clocks come from
  the calendar file. A daylight-saving transition is therefore the zone's
  problem, not a second table.
- A holiday or weekend is `is_trading_day(...) is False`; `session_bounds` and
  `market_close` raise `MarketClosed` carrying `mic`, `day` and the calendar's
  own `reason`.
- A venue with no fixture, an uncovered year, or an unknown code raises
  `MarketCalendarError` naming both the MIC and the ISO date. Nothing falls back
  to New York or USD.
- A venue needs **both** a registry row and a committed calendar file. `XNYS`
  has the row but no fixture in `examples/calendars/`, and the shipped `XNAS`
  fixture is not a registry code, so both refuse here; the example above uses
  `XHKG`, the one venue this repository serves end to end.
- `as_of` selects the calendar revision exactly as the CLI does.

## Adding a venue

1. Create `calendars/<MIC>/` and a file named for the retrieval date.
2. Fill `mic`, `timezone`, `source_uri`, `covered_years` and `default_session`;
   add `"authoritative": true` only once the rows match the cited notice.
3. Add only the exceptions: holidays and half-days, each with its own
   `source_uri` when it comes from a separate notice.
4. Run `janus calendar session --mic <MIC> --date <known-holiday>` and one
   normal session; both must match the exchange notice.

Retrievals are revisions, not edits: correct a wrong row by writing a new
`<retrieved-at>.json`, so a historical `as_of` keeps the answer it was computed
with.

## Unknown is not closed

`closed` means "the venue was deliberately shut" (weekend, holiday). `unknown`
means "the data cannot answer", and the command exits 3. Collapsing the two
would let a script present a missing calendar as a holiday — a stale close
labelled "as of yesterday" is a wrong number, which is worse than a missing one.
An `unknown` row still carries the provenance of the file it was decided
against: `timezone`, `retrieved_at` and `source_uri` appear in `--json` and in
the text line, so a row the calendar cannot answer is never anonymous. For "no
version at or before `as_of`" the provenance is the newest file that exists.
