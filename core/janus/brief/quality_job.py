"""The scheduled quality report (#433).

``janus briefs run --job quality-report`` answers "is each source still good?"
on the schedule instead of only to whoever opens the dashboard. The checks are
``check_observations``'s; this module filters at the as-of boundary, groups the
answer per source and writes one deterministic document. It defines no quality
check and does not touch the brief's own P0 gate.

Every read is bounded by ``as_of`` in SQL: the entity list comes from a
``published_at <= as_of`` query and each entity's rows come from
``query_observations_as_of``, which applies the same cut (and the validity
window). A row published after the run instant therefore never reaches the
checks, and the document is a function of the store at that instant.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..data.quality import QualityReport, check_observations
from ..memory.models import Observation
from ..memory.store import JanusStore
from .schedule import _iso_z

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .schedule import BriefSchedule

JOB = "quality-report"


def _entities_as_of(store: JanusStore, as_of: datetime) -> list[str]:
    """The entities with at least one row published at or before the run instant."""

    rows = store.connection.execute(
        "SELECT DISTINCT entity_id FROM observation WHERE published_at <= ? "
        "ORDER BY entity_id",
        (as_of.isoformat(),),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _issues_for(report: QualityReport) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for issue in report.issues:
        grouped.setdefault(issue.source, []).append(
            {
                "code": issue.code,
                "severity": issue.severity,
                "message": issue.message,
                "observation_id": issue.observation_id,
                "entity_id": issue.entity_id,
            }
        )
    return grouped


def _sources(
    observations: list[Observation], report: QualityReport
) -> list[dict[str, Any]]:
    """One entry per source, sorted by source id; each entry's issues by code/id."""

    checked: dict[str, int] = {}
    for observation in observations:
        checked[observation.source] = checked.get(observation.source, 0) + 1
    issues = _issues_for(report)
    entries: list[dict[str, Any]] = []
    for source in sorted(set(checked) | set(issues)):
        ordered = sorted(
            issues.get(source, []),
            key=lambda issue: (str(issue["code"]), str(issue["observation_id"])),
        )
        errors = sum(1 for issue in ordered if issue["severity"] == "error")
        warnings = sum(1 for issue in ordered if issue["severity"] == "warning")
        entries.append(
            {
                "source": source,
                "checked": checked.get(source, 0),
                "errors": errors,
                "warnings": warnings,
                "status": "error" if errors else "ok",
                "issues": ordered,
            }
        )
    return entries


def build_quality_document(
    store: JanusStore, schedule: "BriefSchedule", *, as_of: datetime
) -> dict[str, Any]:
    """Build the document for one run; ``as_of`` is required, never the clock."""

    observations: list[Observation] = []
    for entity_id in _entities_as_of(store, as_of):
        observations.extend(store.query_observations_as_of(entity_id, as_of))
    report = check_observations(observations, as_of=as_of)

    document: dict[str, Any] = {
        "as_of": _iso_z(as_of),
        "job": JOB,
        "sources": _sources(observations, report),
        "schedule": schedule.summary(),
    }
    if not observations:
        document["insufficient"] = (
            f"no observation is stored at or before {_iso_z(as_of)}"
        )
    return document
