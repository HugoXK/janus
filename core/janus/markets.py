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
- An unknown code raises :class:`ValueError` whose message lists every known
  code, MIC and alias. Nothing defaults to XNYS.
- Sessions are resolved by ``CalendarStore`` at a date; this table is static
  facts only and reads no clock.
- Currency is never inferred from a ticker string: ``unit`` comes from
  :class:`Market`.

Operational cost: one lru_cached scan of ``examples/calendars`` per process.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .data.calendars import CalendarError, CalendarStore

_CALENDAR_ROOT = Path(__file__).resolve().parents[2] / "examples" / "calendars"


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


@lru_cache(maxsize=1)
def _calendar_store() -> CalendarStore:
    return CalendarStore(_CALENDAR_ROOT)


def known_codes(calendars: CalendarStore | None = None) -> tuple[str, ...]:
    """Every code this registry can resolve: MICs first, then aliases."""

    store = calendars if calendars is not None else _calendar_store()
    chosen: dict[str, str] = {}
    for code in [*MARKETS, *store.mics(), *store.aliases()]:
        key = code.casefold()
        current = chosen.get(key)
        if current is None or (code.isupper() and not current.isupper()):
            chosen[key] = code
    return tuple(
        sorted(chosen.values(), key=lambda code: (not code.isupper(), code.casefold()))
    )


def resolve_market(code: str, *, calendars: CalendarStore | None = None) -> Market:
    """Resolve a MIC or exchange alias to its :class:`Market` row.

    ``calendars`` is injected by tests; the default reads the checked-in
    fixtures under ``examples/calendars``. An unknown code is refused with the
    full list of known codes; it is never defaulted to XNYS.
    """

    text = str(code or "").strip()
    if not text:
        raise ValueError(
            "market code must not be empty; known codes: "
            + ", ".join(known_codes(calendars))
        )
    store = calendars if calendars is not None else _calendar_store()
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
