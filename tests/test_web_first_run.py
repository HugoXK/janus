"""The desk must not draw a contract fixture before the reader asks for one (#836).

There is no browser in the Python suite, so this module pins the two source-level
decisions that made the first run look like a demo: the live panel read never
falls through to ``?fixture=1``, and the desk's sample mode is an explicit
state that only the preview control sets.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "core" / "janus" / "web" / "app.js").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = APP.index(f"function {name}")
    end = APP.index("\n}\n", start)
    return APP[start:end]


def test_live_panel_read_never_falls_back_to_a_fixture() -> None:
    body = _function("readPanelAt")
    live = body.index("/api/panels/${id}?${asOfParam(asOf)}")

    assert "fixture=1" not in body[live:], (
        "readPanelAt asked for a fixture after the live read; the desk must "
        "show an empty state instead"
    )
    assert body.index("if (sample)") < body.index("fixture=1")


def test_overview_sample_is_explicit_state() -> None:
    assert "overviewSample: false" in APP
    load = _function("loadOverview")
    assert "sample: state.overviewSample" in load
    assert "Preview sample payload" in APP
    assert "Hide sample preview" in APP


def test_sample_banner_survives_the_no_fallback_change() -> None:
    assert "Sample market data." in APP
    assert "示例市场数据。" in APP
    assert "contract fixture" in APP


def test_setup_card_offers_the_newest_visible_cut() -> None:
    body = _function("overviewSetupCard")

    # The refusals the card exists to prevent are "no rows" and "insufficient
    # history"; suggesting the same pre-history cut would reproduce the second.
    assert "last_published_at" in body
    assert "--as-of ${materializeAt}" in body
