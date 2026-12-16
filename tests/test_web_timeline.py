"""The entity history at the read ceiling (#851).

There is no browser in the Python suite, so the source-level checks pin the
window and filter behaviour, while the snapshot test exercises the real query
that makes a truncated history the newest slice rather than the oldest.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "core" / "janus" / "web" / "app.js").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = APP.index(f"function {name}")
    end = APP.index("\n}\n", start)
    return APP[start:end]


def test_a_truncated_snapshot_returns_the_newest_rows_in_chronological_order(
    monkeypatch,
) -> None:
    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "3")
    store = JanusStore(":memory:")
    base = datetime(2026, 4, 1, tzinfo=timezone.utc)
    for index in range(10):
        store.insert_observation(
            Observation(
                id=f"obs-{index:02d}",
                entity_id="ACME",
                kind=ObservationKind.price,
                source="test",
                published_at=base + timedelta(hours=index),
                value={"close": 100 + index},
                raw_hash=f"hash-{index}",
            )
        )

    payload = JanusService(store).snapshot("ACME", base + timedelta(hours=10))

    rows = payload["observations"]
    assert [row["id"] for row in rows] == ["obs-07", "obs-08", "obs-09"]
    assert [row["value"]["close"] for row in rows] == [107, 108, 109]
    assert rows[-1]["value"]["close"] == 109
    assert payload["count"] == 3
    assert payload["truncated"] is True
    assert payload["total_at_as_of"] == 10


def test_entity_history_labels_and_windows_a_truncated_read() -> None:
    body = _function("renderEntity")

    # The page says how much of the record it drew and pages the fetched
    # remainder; the filter buttons show fetched/total when the read is cut.
    assert "const readCount =" in body and "const totalCount =" in body
    assert "const truncated =" in body
    assert "outside the read ceiling" in body
    assert "读取上限" in body
    assert "items.slice(0, state.timelineLimit)" in body
    assert "state.timelineLimit += TIMELINE_PAGE" in body
    assert "Showing all ${items.length} fetched items." in body
    assert "已展示取回的全部 ${items.length} 条。" in body
    assert "TIMELINE_PAGE = 40" in APP
    assert "countLabel(observations.length, totalCount)" in body
    assert "totalCount + theses.length" in body


def test_filter_and_window_reset_on_cut_entity_or_route_change() -> None:
    reset = _function("resetEntityWindow")
    assert "resetEntityWindow()" in _function("openEntity")
    assert "resetEntityWindow()" in _function("applyAsOf")
    assert 'if (state.entityKey !== key) resetEntityWindow();' in _function("loadEntity")
    hashchange = APP[APP.index('window.addEventListener("hashchange"') :]
    assert "resetEntityWindow()" in hashchange[: hashchange.index("});")]

    # Execute the reset extracted from app.js: a cut/entity/route switch must
    # drop a chosen filter and a paged-out window, not just mention them.
    script = (
        "const TIMELINE_PAGE = 40;\n"
        "const state = { entityFilter: 'belief', timelineLimit: 120 };\n"
        f"{reset}\n}}\n"
        "resetEntityWindow();\n"
        "console.log(JSON.stringify(state));\n"
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == {"entityFilter": "all", "timelineLimit": 40}
