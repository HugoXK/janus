"""The desk must surface alerting beliefs, not only the newest five (#867).

``/api/theses`` returns every visible belief with its status, but the desk drew
one recency list. A belief the ledger marked ``weakened`` last month never
appeared if four ``active`` beliefs were written yesterday. These tests pin the
filter, the ordering, the honest empty state and the falsifier the alert shows,
without running a browser.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_JS = REPO_ROOT / "core" / "janus" / "web" / "app.js"
APP_CSS = REPO_ROOT / "core" / "janus" / "web" / "app.css"


def _function(name: str) -> str:
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index(f"function {name}(")
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unterminated {name}()")


def test_the_desk_draws_an_alerting_beliefs_card() -> None:
    overview = _function("renderOverview")

    assert 'title: t("Belief alerts", "信念提醒")' in overview
    # Only a recorded status change is an alert; active is the steady state.
    assert 'thesis.status === "weakened" || thesis.status === "strengthened"' in overview
    # Negative evidence first, then newest.
    assert 'status === "weakened" ? 0 : 1' in overview


def test_the_card_counts_alerts_against_the_visible_beliefs() -> None:
    overview = _function("renderOverview")

    assert "alerting of" in overview
    assert "visible" in overview
    assert "weakened first" in overview
    # A desk card is a first read: it draws a bounded slice and says which.
    assert "ALERT_LIMIT" in overview
    assert "alerting.slice(0, ALERT_LIMIT)" in overview
    assert "showing 1–" in overview


def test_the_empty_alert_list_keeps_the_stored_beliefs_visible() -> None:
    overview = _function("renderOverview")

    # A store with beliefs but no alerts says so; it does not claim none exist.
    assert "none is strengthened or weakened" in overview
    assert "No belief is visible at this cut" in overview


def test_an_alert_row_names_what_would_retire_the_belief() -> None:
    row = _function("beliefRow")

    assert "withFalsifier" in row
    assert "thesis.falsifiers[0]" in row
    assert 't("retired if ", "反证条件 ")' in row
    assert "belief-falsifier" in row
    assert "belief-falsifier-more" in row
    css = APP_CSS.read_text(encoding="utf-8")
    assert ".belief-falsifier {" in css
    assert ".belief-falsifier-more {" in css
