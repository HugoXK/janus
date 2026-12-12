"""The cited read-out as structured UI (#855).

There is no browser in the Python suite, so this module pins the source-level
decisions: a known fact's `values` block draws the market-state, breadth,
change and thesis rows, an unknown shape falls back to the cited prose, and
every block keeps its citation chips.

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


def test_readout_renders_known_values_as_ui_and_falls_back_to_prose() -> None:
    card = _function("entityNarrationCard")
    assert "readoutBlock(item.values, item)" in card
    assert "readoutSectionLabel(section)" in card
    assert "citations.map" in card

    regime = _function("readoutRegime")
    assert "regime-badge" in regime
    assert "values.volatility" in regime
    assert "values.trend" in regime
    assert "values.breadth" in regime
    assert "values.benchmark" in regime
    assert "values.trend_window" in regime

    breadth = _function("readoutBreadth")
    assert "progress" in breadth
    assert "values.covered" in breadth
    assert "values.above" in breadth
    assert "values.missing" in breadth

    change = _function("readoutChange")
    assert "values.entity_id" in change
    assert "#/entity/" in change
    assert "values.change_pct" in change
    assert "values.kinds" in change

    thesis = _function("readoutThesis")
    assert "values.thesis_id" in thesis
    assert "statusLabel(values.status)" in thesis
    assert "values.horizon" in thesis

    block = _function("readoutBlock")
    for kind in ('"regime"', '"breadth"', '"entity_change"', '"thesis"', '"insufficient"'):
        assert kind in block
    assert "return null" in block

    # The section labels and metric names are bilingual, and the rendered
    # blocks carry no inline styles.
    assert "市场状态" in APP and "波动率" in APP and "高于长期均线" in APP
    assert "关注变化" in APP and "信念提醒" in APP
    for name in ("readoutRegime", "readoutBreadth", "readoutChange", "readoutThesis"):
        assert 'style="' not in _function(name)


def test_every_empty_section_has_a_localized_ui_not_prose() -> None:
    empty = _function("readoutInsufficient")

    # A stable reason is mapped to a localized block, not the English sentence.
    for reason in (
        '"no_open_thesis"',
        '"no_watchlist"',
        '"history_short"',
        '"no_recent"',
    ):
        assert reason in empty
    assert '"readout-empty"' in empty
    assert "readout-empty-title" in empty and "readout-empty-copy" in empty
    assert "#/ledger" in empty  # a belief empty state points at the record
    assert "此时点没有可提醒的信念" in empty
    assert "打开账本 →" in empty
    # Parameters the UI interpolates instead of replaying the server sentence.
    assert "values.observations" in empty
    assert "values.checked" in empty
    assert "values.days" in empty
    assert "values.recorded" in empty  # a closed record is not erased
    assert "已记录信念，但此时点没有有效的" in empty
    assert "item?.as_of" in empty
    assert "as_of:" in empty  # the sentence's cut marker is the fallback
    # An unknown reason is not guessed: the cited sentence is the fallback.
    assert "return null" in empty
    assert 'style="' not in empty


def test_insufficient_values_dispatch_and_keep_the_cut() -> None:
    block = _function("readoutBlock")
    assert "function readoutBlock(values, item = null)" in block
    assert 'values.kind === "insufficient"' in block
    assert "readoutInsufficient(values, item)" in block

    card = _function("entityNarrationCard")
    assert "readoutBlock(item.values, item)" in card


def test_thesis_rows_are_drawn_as_a_belief_not_plain_text() -> None:
    thesis = _function("readoutThesis")
    assert "readout-thesis" in thesis
    assert '"#/thesis/"' not in thesis  # the real href is built with encodeURIComponent
    assert "#/thesis/${encodeURIComponent(values.thesis_id)}" in thesis
    assert "statusLabel(values.status)" in thesis
    assert "readout-falsifier" in thesis  # the belief says what would change it
    assert "values.falsifier" in thesis
    assert "displayDate(values.created_at)" in thesis
    assert "readout-probs" in thesis  # the recorded probabilities travel with it
    assert "values.probabilities" in thesis
    assert "values.probabilities_total" in thesis
    assert "toFixed(2)" in thesis
