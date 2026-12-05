"""Point-in-time reads over stored macro releases and their vintages (#113).

`core/janus/data/fred.py` already stores one observation per ALFRED vintage: the
vintage date is the observation's ``published_at``, so several values for one
(series, period) coexist, told apart by when they were published. Nothing turned
those rows into "what was known on date X" or "how this number was revised";
this module is that read surface. It stores nothing and ingests nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from ..memory.models import Observation, ObservationKind, as_of_stamp
from ..memory.store import JanusStore

#: How many decimals a revision delta keeps. Two vintages of the same number are
#: usually one decimal apart, and binary floats render 1.2 - 1.0 as
#: ``0.19999999999999996``; rounding here keeps ``+0.2`` exact for a reader while
#: leaving a genuinely small revision (1e-4) visible.
REVISION_DECIMALS = 12

INSUFFICIENT_PREFIX = "insufficient data — "
FIRST_VINTAGE = "—"


class MacroInputError(ValueError):
    """Invalid caller input; the CLI turns it into exit 2."""


def parse_release_date(text: str, *, label: str) -> date:
    """Parse one ``YYYY-MM-DD`` argument.

    Date parsing for this surface lives here rather than in ``cli.py``: that
    module keeps a single timestamp-parsing call site on purpose
    (``test_timestamp_parsing_happens_in_one_place``), and a second one is how the
    naive-coercion divergence came back before.
    """

    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise MacroInputError(f"{label} must be YYYY-MM-DD ({exc})") from exc


def _utc_date(stamp: datetime) -> date:
    return stamp.astimezone(timezone.utc).date()


def _numeric(payload: Mapping[str, Any]) -> Optional[float]:
    raw = payload.get("value")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _period(observation: Observation) -> Optional[date]:
    """The period a value describes: the row's own date, else ``valid_from``."""

    raw = observation.value.get("date")
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    if observation.valid_from is not None:
        return _utc_date(observation.valid_from)
    return None


def _release_date(observation: Observation) -> date:
    """When the world could know this value: the vintage's publication date."""

    return _utc_date(observation.published_at)


@dataclass(frozen=True)
class MacroRelease:
    series_id: str
    release_date: date
    period: Optional[date]
    value: float
    observation_id: str
    unit: Optional[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "series_id": self.series_id,
            "release_date": self.release_date.isoformat(),
            "period": None if self.period is None else self.period.isoformat(),
            "value": self.value,
            "observation_id": self.observation_id,
            "unit": self.unit,
        }


@dataclass(frozen=True)
class VintagePoint:
    series_id: str
    period: Optional[date]
    published_at: datetime
    value: float
    revision: Optional[float]
    observation_id: str

    def render_revision(self) -> str:
        if self.revision is None:
            return FIRST_VINTAGE
        return f"{self.revision:+g}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "series_id": self.series_id,
            "period": None if self.period is None else self.period.isoformat(),
            "published_at": self.published_at.astimezone(timezone.utc).isoformat(),
            "value": self.value,
            "revision": self.revision,
            "observation_id": self.observation_id,
        }


@dataclass(frozen=True)
class MacroCalendar:
    rows: tuple[MacroRelease, ...]
    gaps: tuple[str, ...]

    def to_dict(self) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = [row.to_dict() for row in self.rows]
        payload.extend({"insufficient_data": gap} for gap in self.gaps)
        return payload


def load_macro_observations(
    store: JanusStore,
    *,
    as_of: datetime,
    series_id: Optional[str] = None,
    mode: str = "published",
) -> list[Observation]:
    """Read stored macro rows known at ``as_of``, optionally for one series.

    ``mode="published"`` filters ``published_at`` (the vintage date): what the
    world could have known, so a revision published after the clock never enters
    the answer. ``mode="observed"`` filters ``observed_at``: what this system had
    actually ingested, which is a different question for a backfilled ``fred``
    pull, because that row's ``published_at`` sits in the past while its
    ``observed_at`` is the ingest time. Both modes respect the validity window the
    same way the store's own as-of query does, and ``published`` stays the default
    so no existing answer moves. Unlike a point-in-time query for one entity, the
    calendar needs every macro series, so this reads by ``kind``.
    """

    if mode not in {"published", "observed"}:
        raise MacroInputError("mode must be 'published' or 'observed'")
    time_column = "published_at" if mode == "published" else "observed_at"
    stamp = as_of_stamp(as_of)
    sql = f"""
        SELECT * FROM observation
        WHERE kind = ?
          AND {time_column} <= ?
          AND (valid_from IS NULL OR valid_from <= ?)
          AND (valid_to IS NULL OR valid_to > ?)
    """  # noqa: S608  # time_column is one of two schema columns, chosen by mode
    params: list[object] = [ObservationKind.macro.value, stamp, stamp, stamp]
    if series_id is not None:
        sql += " AND entity_id = ?"
        params.append(series_id)
    sql += f" ORDER BY {time_column} ASC, entity_id ASC, id ASC"
    rows = store.connection.execute(sql, params).fetchall()
    return [JanusStore._row_to_observation(row) for row in rows]


def macro_calendar(
    observations: Iterable[Observation],
    *,
    start: date,
    end: date,
    series: Iterable[str] = (),
) -> MacroCalendar:
    """Rows for releases in ``[start, end]``, plus one line per missing series.

    Row order is ``(release_date, series_id, published_at, observation_id)``, so
    the rendering is a function of the stored rows and not of query order. A
    series the caller names but that has no release in the range is reported as
    an explicit ``insufficient data`` line instead of disappearing: asking about
    a series and getting silence is the failure this card exists to remove.
    """

    rows: list[MacroRelease] = []
    for observation in observations:
        if observation.kind is not ObservationKind.macro:
            continue
        release_date = _release_date(observation)
        if not start <= release_date <= end:
            continue
        value = _numeric(observation.value)
        if value is None:
            continue
        series_id = str(observation.value.get("series_id") or observation.entity_id)
        rows.append(
            MacroRelease(
                series_id=series_id,
                release_date=release_date,
                period=_period(observation),
                value=value,
                observation_id=observation.id,
                unit=observation.unit,
            )
        )
    rows.sort(key=lambda row: (row.release_date, row.series_id, row.observation_id))

    present = {row.series_id for row in rows}
    gaps: list[str] = []
    if not rows:
        gaps.append(f"{INSUFFICIENT_PREFIX}no observations between {start} and {end}")
    for name in sorted({str(item) for item in series}):
        if name in present:
            continue
        when = f"on {start}" if start == end else f"between {start} and {end}"
        gaps.append(f"{INSUFFICIENT_PREFIX}no observation for {name} {when}")
    return MacroCalendar(rows=tuple(rows), gaps=tuple(gaps))


def macro_vintages(
    observations: Iterable[Observation],
    *,
    series_id: str,
    period: date,
) -> tuple[VintagePoint, ...]:
    """One row per stored vintage of ``(series_id, period)``, in ``published_at`` order.

    A revision is the delta against the previous vintage of the same series **and
    period** — the number a point-in-time reader needs in order to see that the
    value it is looking at was revised, rather than trusting the latest one. The
    first vintage carries no delta.

    The chain identity is therefore ``(series_id, period)`` and ``period`` is
    required, not optional: one ALFRED pull writes a row per reference period at
    the same ``published_at``, so a chain keyed on the series alone reports the
    month-over-month change as a revision and picks ``value_in_force`` by content
    hash. Naming the period is the whole safety property of this read.
    """

    points: list[tuple[Observation, float]] = []
    for observation in observations:
        if observation.kind is not ObservationKind.macro:
            continue
        if observation.entity_id != series_id:
            continue
        if _period(observation) != period:
            continue
        value = _numeric(observation.value)
        if value is None:
            continue
        points.append((observation, value))
    points.sort(key=lambda item: (item[0].published_at, item[0].id))

    result: list[VintagePoint] = []
    previous: Optional[float] = None
    for observation, value in points:
        revision = None if previous is None else round(value - previous, REVISION_DECIMALS)
        result.append(
            VintagePoint(
                series_id=series_id,
                period=_period(observation),
                published_at=observation.published_at.astimezone(timezone.utc),
                value=value,
                revision=revision,
                observation_id=observation.id,
            )
        )
        previous = value
    return tuple(result)
