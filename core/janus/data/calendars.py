"""Point-in-time trading calendars.

A calendar is an **exception table**, not 250 session rows: per venue and
knowledge date, a file under ``<MIC>/<retrieved-at>.json`` lists the venue's
default session, its holidays and its half-days. Session resolution is ordered
and deterministic so a reader can predict the answer without running it:

1. newest file with ``retrieved_at <= as_of`` (none -> insufficient data);
2. ``date.year`` must be in ``covered_years`` (else insufficient data);
3. Saturday/Sunday -> ``closed``, reason ``weekend``;
4. date in ``half_days`` -> ``session`` with that close;
5. date in ``holidays`` -> ``closed`` with the holiday name;
6. otherwise -> ``session`` with the default session.

Weekend is checked *after* version selection on purpose: a venue we know
nothing about must not fail open just because the date is a Saturday.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date as Date
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

MAX_RANGE_DAYS = 731


class CalendarError(ValueError):
    """Bad input: unknown venue, malformed file/value, unusable range."""


class CalendarUnavailable(LookupError):
    """The venue exists but the requested date is not answerable.

    Carries the provenance of the calendar file it was decided against, so a
    row in ``CalendarStore.sessions()`` names its timezone, retrieval date and
    source instead of being an anonymous ``unknown``.
    """

    def __init__(
        self,
        message: str,
        *,
        timezone: str = "",
        retrieved_at: str = "",
        source_uri: str = "",
    ) -> None:
        super().__init__(message)
        self.timezone = timezone
        self.retrieved_at = retrieved_at
        self.source_uri = source_uri


def parse_date_option(value: str, option: str) -> Date:
    """Parse one ``YYYY-MM-DD`` option, naming the flag in the error.

    Date parsing lives here, next to the calendar model, so the CLI keeps a
    single timestamp parser (``_stamp_option``) and cannot grow a second,
    divergent coercion path.
    """

    try:
        return Date.fromisoformat(value)
    except ValueError as exc:
        raise CalendarError(f"{option} must be YYYY-MM-DD") from exc


@dataclass(frozen=True)
class CalendarSession:
    mic: str
    date: Date
    status: str
    reason: str
    open: Optional[str] = None
    close: Optional[str] = None
    breaks: tuple[tuple[str, str], ...] = ()
    timezone: str = ""
    retrieved_at: str = ""
    source_uri: str = ""
    authoritative: bool = False

    @property
    def half_day(self) -> bool:
        return self.status == "session" and self.reason == "half-day"

    def spans(self) -> str:
        if self.status != "session" or not self.open or not self.close:
            return ""
        spans: list[tuple[str, str]] = []
        start = self.open
        for break_open, break_close in self.breaks:
            if break_close <= start or break_open >= self.close:
                continue
            if break_open > start:
                spans.append((start, break_open))
            if break_close < self.close:
                start = break_close
            else:
                start = self.close
        if start < self.close:
            spans.append((start, self.close))
        return ", ".join(f"{opening}\u2013{closing}" for opening, closing in spans)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mic": self.mic,
            "date": self.date.isoformat(),
            "status": self.status,
            "reason": self.reason,
            "open": self.open,
            "close": self.close,
            "breaks": [list(pair) for pair in self.breaks],
            "timezone": self.timezone,
            "retrieved_at": self.retrieved_at,
            "source_uri": self.source_uri,
            "authoritative": self.authoritative,
        }


@dataclass(frozen=True)
class CalendarFile:
    path: Path
    mic: str
    name: str
    exchange_aliases: tuple[str, ...]
    timezone: str
    retrieved_at: datetime
    source_uri: str
    covered_years: frozenset[int]
    default_open: str
    default_close: str
    breaks: tuple[tuple[str, str], ...]
    holidays: dict[Date, str] = field(default_factory=dict)
    half_days: dict[Date, str] = field(default_factory=dict)
    authoritative: bool = False


def _authoritative(path: Path, payload: dict[str, Any]) -> bool:
    """The optional ``authoritative`` flag: absent means the file is a sample.

    The files shipped in ``examples/`` pin the format rather than quote an
    exchange notice, so they leave the key out and stay readable. A declared
    value of the wrong type is a usage error naming the file and the field,
    like every other malformed key; ``1`` and ``"true"`` are refused because
    a lenient read would let a typo claim authority silently.
    """

    if "authoritative" not in payload:
        return False
    raw = payload["authoritative"]
    if not isinstance(raw, bool):
        raise CalendarError(f"{path}: authoritative must be a boolean")
    return raw


def _clock(value: Any, *, where: str) -> str:
    text = str(value or "").strip()
    try:
        parsed = datetime.strptime(text, "%H:%M")
    except ValueError as exc:
        raise CalendarError(f"{where}: {text!r} is not HH:MM") from exc
    return parsed.strftime("%H:%M")


def _day(value: Any, *, where: str) -> Date:
    try:
        return Date.fromisoformat(str(value))
    except ValueError as exc:
        raise CalendarError(f"{where}: {value!r} is not YYYY-MM-DD") from exc


def _breaks(
    path: Path, session: dict[str, Any], *, default_open: str, default_close: str
) -> tuple[tuple[str, str], ...]:
    """Validate ``default_session.breaks`` before anything indexes it.

    A file is operator input, so every shape is named here with the path and
    the pair that is wrong instead of leaking an ``IndexError`` out of the
    loader. A break must be a two-element clock pair inside the session, and
    it must open before it closes: ``spans()`` silently drops a nonsensical
    pair, which would turn a typo into a continuous session.
    """

    raw = session.get("breaks", [])
    if not isinstance(raw, list):
        raise CalendarError(
            f"{path}: default_session.breaks must be a list of [open, close] pairs"
        )
    pairs: list[tuple[str, str]] = []
    for index, pair in enumerate(raw):
        where = f"{path}: default_session.breaks[{index}]"
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise CalendarError(f"{where}: {pair!r} is not an [open, close] pair")
        break_open = _clock(pair[0], where=f"{where}.open")
        break_close = _clock(pair[1], where=f"{where}.close")
        if break_open >= break_close:
            raise CalendarError(
                f"{where}: break {break_open}\u2013{break_close} must open before it closes"
            )
        if break_open < default_open or break_close > default_close:
            raise CalendarError(
                f"{where}: break {break_open}\u2013{break_close} falls outside "
                f"the session {default_open}\u2013{default_close}"
            )
        pairs.append((break_open, break_close))
    return tuple(pairs)


def _load_file(path: Path) -> CalendarFile:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CalendarError(f"{path}: unreadable calendar ({exc})") from exc
    if not isinstance(payload, dict):
        raise CalendarError(f"{path}: calendar must be a JSON object")
    try:
        mic = str(payload["mic"]).strip().upper()
        retrieved_at = datetime.fromisoformat(
            str(payload["retrieved_at"]).replace("Z", "+00:00")
        )
        timezone_name = str(payload["timezone"]).strip()
        covered_years = frozenset(int(year) for year in payload["covered_years"])
        session = payload["default_session"]
        default_open = _clock(session["open"], where=f"{path}: default_session.open")
        default_close = _clock(session["close"], where=f"{path}: default_session.close")
        breaks = _breaks(
            path, session, default_open=default_open, default_close=default_close
        )
    except CalendarError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise CalendarError(f"{path}: invalid calendar ({exc})") from exc
    if retrieved_at.tzinfo is None:
        raise CalendarError(f"{path}: retrieved_at must be timezone-aware")
    if path.parent.name != mic:
        raise CalendarError(
            f"{path}: mic {mic} does not match directory {path.parent.name}"
        )
    holidays: dict[Date, str] = {}
    for entry in payload.get("holidays", []):
        try:
            holidays[_day(entry["date"], where=f"{path}: holidays")] = str(
                entry.get("name", "holiday")
            )
        except (KeyError, TypeError) as exc:
            raise CalendarError(f"{path}: invalid holiday entry ({exc})") from exc
    half_days: dict[Date, str] = {}
    for entry in payload.get("half_days", []):
        try:
            half_days[_day(entry["date"], where=f"{path}: half_days")] = _clock(
                entry["close"], where=f"{path}: half_days.close"
            )
        except (KeyError, TypeError) as exc:
            raise CalendarError(f"{path}: invalid half-day entry ({exc})") from exc
    return CalendarFile(
        path=path,
        mic=mic,
        name=str(payload.get("name", mic)),
        exchange_aliases=tuple(
            str(alias).strip() for alias in payload.get("exchange_aliases", []) if str(alias).strip()
        ),
        timezone=timezone_name,
        retrieved_at=retrieved_at.astimezone(timezone.utc),
        source_uri=str(payload.get("source_uri", "")),
        covered_years=covered_years,
        default_open=default_open,
        default_close=default_close,
        breaks=breaks,
        holidays=holidays,
        half_days=half_days,
        authoritative=_authoritative(path, payload),
    )


class CalendarStore:
    """Calendars on disk, read at one knowledge time."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.files: list[CalendarFile] = []
        if self.root.exists():
            for path in sorted(self.root.glob("*/[0-9]*.json")):
                self.files.append(_load_file(path))

    def mics(self) -> list[str]:
        return sorted({calendar.mic for calendar in self.files})

    def aliases(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for calendar in self.files:
            for alias in calendar.exchange_aliases:
                found.setdefault(alias.casefold(), []).append(calendar.mic)
        return {alias: sorted(set(mics)) for alias, mics in sorted(found.items())}

    def resolve_mic(self, value: str) -> str:
        """Map a MIC or an exchange alias to the one venue that owns it."""

        text = str(value or "").strip()
        if not text:
            raise CalendarError("--mic/--exchange must not be empty")
        known = self.mics()
        if text.upper() in known:
            return text.upper()
        key = text.casefold()
        owners: dict[str, list[Path]] = {}
        for calendar in self.files:
            if key in {alias.casefold() for alias in calendar.exchange_aliases}:
                owners.setdefault(calendar.mic, []).append(calendar.path)
        if not owners:
            aliases = ", ".join(sorted(self.aliases())) or "none"
            raise CalendarError(
                f"unknown MIC or exchange {text!r}; known MICs: "
                f"{', '.join(known) or 'none'}; known aliases: {aliases}"
            )
        if len(owners) > 1:
            details = "; ".join(
                f"{mic}: {', '.join(str(path) for path in paths)}"
                for mic, paths in sorted(owners.items())
            )
            raise CalendarError(
                f"exchange alias {text!r} is claimed by more than one venue: {details}"
            )
        return next(iter(owners))

    def _version_for(
        self, mic: str, as_of: datetime
    ) -> CalendarFile:
        candidates = [calendar for calendar in self.files if calendar.mic == mic]
        if not candidates:
            raise CalendarError(
                f"unknown MIC {mic}; known MICs: {', '.join(self.mics()) or 'none'}"
            )
        eligible = [
            calendar for calendar in candidates if calendar.retrieved_at <= as_of
        ]
        if not eligible:
            earliest = min(calendar.retrieved_at for calendar in candidates)
            newest = max(candidates, key=lambda calendar: calendar.retrieved_at)
            raise CalendarUnavailable(
                f"insufficient data \u2014 no {mic} calendar retrieved at or before "
                f"{as_of.isoformat()} (earliest "
                f"{earliest.astimezone(timezone.utc).date().isoformat()})",
                timezone=newest.timezone,
                retrieved_at=newest.retrieved_at.date().isoformat(),
                source_uri=newest.source_uri,
            )
        return max(eligible, key=lambda calendar: calendar.retrieved_at)

    def session(
        self, mic: str, day: Date, as_of: Optional[datetime] = None
    ) -> CalendarSession:
        stamp = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
        calendar = self._version_for(mic, stamp)
        retrieved = calendar.retrieved_at.date().isoformat()
        if day.year not in calendar.covered_years:
            years = ", ".join(str(year) for year in sorted(calendar.covered_years))
            raise CalendarUnavailable(
                f"insufficient data \u2014 {mic} calendar covers {years}, asked {day.year}",
                timezone=calendar.timezone,
                retrieved_at=retrieved,
                source_uri=calendar.source_uri,
            )
        if day.weekday() >= 5:
            return CalendarSession(
                mic=mic,
                date=day,
                status="closed",
                reason="weekend",
                timezone=calendar.timezone,
                retrieved_at=retrieved,
                source_uri=calendar.source_uri,
                authoritative=calendar.authoritative,
            )
        if day in calendar.half_days:
            return CalendarSession(
                mic=mic,
                date=day,
                status="session",
                reason="half-day",
                open=calendar.default_open,
                close=calendar.half_days[day],
                breaks=calendar.breaks,
                timezone=calendar.timezone,
                retrieved_at=retrieved,
                source_uri=calendar.source_uri,
                authoritative=calendar.authoritative,
            )
        if day in calendar.holidays:
            return CalendarSession(
                mic=mic,
                date=day,
                status="closed",
                reason=calendar.holidays[day],
                timezone=calendar.timezone,
                retrieved_at=retrieved,
                source_uri=calendar.source_uri,
                authoritative=calendar.authoritative,
            )
        return CalendarSession(
            mic=mic,
            date=day,
            status="session",
            reason="",
            open=calendar.default_open,
            close=calendar.default_close,
            breaks=calendar.breaks,
            timezone=calendar.timezone,
            retrieved_at=retrieved,
            source_uri=calendar.source_uri,
            authoritative=calendar.authoritative,
        )

    def sessions(
        self, mic: str, start: Date, end: Date, as_of: Optional[datetime] = None
    ) -> list[CalendarSession]:
        if end < start:
            raise CalendarError("--to must be on or after --from")
        if (end - start).days > MAX_RANGE_DAYS:
            raise CalendarError(f"range exceeds {MAX_RANGE_DAYS} days")
        rows: list[CalendarSession] = []
        cursor = start
        while cursor <= end:
            try:
                rows.append(self.session(mic, cursor, as_of))
            except CalendarUnavailable as exc:
                rows.append(
                    CalendarSession(
                        mic=mic,
                        date=cursor,
                        status="unknown",
                        reason=str(exc),
                        timezone=exc.timezone,
                        retrieved_at=exc.retrieved_at,
                        source_uri=exc.source_uri,
                    )
                )
            cursor += timedelta(days=1)
        return rows
