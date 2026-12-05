"""`janus provenance --as-of`: evidence the world could not have cited yet (#524).

An observation can carry a `published_at` after the article's cut — a capture
bug, a backfill, a cached page. Citing it makes the piece look sourced when it
was not, so the tracer refuses it instead of printing a citation.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.provenance import ProvenanceError, ProvenanceTracer
from janus.memory.store import JanusStore

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter
    splits ``--as-of`` into three styled spans, so a raw substring test fails on
    output that is correct."""

    return _ANSI.sub("", text)

runner = CliRunner()
T = datetime(2026, 3, 1, tzinfo=timezone.utc)


def _observation(store: JanusStore, oid: str, published_at: datetime) -> None:
    store.insert_observation(
        Observation(
            id=oid,
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=published_at,
            value={"headline": oid},
            raw_hash=f"hash-{oid}",
            raw_uri=f"https://example.com/{oid}",
        )
    )


def _seed(db: Path) -> None:
    store = JanusStore(str(db))
    _observation(store, "visible", T - timedelta(days=1))
    _observation(store, "boundary", T)
    _observation(store, "future", T + timedelta(days=1))
    store.close()


def test_future_evidence_is_refused_with_both_stamps(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    result = runner.invoke(
        app, ["provenance", "future", "--db", str(db), "--as-of", T.isoformat()]
    )

    assert result.exit_code == 1
    assert "published at" in result.stderr
    assert "after" in result.stderr
    assert (T + timedelta(days=1)).isoformat() in result.stderr
    assert T.isoformat() in result.stderr
    assert "example.com/future" not in result.stdout


def test_the_boundary_instant_is_visible(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    result = runner.invoke(
        app, ["provenance", "boundary", "--db", str(db), "--as-of", T.isoformat()]
    )

    assert result.exit_code == 0, result.output
    assert "example.com/boundary" in result.stdout


def test_trace_hides_and_require_explains(tmp_path: Path) -> None:
    store = JanusStore(str(tmp_path / "janus.db"))
    _observation(store, "future", T + timedelta(days=1))
    tracer = ProvenanceTracer(store)

    assert tracer.trace("future", as_of=T) is None
    assert tracer.trace("future") is not None
    with pytest.raises(ProvenanceError) as excinfo:
        tracer.require("future", as_of=T)
    assert "was published at" in str(excinfo.value)
    assert "--as-of cut" in str(excinfo.value)


def test_without_the_flag_the_citation_is_todays(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    result = runner.invoke(app, ["provenance", "visible", "--db", str(db)])

    assert result.exit_code == 0, result.output
    tracer = ProvenanceTracer(JanusStore(str(db)))
    assert result.stdout.strip() == tracer.require("visible").citation

    missing = runner.invoke(app, ["provenance", "missing", "--db", str(db)])
    assert missing.exit_code == 1
    # `ProvenanceError` is a KeyError, so the CLI prints it with its quotes —
    # unchanged today's wording, which the existing provenance test pins.
    assert "observation not found: missing" in _plain(missing.stderr)


def test_the_json_payload_is_unchanged_and_deterministic(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)
    args = ["provenance", "visible", "--db", str(db), "--as-of", T.isoformat()]

    first = runner.invoke(app, args + ["--json"])
    second = runner.invoke(app, args + ["--json"])

    assert first.exit_code == 0, first.output
    assert first.stdout == second.stdout
    assert set(json.loads(first.stdout)) == {"observation", "citation"}


def test_the_catalog_applies_the_cut_before_the_limit(tmp_path: Path) -> None:
    store = JanusStore(str(tmp_path / "janus.db"))
    _observation(store, "old", T - timedelta(days=3))
    _observation(store, "mid", T - timedelta(days=1))
    _observation(store, "new", T + timedelta(days=1))
    tracer = ProvenanceTracer(store)

    cut = tracer.catalog(limit=2, as_of=T)
    assert [item.observation.id for item in cut] == ["mid", "old"]

    everything = tracer.catalog(limit=2)
    assert [item.observation.id for item in everything] == ["new", "mid"]


def test_a_naive_stamp_is_a_usage_error(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    result = runner.invoke(
        app, ["provenance", "visible", "--db", str(db), "--as-of", "2026-03-01T00:00"]
    )

    assert result.exit_code == 2
    assert "--as-of" in _plain(result.stderr), repr(result.stderr)
