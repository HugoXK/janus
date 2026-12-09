"""Static registry of the markets Janus speaks about.

"Market" is a value, not a word: a venue has a MIC code, a timezone, a
currency and the suffix a Yahoo ticker carries. Every later multi-market slice
reads those four facts from here instead of hard-coding one of them again.

Contract
--------
- ``MARKETS`` is the single list. ``resolve_market`` maps a MIC or an exchange
  alias to its row through the calendar fixtures' alias table
  (:meth:`janus.data.calendars.CalendarStore.resolve_mic`) rather than a second
  copy of the MIC list; a code registered here but not yet covered by fixtures
  still resolves from the registry.
- An unknown code raises :class:`ValueError` whose message lists every code
  :func:`resolve_market` accepts -- a fixture MIC or alias the registry refuses
  is never advertised as known. Nothing defaults to XNYS.
- Sessions are resolved by ``CalendarStore`` at a date; this table is static
  facts only and reads no clock. :func:`is_trading_day`, :func:`session_bounds`
  and :func:`market_close` expose that resolution in UTC; a closed day is a
  typed refusal, never a silent fallback to another market.
- Currency is never inferred from a ticker string: ``unit`` comes from
  :class:`Market`.

Operational cost: one lru_cached scan of the fixture root per process. The root
is ``$JANUS_CALENDAR_DIR`` when set, else the checkout's ``examples/calendars``;
a missing root contributes no fixtures instead of changing the answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as Date
from datetime import datetime, time as dt_time, timezone
from functools import lru_cache
from os import environ
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .data.calendars import CalendarError, CalendarStore, CalendarUnavailable

_PACKAGE_CALENDAR_ROOT = Path(__file__).resolve().parents[2] / "examples" / "calendars"


def _calendar_root() -> Path:
    """The fixture root: ``$JANUS_CALENDAR_DIR`` when set, else the checkout."""

    configured = environ.get("JANUS_CALENDAR_DIR")
    return Path(configured) if configured else _PACKAGE_CALENDAR_ROOT


@lru_cache(maxsize=8)
def _calendar_store(root: Path) -> CalendarStore:
    return CalendarStore(root)


@dataclass(frozen=True)
class Market:
    """One venue: its MIC, timezone, currency and Yahoo ticker suffix."""

    mic: str
    timezone: str
    currency: str
    yahoo_suffix: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.mic, str) or not self.mic or not self.mic.isupper():
            raise ValueError(f"market MIC must be an uppercase string, got {self.mic!r}")
        if not isinstance(self.timezone, str) or not self.timezone:
            raise ValueError(f"market timezone must be set for {self.mic}")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"market {self.mic} has an invalid timezone {self.timezone!r}"
            ) from exc
        if (
            not isinstance(self.currency, str)
            or len(self.currency) != 3
            or not self.currency.isupper()
        ):
            raise ValueError(
                f"market {self.mic} currency must be a three-letter code, "
                f"got {self.currency!r}"
            )
        if not isinstance(self.yahoo_suffix, str):
            raise ValueError(f"market {self.mic} suffix must be a string")
        if self.yahoo_suffix and not self.yahoo_suffix.startswith("."):
            raise ValueError(
                f"market {self.mic} yahoo_suffix must start with '.', "
                f"got {self.yahoo_suffix!r}"
            )


MARKETS: dict[str, Market] = {
    "XNYS": Market("XNYS", "America/New_York", "USD", ""),
    "XSHG": Market("XSHG", "Asia/Shanghai", "CNY", ".SS"),
    "XHKG": Market("XHKG", "Asia/Hong_Kong", "HKD", ".HK"),
}


def _default_store() -> CalendarStore:
    return _calendar_store(_calendar_root())


def _resolvable_codes(store: CalendarStore) -> list[str]:
    """The codes ``resolve_market`` accepts, from one shared rule.

    A fixture MIC or alias is advertised only when the venue it maps to has a
    ``MARKETS`` row; the registry refuses a fixture venue it has no row for
    (``XNAS``), so that MIC and its aliases are not "known" either.
    """

    codes: list[str] = [*MARKETS]
    codes.extend(mic for mic in store.mics() if mic in MARKETS)
    codes.extend(
        alias
        for alias, owners in store.aliases().items()
        if len(owners) == 1 and owners[0] in MARKETS
    )
    return codes


def known_codes(calendars: CalendarStore | None = None) -> tuple[str, ...]:
    """Every code this registry can resolve: MICs first, then aliases."""

    store = calendars if calendars is not None else _default_store()
    chosen: dict[str, str] = {}
    for code in _resolvable_codes(store):
        key = code.casefold()
        current = chosen.get(key)
        if current is None or (code.isupper() and not current.isupper()):
            chosen[key] = code
    return tuple(
        sorted(chosen.values(), key=lambda code: (not code.isupper(), code.casefold()))
    )


def resolve_market(code: str, *, calendars: CalendarStore | None = None) -> Market:
    """Resolve a MIC or exchange alias to its :class:`Market` row.

    ``calendars`` is injected by tests; the default reads the fixture root
    (``$JANUS_CALENDAR_DIR``, else the checkout's ``examples/calendars``). An
    unknown code is refused with the full list of resolvable codes; it is never
    defaulted to XNYS.
    """

    text = str(code or "").strip()
    if not text:
        raise ValueError(
            "market code must not be empty; known codes: "
            + ", ".join(known_codes(calendars))
        )
    store = calendars if calendars is not None else _default_store()
    try:
        mic = store.resolve_mic(text)
    except CalendarError:
        mic = None
    if mic is not None and mic in MARKETS:
        return MARKETS[mic]
    upper = text.upper()
    if upper in MARKETS:
        # A registry row whose calendar fixture has not landed yet.
        return MARKETS[upper]
    raise ValueError(
        f"unknown market code {text!r}; known codes: "
        + ", ".join(known_codes(store))
    )


class MarketCalendarError(LookupError):
    """A market's calendar cannot answer for a date.

    The message always carries the resolved MIC and the ISO date, so a caller
    that asked for ``XSHG`` on a day the fixture does not cover can name both
    instead of receiving a bare ``unknown MIC`` or a silent close.
    """

    def __init__(self, mic: str, day: Date, reason: str) -> None:
        self.mic = mic
        self.day = day
        self.reason = reason
        super().__init__(
            f"market {mic} has no session for {day.isoformat()}: {reason}"
        )


class MarketClosed(MarketCalendarError, ValueError):
    """The date is answerable and the venue is closed.

    ``reason`` is the calendar's own reason (``weekend`` or a holiday name), so
    a caller can distinguish a weekend from a holiday without parsing prose.
    """


def _store_for(calendars: CalendarStore | None) -> CalendarStore:
    return calendars if calendars is not None else _default_store()


def _market_and_store(
    code: str, day: Date, calendars: CalendarStore | None
) -> tuple[Market, CalendarStore]:
    store = _store_for(calendars)
    try:
        market = resolve_market(code, calendars=store)
    except ValueError as exc:
        raise MarketCalendarError(str(code).strip() or "<empty>", day, str(exc)) from exc
    return market, store


def _session(market: Market, day: Date, as_of: datetime | None, store: CalendarStore):
    try:
        return store.session(market.mic, day, as_of)
    except (CalendarError, CalendarUnavailable) as exc:
        raise MarketCalendarError(market.mic, day, str(exc)) from exc


def is_trading_day(
    code: str,
    day: Date,
    *,
    as_of: datetime | None = None,
    calendars: CalendarStore | None = None,
) -> bool:
    """Whether ``code``'s venue holds a session on ``day``.

    ``as_of`` selects the calendar revision; the default is the newest fixture
    the process can see, which is what a live check wants. A weekend, holiday
    or half-day is answered from the fixture; a venue with no fixture or an
    uncovered year raises :class:`MarketCalendarError` naming both.
    """

    market, store = _market_and_store(code, day, calendars)
    return _session(market, day, as_of, store).status == "session"


def session_bounds(
    code: str,
    day: Date,
    *,
    as_of: datetime | None = None,
    calendars: CalendarStore | None = None,
) -> tuple[datetime, datetime]:
    """The venue's session as ``(open_utc, close_utc)`` for ``day``.

    The fixture stores local ``HH:MM`` clocks; this converts them with the
    market's IANA zone, so a daylight-saving change is the zone's problem and
    not a second table. A half-day returns its early close. A closed day raises
    :class:`MarketClosed` with the venue's own reason. A local clock that falls
    inside a spring-forward gap is normalised by ``zoneinfo``; today's fixtures
    open at 09:30, after the gap.
    """

    market, store = _market_and_store(code, day, calendars)
    session = _session(market, day, as_of, store)
    if session.status != "session" or not session.open or not session.close:
        raise MarketClosed(
            market.mic,
            day,
            session.reason or session.status or "no session",
        )
    zone = ZoneInfo(market.timezone)
    try:
        opened = datetime.combine(
            day, dt_time.fromisoformat(session.open), tzinfo=zone
        ).astimezone(timezone.utc)
        closed = datetime.combine(
            day, dt_time.fromisoformat(session.close), tzinfo=zone
        ).astimezone(timezone.utc)
    except ValueError as exc:
        raise MarketCalendarError(market.mic, day, f"invalid clock: {exc}") from exc
    if closed <= opened:
        raise MarketCalendarError(
            market.mic, day, f"close {session.close} is not after open {session.open}"
        )
    return opened, closed


def market_close(
    code: str,
    day: Date,
    *,
    as_of: datetime | None = None,
    calendars: CalendarStore | None = None,
) -> datetime:
    """The UTC close instant for ``code`` on ``day``.

    A price published for the day becomes visible at this instant, so callers
    that stamp daily observations use one definition instead of a new
    ``23:59:59Z`` per adapter.
    """

    return session_bounds(code, day, as_of=as_of, calendars=calendars)[1]
