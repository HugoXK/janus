"""The scheduled calibration-drift check (#434).

``janus briefs run --job drift-check`` turns the dashboard's drift block into a
scheduled document, so a model that has drifted for a week is visible without a
human opening the dashboard. The statistic is the module's: this job passes the
configured knobs to ``JanusService.calibration_drift`` and reuses its
``by_horizon``/``by_regime`` blocks unchanged — no Brier score, delta or
threshold is recomputed here.

A breach is a rendered state, not a failed run: ``status: "drift"`` when any
cohort carries it, and the run still exits 0. ``insufficient_sample`` cohorts
are reported and never turn the run into a failure, matching
``build_dashboard_drift``'s contract.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..mcp.service import JanusService
from ..memory.store import JanusStore
from .schedule import _iso_z

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .schedule import BriefSchedule

JOB = "drift-check"


def build_drift_document(
    store: JanusStore, schedule: "BriefSchedule", *, as_of: datetime
) -> dict[str, Any]:
    """Build the document for one run; ``as_of`` is required, never the clock."""

    payload = JanusService(store).calibration_drift(
        as_of,
        window_days=schedule.drift_window_days,
        baseline_days=schedule.drift_baseline_days,
        min_samples=schedule.drift_min_samples,
        thresholds={"brier": schedule.drift_threshold},
    )
    by_horizon = payload["by_horizon"]
    by_regime = payload["by_regime"]
    panels = list(by_horizon.values()) + list(by_regime.values())
    status = "drift" if any(panel["status"] == "drift" for panel in panels) else "ok"

    return {
        "as_of": _iso_z(as_of),
        "job": JOB,
        "knobs": {
            "window_days": schedule.drift_window_days,
            "baseline_days": schedule.drift_baseline_days,
            "min_samples": schedule.drift_min_samples,
            "thresholds": dict(sorted(payload["thresholds"].items())),
        },
        "status": status,
        "by_horizon": by_horizon,
        "by_regime": by_regime,
        # The module's own sample counts: the points the two windows judged and
        # the rows it skipped, never a recount by this job.
        "counts": {
            "points": int(payload["recent_samples"]) + int(payload["baseline_samples"]),
            "skipped": int(payload["skipped_non_probabilistic"]),
        },
    }
