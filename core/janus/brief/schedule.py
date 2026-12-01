"""Scheduled daily brief: a validated config and one run entry point.

The repository ships no daemon. ``config/brief.toml`` records the local time,
the explicit zone, and the entities to render; an outside scheduler calls
``janus briefs run`` at that local time. One invocation renders every entity
once with ``as_of`` pinned to the run instant, writes one JSON document, and
appends exactly one line to the run log.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover - optional fallback
        tomllib = None  # type: ignore[assignment]

from ..logging import log_event, redact
from ..memory.store import JanusStore

DEFAULT_SCHEDULE_PATH = Path("config/brief.toml")
RUN_LOG_MAX_LINES = 1000
ERROR_MAX_CHARS = 500

_AT_RE = re.compile(r"^(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d)$")
_FIXED_ZONE_RE = re.compile(r"^(?P<sign>[+-])(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d)$")
_SCHEDULE_KEYS = {"at", "timezone", "entities", "output_dir", "log"}

Render = Callable[[str, datetime], dict[str, Any]]


class BriefScheduleError(ValueError):
    """The schedule file cannot be run as written."""


class BriefRunError(RuntimeError):
    """A run failed and its failure line has already been logged."""


@dataclass(frozen=True)
class BriefSchedule:
    """A local wall-clock time, its zone, and what to render at it."""

    at: str
    timezone: str
    entities: tuple[str, ...]
    output_dir: Path
    log_path: Path
    source: Optional[str] = None

    def __post_init__(self) -> None:
        if not _AT_RE.match(str(self.at)):
            raise BriefScheduleError(f"brief.at must be HH:MM in 24-hour form, got {self.at!r}")
        if not str(self.timezone).strip():
            raise BriefScheduleError(
                "brief.timezone must be an explicit IANA zone or offset, not a bare local time"
            )
        _resolve_zone(str(self.timezone))
        if not self.entities:
            raise BriefScheduleError("brief.entities must name at least one entity")
        for entity in self.entities:
            if not isinstance(entity, str) or not entity.strip():
                raise BriefScheduleError(
                    f"brief.entities must contain non-empty strings, got {entity!r}"
                )
        if len(set(self.entities)) != len(self.entities):
            raise BriefScheduleError("brief.entities contains a duplicate")
        if not str(self.output_dir).strip():
            raise BriefScheduleError("brief.output_dir must not be empty")
        if not str(self.log_path).strip():
            raise BriefScheduleError("brief.log must not be empty")

    @property
    def local_time(self) -> time:
        hour, minute = self.at.split(":", 1)
        return time(int(hour), int(minute))

    @property
    def zone(self) -> tzinfo:
        return _resolve_zone(self.timezone)

    def summary(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "timezone": self.timezone,
            "entities": list(self.entities),
            "output_dir": str(self.output_dir),
            "log": str(self.log_path),
            "source": self.source,
        }


@dataclass(frozen=True)
class BriefRun:
    as_of: datetime
    output: Path
    log_path: Path
    entities: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": _iso_z(self.as_of),
            "output": str(self.output),
            "log": str(self.log_path),
            "entities": list(self.entities),
        }


def _resolve_zone(name: str) -> tzinfo:
    fixed = _FIXED_ZONE_RE.match(name)
    if fixed is not None:
        delta = timedelta(hours=int(fixed.group("hour")), minutes=int(fixed.group("minute")))
        if fixed.group("sign") == "-":
            delta = -delta
        return timezone(delta)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise BriefScheduleError(f"unknown brief.timezone {name!r}: {exc}") from exc


def _iso_z(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_brief_schedule(path: Optional[Path] = None) -> BriefSchedule:
    """Parse and validate a schedule file; never defaults the zone or the time."""

    schedule_path = Path(path) if path is not None else DEFAULT_SCHEDULE_PATH
    origin = str(schedule_path)
    if not schedule_path.exists():
        raise BriefScheduleError(f"schedule file not found: {origin}")
    if tomllib is None:  # pragma: no cover - only on minimal Python builds
        raise BriefScheduleError("TOML schedule requires Python 3.11+ or the 'tomli' package")
    with schedule_path.open("rb") as handle:
        try:
            payload = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise BriefScheduleError(f"{origin}: invalid TOML: {exc}") from exc

    section = payload.get("brief")
    if not isinstance(section, dict):
        raise BriefScheduleError(f"{origin}: missing [brief] table")
    unknown = set(section) - _SCHEDULE_KEYS
    if unknown:
        raise BriefScheduleError(
            f"{origin}: [brief] has unknown key(s) {', '.join(sorted(unknown))}"
        )
    for required in ("at", "timezone", "entities", "output_dir", "log"):
        if required not in section:
            raise BriefScheduleError(f"{origin}: [brief] is missing {required!r}")

    entities = section["entities"]
    if not isinstance(entities, list):
        raise BriefScheduleError(f"{origin}: brief.entities must be an array")
    output_dir = str(section["output_dir"])
    log_path = str(section["log"])
    for field, raw in (("output_dir", output_dir), ("log", log_path)):
        if not raw.strip():
            raise BriefScheduleError(f"{origin}: brief.{field} must not be empty")
    if Path(output_dir).exists() and not Path(output_dir).is_dir():
        raise BriefScheduleError(
            f"{origin}: brief.output_dir must be a directory, not a file"
        )
    if Path(log_path).is_dir():
        raise BriefScheduleError(f"{origin}: brief.log must be a file, not a directory")
    return BriefSchedule(
        at=str(section["at"]),
        timezone=str(section["timezone"]),
        entities=tuple(str(entity) for entity in entities),
        output_dir=Path(output_dir),
        log_path=Path(log_path),
        source=origin,
    )


def next_run(schedule: BriefSchedule, *, now: datetime) -> datetime:
    """The next UTC instant at which the local wall clock reaches the schedule."""

    _require_aware(now, "now")
    clock = now.astimezone(timezone.utc)
    zone = schedule.zone
    local_day = clock.astimezone(zone).date()
    for offset in range(0, 3):
        candidate = datetime.combine(
            local_day + timedelta(days=offset), schedule.local_time, tzinfo=zone
        )
        if candidate.astimezone(timezone.utc) > clock:
            return candidate.astimezone(timezone.utc)
    raise BriefScheduleError("could not resolve the next brief run")  # pragma: no cover


def _require_aware(stamp: datetime, label: str) -> None:
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise BriefScheduleError(f"{label} must be timezone-aware")


def _short_error(exc: BaseException) -> str:
    text = redact(" ".join(str(exc).split())) or exc.__class__.__name__
    return text[:ERROR_MAX_CHARS]


def _append_log(path: Path, line: str, max_lines: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    if max_lines < 1:
        raise BriefScheduleError("max_log_lines must be at least 1")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) <= max_lines:
        return
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _default_renderer(store: JanusStore) -> Render:
    from ..mcp.service import JanusService

    service = JanusService(store)

    def render(entity_id: str, as_of: datetime) -> dict[str, Any]:
        return service.brief(entity_id, as_of)

    return render


def _write_output(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def run_scheduled_brief(
    store: JanusStore,
    *,
    schedule: BriefSchedule,
    now: Optional[datetime] = None,
    render: Optional[Render] = None,
    max_log_lines: int = RUN_LOG_MAX_LINES,
) -> BriefRun:
    """Render every configured entity once and append exactly one run-log line."""

    as_of = now if now is not None else datetime.now(timezone.utc)
    _require_aware(as_of, "now")
    stamp = as_of.astimezone(timezone.utc)
    entities = tuple(sorted(schedule.entities))
    output = schedule.output_dir / f"brief-{stamp.strftime('%Y%m%dT%H%M%SZ')}.json"
    draw = render if render is not None else _default_renderer(store)

    try:
        results = [
            {"entity_id": entity_id, "brief": draw(entity_id, stamp)} for entity_id in entities
        ]
        payload = {
            "as_of": _iso_z(stamp),
            "briefs": results,
            "schedule": schedule.summary(),
        }
        _write_output(output, payload)
    except Exception as exc:
        error = _short_error(exc)
        _append_log(
            schedule.log_path,
            json.dumps(
                {"at": _iso_z(stamp), "status": "failed", "error": error},
                sort_keys=True,
            ),
            max_log_lines,
        )
        log_event(
            "brief_run",
            at=_iso_z(stamp),
            status="failed",
            error=error,
            schedule=schedule.source,
        )
        raise BriefRunError(f"brief run failed: {error}") from exc

    line = json.dumps(
        {"at": _iso_z(stamp), "status": "ok", "output": str(output)},
        sort_keys=True,
    )
    _append_log(schedule.log_path, line, max_log_lines)
    log_event(
        "brief_run",
        at=_iso_z(stamp),
        status="ok",
        output=str(output),
        entities=len(entities),
        schedule=schedule.source,
    )
    return BriefRun(as_of=stamp, output=output, log_path=schedule.log_path, entities=entities)
