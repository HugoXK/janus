from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.analysis.consensus import (
    ConsensusFormatError,
    ConsensusNotFoundError,
    ConsensusStore,
    revision,
    surprise,
)
from janus.cli import app
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _payload(published_at: datetime | None = None, eps: float = 1.20, revenue: float = 100.0) -> dict:
    return {
        "entity_id": "ACME",
        "source": "manual",
        "published_at": (published_at or T0).isoformat(),
        "points": [
            {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": eps},
            {"kind": "estimate", "metric": "revenue", "period": "2026Q1", "value": revenue},
            {
                "kind": "guidance",
                "metric": "eps",
                "period": "2026Q1",
                "low": 1.15,
                "high": 1.25,
            },
        ],
    }


def test_import_is_deterministic_and_idempotent() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = consensus.import_snapshot(_payload())
    second = consensus.import_snapshot(_payload())

    assert [point.id for point in first] == [point.id for point in second]
    assert len(first) == 3
    rows = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert rows == 3


def test_as_of_latest_and_missing_consensus_error() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload(eps=1.10))
    consensus.import_snapshot(_payload(published_at=T0 + timedelta(days=10), eps=1.30))

    latest = consensus.latest("ACME", as_of=T0 + timedelta(days=11), metric="eps", kind="estimate")
    assert len(latest) == 1
    assert latest[0].value == 1.30

    before_any = consensus.latest("ACME", as_of=T0 - timedelta(seconds=1))
    with pytest.raises(ConsensusNotFoundError):
        consensus.require("ACME", as_of=T0 - timedelta(seconds=1))
    assert before_any == []


def test_revision_direction_and_surprise() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload(eps=1.00))
    consensus.import_snapshot(_payload(published_at=T0 + timedelta(days=5), eps=1.20))

    rev = revision(consensus, "ACME", as_of=T0 + timedelta(days=6), metric="eps", period="2026Q1")
    assert rev.direction == "up"
    assert rev.previous == 1.00
    assert rev.current == 1.20
    assert round(rev.change, 6) == 0.20
    assert round(rev.change_pct, 6) == 20.0

    beat = surprise(consensus, "ACME", as_of=T0 + timedelta(days=6), metric="eps", period="2026Q1", actual=1.32)
    assert beat.estimate == 1.20
    assert round(beat.surprise, 6) == 0.12
    assert beat.direction == "beat"


def test_guidance_range_uses_midpoint_and_validates() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload())

    guidance = consensus.latest("ACME", as_of=T0, metric="eps", kind="guidance")
    assert guidance[0].midpoint == pytest.approx(1.20)

    broken = _payload()
    broken["points"] = [{"kind": "guidance", "metric": "eps", "period": "2026Q1", "low": 2.0, "high": 1.0}]
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(broken)


def test_naive_and_unknown_metric_are_explicit_errors() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    naive = _payload()
    naive["published_at"] = "2026-02-01T00:00:00"
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(naive)

    broken = _payload()
    broken["points"] = [{"kind": "estimate", "metric": "ebitda", "period": "2026Q1", "value": 1.0}]
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(broken)


def test_consensus_cli_import_and_show(tmp_path) -> None:
    source = tmp_path / "consensus.json"
    source.write_text(json.dumps(_payload()))
    db = tmp_path / "janus.db"

    imported = runner.invoke(
        app, ["consensus", "import", str(source), "--db", str(db), "--json"]
    )
    assert imported.exit_code == 0, imported.output
    assert len(json.loads(imported.output)) == 3

    shown = runner.invoke(
        app,
        ["consensus", "show", "ACME", "--as-of", T0.isoformat(), "--metric", "eps", "--db", str(db), "--json"],
    )
    assert shown.exit_code == 0, shown.output
    rows = json.loads(shown.output)
    assert {row["kind"] for row in rows} == {"estimate", "guidance"}

    missing = runner.invoke(
        app,
        ["consensus", "show", "ACME", "--as-of", "2026-01-01T00:00:00+00:00", "--db", str(db)],
    )
    assert missing.exit_code == 1
    assert "no consensus" in missing.output.lower()


def test_consensus_cli_revision_and_surprise(tmp_path) -> None:
    db = tmp_path / "janus.db"
    runner.invoke(
        app, ["consensus", "import", str(_write(tmp_path, "a.json", _payload(eps=1.00))), "--db", str(db)]
    )
    runner.invoke(
        app,
        [
            "consensus",
            "import",
            str(_write(tmp_path, "b.json", _payload(published_at=T0 + timedelta(days=5), eps=1.20))),
            "--db",
            str(db),
        ],
    )

    rev = runner.invoke(
        app,
        ["consensus", "revision", "ACME", "--as-of", (T0 + timedelta(days=6)).isoformat(), "--metric", "eps", "--period", "2026Q1", "--db", str(db), "--json"],
    )
    assert rev.exit_code == 0, rev.output
    assert json.loads(rev.output)["direction"] == "up"

    sur = runner.invoke(
        app,
        [
            "consensus",
            "surprise",
            "ACME",
            "--as-of",
            (T0 + timedelta(days=6)).isoformat(),
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--actual",
            "1.32",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert sur.exit_code == 0, sur.output
    assert json.loads(sur.output)["direction"] == "beat"


def _write(tmp_path, name: str, payload: dict):
    path = tmp_path / name
    path.write_text(json.dumps(payload))
    return path


def test_published_and_observed_clocks_differ() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    # Published long ago, but only ingested after the query date.
    consensus.import_snapshot(_payload(eps=1.20), observed_at=T0 + timedelta(days=30))

    published = consensus.latest("ACME", as_of=T0 + timedelta(days=1), metric="eps", kind="estimate")
    assert [point.value for point in published] == [1.20]

    observed = consensus.latest(
        "ACME", as_of=T0 + timedelta(days=1), metric="eps", kind="estimate", mode="observed"
    )
    assert observed == []
    with pytest.raises(ConsensusNotFoundError):
        consensus.require(
            "ACME", as_of=T0 + timedelta(days=1), metric="eps", kind="estimate", mode="observed"
        )

    later = consensus.latest(
        "ACME", as_of=T0 + timedelta(days=31), metric="eps", kind="estimate", mode="observed"
    )
    assert [point.value for point in later] == [1.20]


def test_restatement_does_not_rewrite_history_and_stale_replay_is_ignored() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = _payload(eps=1.20)
    consensus.import_snapshot(first)
    consensus.import_snapshot(_payload(published_at=T0 + timedelta(days=5), eps=1.30))

    latest = consensus.latest("ACME", as_of=T0 + timedelta(days=6), metric="eps", kind="estimate")
    assert [point.value for point in latest] == [1.30]

    # Re-importing the stale snapshot must not overwrite the newer consensus.
    consensus.import_snapshot(first)
    latest = consensus.latest("ACME", as_of=T0 + timedelta(days=6), metric="eps", kind="estimate")
    assert [point.value for point in latest] == [1.30]
    rev = revision(consensus, "ACME", as_of=T0 + timedelta(days=6), metric="eps", period="2026Q1")
    assert rev.direction == "up"
    assert len(consensus.history("ACME", as_of=T0 + timedelta(days=6), metric="eps", period="2026Q1")) == 2


def test_same_published_at_breaks_ties_by_observed_at() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload(eps=1.10), observed_at=T0 + timedelta(hours=1))
    consensus.import_snapshot(_payload(eps=1.40), observed_at=T0 + timedelta(hours=2))

    rev = revision(consensus, "ACME", as_of=T0 + timedelta(days=1), metric="eps", period="2026Q1")
    assert rev.previous == 1.10
    assert rev.current == 1.40


def test_reimport_keeps_the_first_observed_time() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = consensus.import_snapshot(_payload())[0]
    consensus.import_snapshot(_payload())

    stored = store.connection.execute(
        "SELECT observed_at FROM consensus_point WHERE id = ?", (first.id,)
    ).fetchone()
    assert datetime.fromisoformat(stored["observed_at"]) == first.observed_at
    count = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert count == 3
