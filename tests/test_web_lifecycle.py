"""The belief page must show the lifecycle log the store already keeps (#869).

``janus thesis transition`` appends a cited, digest-linked record and updates
the thesis row. The console used to draw only the row's status tag, so a
``weakened`` belief could not say why or when it changed. These tests pin both
the read-only route and the card that consumes it, including the honest
no-log state.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from janus.memory.models import Observation, ObservationKind, Thesis
from janus.memory.store import JanusStore
from janus.server import make_server
from janus.thesis.lifecycle import ThesisLifecycle

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_JS = REPO_ROOT / "core" / "janus" / "web" / "app.js"
APP_CSS = REPO_ROOT / "core" / "janus" / "web" / "app.css"

THESIS_AS_OF = datetime(2026, 1, 1, tzinfo=timezone.utc)
TRANSITION_AS_OF = datetime(2026, 1, 20, tzinfo=timezone.utc)


def _seed(store: JanusStore) -> Thesis:
    thesis = Thesis(
        id="thesis-acme-1",
        entity_id="ACME",
        horizon="3m",
        statement="ACME margins keep widening",
        falsifiers=["gross margin below 40%"],
        created_at=THESIS_AS_OF,
        as_of=THESIS_AS_OF,
    )
    store.insert_thesis(thesis)
    store.insert_observation(
        Observation(
            id="obs-guidance",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=TRANSITION_AS_OF,
            observed_at=TRANSITION_AS_OF,
            value={"headline": "ACME cuts guidance"},
            raw_hash="hash-guidance",
        )
    )
    return thesis


def _serve(store: JanusStore):
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}"


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode())


def test_the_route_returns_the_cited_transition(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    store = JanusStore(":memory:")
    _seed(store)
    ThesisLifecycle(store, root=tmp_path / "lifecycle").transition(
        "thesis-acme-1",
        status="weakened",
        reason="guidance cut",
        evidence=["obs-guidance"],
        as_of=TRANSITION_AS_OF,
        transition_id="t1",
    )
    server, thread, base = _serve(store)
    try:
        payload = _get(
            f"{base}/api/thesis-status?thesis_id=thesis-acme-1"
            f"&as_of={urllib.parse.quote(TRANSITION_AS_OF.isoformat())}"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert payload["status"] == "weakened"
    assert payload["since"] == TRANSITION_AS_OF.isoformat()
    assert len(payload["history"]) == 1
    item = payload["history"][0]
    assert item["from_status"] == "active"
    assert item["status"] == "weakened"
    assert item["reason"] == "guidance cut"
    assert [ref["observation_id"] for ref in item["evidence"]] == ["obs-guidance"]
    assert len(payload["head_digest"]) == 64


def test_the_route_hides_a_transition_after_the_cut(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    store = JanusStore(":memory:")
    _seed(store)
    ThesisLifecycle(store, root=tmp_path / "lifecycle").transition(
        "thesis-acme-1",
        status="weakened",
        reason="guidance cut",
        evidence=["obs-guidance"],
        as_of=TRANSITION_AS_OF,
        transition_id="t1",
    )
    server, thread, base = _serve(store)
    try:
        early = _get(
            f"{base}/api/thesis-status?thesis_id=thesis-acme-1"
            "&as_of=2026-01-10T00:00:00%2B00:00"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # The row says weakened today, but a reader at Jan 10 must see active.
    assert early["status"] == "active"
    assert early["history"] == []
    assert early["since"] == THESIS_AS_OF.isoformat()


def test_a_belief_without_a_log_reports_the_row_status(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    store = JanusStore(":memory:")
    _seed(store)
    server, thread, base = _serve(store)
    try:
        payload = _get(
            f"{base}/api/thesis-status?thesis_id=thesis-acme-1"
            f"&as_of={urllib.parse.quote(TRANSITION_AS_OF.isoformat())}"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert payload["status"] == "active"
    assert payload["history"] == []
    assert payload["head_digest"] == ""
    # The row's creation instant, not a fabricated change date.
    assert payload["since"] == THESIS_AS_OF.isoformat()


def test_a_naive_cut_is_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    store = JanusStore(":memory:")
    _seed(store)
    server, thread, base = _serve(store)
    try:
        with pytest.raises(urllib.error.HTTPError) as caught:
            _get(
                f"{base}/api/thesis-status?thesis_id=thesis-acme-1"
                "&as_of=2026-01-10T00:00:00"
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    # A naive stamp would silently answer a different question (#593 AC4).
    assert caught.value.code == 400


def _function(name: str) -> str:
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index(f"function {name}(")
    # Default parameters carry their own braces, so find the end of the
    # parameter list first; the body opens at the next brace.
    depth = 0
    for index in range(start, len(source)):
        if source[index] == "(":
            depth += 1
        elif source[index] == ")":
            depth -= 1
            if depth == 0:
                brace = source.index("{", index)
                break
    else:
        raise AssertionError(f"unterminated {name}()")
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unterminated {name}()")


def test_the_belief_page_reads_the_status_route_at_the_same_cut() -> None:
    loader = _function("loadThesis")

    assert "/api/thesis-status" in loader
    assert "thesis_id=" in loader
    assert "as_of=" in loader
    assert "renderThesis(theses, forecasts, lifecycle)" in loader


def test_the_card_draws_the_status_from_the_report_at_the_cut() -> None:
    card = _function("lifecycleCard")

    assert "const shownStatus = report?.status || thesis.status;" in card
    assert "dataset: { status: shownStatus }, text: statusLabel(shownStatus)" in card
    # The row is only the fallback when the lifecycle log is unreadable.
    assert "dataset: { status: thesis.status }" not in card
    assert "statusLabel(thesis.status)" not in card
    assert "comes from the lifecycle report at this cut" in card


def test_the_card_names_reason_evidence_and_the_no_log_state() -> None:
    card = _function("lifecycleCard")

    assert "history].reverse()" in card
    assert "item.reason" in card
    assert "ref.observation_id" in card
    assert "ref.source" in card
    assert "ref.published_at" in card
    assert "No transition is recorded" in card
    assert "could not be read" in card
    # A chain digest is shown only when the log actually has one.
    assert "report.head_digest" in card

    thesis = _function("renderThesis")
    assert "rail.append(lifecycleCard(lifecycle, thesis))" in thesis

    css = APP_CSS.read_text(encoding="utf-8")
    assert ".lifecycle-list {" in css
    assert ".lifecycle-evidence code {" in css
    assert ".lifecycle-evidence-meta {" in css
