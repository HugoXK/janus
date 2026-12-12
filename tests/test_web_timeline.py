"""The entity history at the read ceiling (#851).

There is no browser in the Python suite, so this module pins the source-level
decisions: the page derives its slice from the snapshot, labels a truncated
history as a slice of the stored record, and renders 40 timeline items at a
time with a control that appends the already-fetched remainder.

Rebased onto ``main`` with ``#837`` killed; this file is the re-homed test home
for this PR rather than ``tests/test_web_first_run.py``.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "core" / "janus" / "web" / "app.js").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = APP.index(f"function {name}")
    end = APP.index("\n}\n", start)
    return APP[start:end]


def test_entity_history_labels_and_windows_a_truncated_read() -> None:
    body = _function("renderEntity")

    # The read ceiling returns the newest rows, not the whole record. The page
    # must say which slice it drew and offer the fetched remainder in pages.
    assert "const readCount =" in body and "const totalCount =" in body
    assert "const truncated =" in body
    assert "newest ${readCount} of ${totalCount}" in body
    assert "outside the read ceiling" in body
    assert "读取上限" in body
    assert "items.slice(0, state.timelineLimit)" in body
    assert "state.timelineLimit += TIMELINE_PAGE" in body
    assert "Showing all ${items.length} fetched items." in body
    assert "已展示取回的全部 ${items.length} 条。" in body
    assert "TIMELINE_PAGE = 40" in APP
    # Switching entity, cut or filter starts a fresh window.
    assert "state.timelineLimit = TIMELINE_PAGE" in _function("openEntity")
    assert "state.timelineLimit = TIMELINE_PAGE" in _function("loadEntity")
