"""The entity page's cited offline read-out (#847).

There is no browser in the Python suite, so this module pins the source-level
decisions: the entity page fetches ``/api/narrate`` beside the snapshot and
brief, a failed read is dropped, and the read-out card renders the cited
template sentences with the coverage and provider name.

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


def test_entity_page_loads_and_renders_the_cited_readout() -> None:
    load = _function("loadEntity")
    assert "/api/narrate?entity_id=" in load
    assert ".catch(() => null)" in load

    body = _function("entityNarrationCard")
    assert "citations" in body
    assert "narration.coverage" in body
    # The card prints the value the route computed; a literal here is what let
    # a constant reach the screen with every test green.
    assert "coverage.toFixed(2)" in body
    assert "narration.provider" in body
    assert "[source=" in body  # the displayed prose drops the duplicate bracket

    render = _function("renderEntity")
    assert "entityNarrationCard(data.narration)" in render
