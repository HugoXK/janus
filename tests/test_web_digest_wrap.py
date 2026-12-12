"""The features digest must wrap, not widen the page (#861).

A panel's `features_hash` is 64 hex characters with no break opportunity, and
the console prints it in full as provenance. At the 10.5px mono used by the
meta and caption rows, `features ` plus the digest measures ~461px; below the
~520px breakpoint the sheet is narrower than that, and without
`overflow-wrap` the token forced horizontal page scroll.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "core/janus/web/app.js").read_text(encoding="utf-8")
CSS = (ROOT / "core/janus/web/app.css").read_text(encoding="utf-8")


def test_digest_class_wraps_anywhere() -> None:
    assert ".digest { overflow-wrap: anywhere; }" in CSS


def test_every_digest_render_site_is_marked() -> None:
    # The panel header, the chart caption and the sector rotation caption.
    assert APP.count('class: "digest"') == 3
    assert 'el("strong", { class: "digest", text: String(payload.features_hash' in APP
    assert 'el("code", { class: "digest", text: String(payload.features_hash' in APP
    assert 'el("span", { class: "digest", text: t(`features ${String(sector.features_hash' in APP


def test_the_digest_stays_exact_and_has_no_inline_style() -> None:
    # Wrapping is a style concern; the value itself is never shortened here.
    assert 'String(payload.features_hash || "—")' in APP
    assert 'String(sector.features_hash || "—")' in APP
    assert 'style="' not in APP
