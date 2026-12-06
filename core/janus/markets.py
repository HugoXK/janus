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
  facts only and reads no clock.
- Currency is never inferred from a ticker string: ``unit`` comes from
  :class:`Market`.

Operational cost: one lru_cached scan of the fixture root per process. The root
is ``$JANUS_CALENDAR_DIR`` when set, else the checkout's ``examples/calendars``;
a missing root contributes no fixtures instead of changing the answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from os import environ
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .data.calendars import CalendarError, CalendarStore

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
