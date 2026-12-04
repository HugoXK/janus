"""Explicit, reversible thesis lifecycle transitions (#144)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind, ThesisStatus
from janus.memory.store import JanusStore
from janus.thesis.lifecycle import (
    LIFECYCLE_VERSION,
    InvalidTransition,
    LifecycleConflict,
    LifecycleError,
    LifecycleIntegrityError,
    MissingEvidence,
    StaleEvidence,
    ThesisLifecycle,
    ThesisNotVisible,
    ThesisNotFound,
)
from janus.thesis.tracker import ThesisTracker

THESIS_AS_OF = datetime(2026, 1, 1, tzinfo=timezone.utc)
T1 = datetime(2026, 1, 20, tzinfo=timezone.utc)
T2 = datetime(2026, 2, 10, tzinfo=timezone.utc)
runner = CliRunner()


def _observation(
    store: JanusStore,
    identifier: str,
    *,
    published_at: datetime,
    observed_at: datetime | None = None,
    raw_hash: str = "hash-1",
    source: str = "rss",
) -> Observation:
    observation = Observation(
        id=identifier,
        entity_id="ACME",
        kind=ObservationKind.news,
        source=source,
        published_at=published_at,
        observed_at=observed_at or published_at,
        value={"headline": identifier},
        raw_hash=raw_hash,
    )
    store.insert_observation(observation)
    return observation


def _thesis(store: JanusStore):
    return ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME grows margins",
        horizon="1M",
        as_of=THESIS_AS_OF,
        falsifiers=["gross margin below 40%"],
    )


def test_transition_is_cited_and_visible_immediately(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)

    report = lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )

    assert report.version == LIFECYCLE_VERSION
    assert report.status is ThesisStatus.weakened
    assert report.since == T1
    assert len(report.history) == 1
    item = report.history[0]
    assert item.transition_id == "t1"
    assert item.from_status is ThesisStatus.active
    assert item.supersedes == ""
    assert len(item.digest) == 64
    assert report.next_expected_digest == item.digest
    assert item.evidence[0].observation_id == "obs-1"
    assert item.evidence[0].raw_hash == "hash-1"
    assert store.get_thesis(thesis.id).status is ThesisStatus.weakened
    assert lifecycle.verify(thesis.id)["ok"] is True


def test_transition_is_reversible_and_as_of_cuts_history(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    _observation(store, "obs-2", published_at=T2 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)

    first = lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )
    second = lifecycle.transition(
        thesis.id,
        status="active",
        reason="guidance restored",
        evidence=["obs-2"],
        as_of=T2,
        transition_id="t2",
        expected_digest=first.next_expected_digest,
    )

    assert second.status is ThesisStatus.active
    assert second.history[0].digest == first.next_expected_digest
    assert second.history[1].supersedes == first.next_expected_digest
    assert len(second.history) == 2

    before = lifecycle.report(thesis.id, as_of=T1)
    middle = lifecycle.report(thesis.id, as_of=T2 - timedelta(days=1))
    after = lifecycle.report(thesis.id, as_of=T2)

    assert before.status is ThesisStatus.weakened
    assert middle.status is ThesisStatus.weakened
    assert len(middle.history) == 1
    assert after.status is ThesisStatus.active
    assert len(after.history) == 2
    assert before.next_expected_digest == second.next_expected_digest

    with pytest.raises(ThesisNotVisible):
        lifecycle.report(thesis.id, as_of=THESIS_AS_OF - timedelta(seconds=1))


def test_missing_and_stale_evidence_fail_closed(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "late", published_at=T1 + timedelta(days=1))
    _observation(
        store,
        "late-ingest",
        published_at=T1 - timedelta(days=1),
        observed_at=T1 + timedelta(days=1),
    )
    lifecycle = ThesisLifecycle(store, root=tmp_path)

    with pytest.raises(MissingEvidence, match="not found"):
        lifecycle.transition(
            thesis.id,
            status="weakened",
            reason="x",
            evidence=["absent"],
            as_of=T1,
        )
    with pytest.raises(StaleEvidence, match="late"):
        lifecycle.transition(
            thesis.id,
            status="weakened",
            reason="x",
            evidence=["late"],
            as_of=T1,
        )
    with pytest.raises(StaleEvidence, match="late-ingest"):
        lifecycle.transition(
            thesis.id,
            status="weakened",
            reason="x",
            evidence=["late-ingest"],
            as_of=T1,
        )


def test_invalid_inputs_and_conflicts_are_typed(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)
    first = lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )

    with pytest.raises(LifecycleConflict, match="pass its head digest"):
        lifecycle.transition(
            thesis.id,
            status="broken",
            reason="x",
            evidence=["obs-1"],
            as_of=T1,
        )
    with pytest.raises(LifecycleConflict, match="does not match"):
        lifecycle.transition(
            thesis.id,
            status="broken",
            reason="x",
            evidence=["obs-1"],
            as_of=T1,
            expected_digest="0" * 64,
        )
    with pytest.raises(InvalidTransition, match="already weakened"):
        lifecycle.transition(
            thesis.id,
            status="weakened",
            reason="x",
            evidence=["obs-1"],
            as_of=T1,
            expected_digest=first.next_expected_digest,
        )
    with pytest.raises(InvalidTransition, match="future"):
        lifecycle.transition(
            thesis.id,
            status="broken",
            reason="x",
            evidence=["obs-1"],
            as_of=datetime(2999, 1, 1, tzinfo=timezone.utc),
            expected_digest=first.next_expected_digest,
        )
    with pytest.raises(InvalidTransition, match="duplicate"):
        lifecycle.transition(
            thesis.id,
            status="broken",
            reason="x",
            evidence=["obs-1", "obs-1"],
            as_of=T1,
            expected_digest=first.next_expected_digest,
        )
    with pytest.raises(InvalidTransition, match="at least one observation"):
        lifecycle.transition(
            thesis.id,
            status="broken",
            reason="x",
            evidence=[],
            as_of=T1,
            expected_digest=first.next_expected_digest,
        )
    with pytest.raises(InvalidTransition, match="status must be one of"):
        lifecycle.transition(
            thesis.id,
            status="triumphant",
            reason="x",
            evidence=["obs-1"],
            as_of=T1,
            expected_digest=first.next_expected_digest,
        )


def test_tampering_is_detected_by_load_and_verify(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    _observation(store, "obs-2", published_at=T2 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)
    first = lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )
    lifecycle.transition(
        thesis.id,
        status="active",
        reason="guidance restored",
        evidence=["obs-2"],
        as_of=T2,
        transition_id="t2",
        expected_digest=first.next_expected_digest,
    )

    path = tmp_path / f"{thesis.id}.json"
    payload = json.loads(path.read_text())
    payload["transitions"][0]["reason"] = "rewritten"
    path.write_text(json.dumps(payload))

    with pytest.raises(LifecycleError):
        lifecycle.load(thesis.id)
    result = lifecycle.verify(thesis.id)
    assert result["ok"] is False
    assert result["errors"]


def test_reordering_and_restating_evidence_are_detected(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    _observation(store, "obs-2", published_at=T2 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)
    first = lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )
    lifecycle.transition(
        thesis.id,
        status="active",
        reason="guidance restored",
        evidence=["obs-2"],
        as_of=T2,
        transition_id="t2",
        expected_digest=first.next_expected_digest,
    )

    path = tmp_path / f"{thesis.id}.json"
    payload = json.loads(path.read_text())
    payload["transitions"].reverse()
    path.write_text(json.dumps(payload))
    with pytest.raises(LifecycleIntegrityError, match="chain broken|does not start"):
        lifecycle.load(thesis.id)

    # Restore the log, then restate the cited observation in place.
    payload["transitions"].reverse()
    path.write_text(json.dumps(payload))
    store.connection.execute(
        "UPDATE observation SET raw_hash = ? WHERE id = ?", ("restated", "obs-1")
    )
    result = lifecycle.verify(thesis.id)
    assert result["ok"] is False
    assert any("drifted" in error for error in result["errors"])


def test_a_direct_status_write_breaks_the_governance_record(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)
    lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )

    store.update_thesis_status(thesis.id, ThesisStatus.active)

    with pytest.raises(LifecycleConflict, match="does not match"):
        lifecycle.report(thesis.id, as_of=T1)
    result = lifecycle.verify(thesis.id)
    assert result["ok"] is False
    assert any("does not match" in error for error in result["errors"])


def test_missing_thesis_is_an_explicit_error(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    lifecycle = ThesisLifecycle(store, root=tmp_path)

    with pytest.raises(ThesisNotFound):
        lifecycle.report("absent", as_of=T1)
    with pytest.raises(ThesisNotFound):
        lifecycle.verify("absent")
    with pytest.raises(ThesisNotFound):
        lifecycle.transition(
            "absent",
            status="weakened",
            reason="x",
            evidence=["obs-1"],
            as_of=T1,
        )


def _seed_database(path: Path) -> tuple[str, JanusStore]:
    store = JanusStore(str(path))
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    _observation(store, "obs-2", published_at=T2 - timedelta(days=1))
    return thesis.id, store


def test_service_reads_and_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    thesis_id, store = _seed_database(tmp_path / "janus.db")
    service = JanusService(store)

    first = service.thesis_transition(
        thesis_id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )
    assert first["status"] == "weakened"
    assert first["history"][0]["evidence"][0]["source"] == "rss"

    second = service.thesis_transition(
        thesis_id,
        status="active",
        reason="guidance restored",
        evidence=["obs-2"],
        as_of=T2,
        expected_digest=first["next_expected_digest"],
    )
    assert second["status"] == "active"
    assert len(second["history"]) == 2

    middle = service.thesis_status(thesis_id, T1)
    assert middle["status"] == "weakened"
    assert len(middle["history"]) == 1
    assert service.thesis_verify(thesis_id)["ok"] is True


def test_cli_transition_status_and_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    db = tmp_path / "janus.db"
    thesis_id, store = _seed_database(db)
    store.close()

    first = runner.invoke(
        app,
        [
            "thesis",
            "transition",
            thesis_id,
            "--status",
            "weakened",
            "--reason",
            "guidance cut",
            "--evidence",
            "obs-1",
            "--as-of",
            T1.isoformat(),
            "--transition-id",
            "t1",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert first.exit_code == 0, first.output
    payload = json.loads(first.stdout)
    assert payload["status"] == "weakened"
    expected = payload["next_expected_digest"]

    second = runner.invoke(
        app,
        [
            "thesis",
            "transition",
            thesis_id,
            "--status",
            "active",
            "--reason",
            "guidance restored",
            "--evidence",
            "obs-2",
            "--as-of",
            T2.isoformat(),
            "--transition-id",
            "t2",
            "--expected-digest",
            expected,
            "--db",
            str(db),
            "--json",
        ],
    )
    assert second.exit_code == 0, second.output

    status = runner.invoke(
        app,
        [
            "thesis",
            "status",
            thesis_id,
            "--as-of",
            T1.isoformat(),
            "--db",
            str(db),
            "--json",
        ],
    )
    assert status.exit_code == 0, status.output
    assert json.loads(status.stdout)["status"] == "weakened"

    text = runner.invoke(
        app,
        ["thesis", "status", thesis_id, "--as-of", T2.isoformat(), "--db", str(db)],
    )
    assert text.exit_code == 0, text.output
    assert "status=active" in text.output
    assert "active->weakened" in text.output
    assert "weakened->active" in text.output

    verify = runner.invoke(
        app, ["thesis", "verify", thesis_id, "--db", str(db), "--json"]
    )
    assert verify.exit_code == 0, verify.output
    assert json.loads(verify.stdout)["ok"] is True


def test_cli_errors_and_naive_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    db = tmp_path / "janus.db"
    thesis_id, store = _seed_database(db)
    store.close()

    naive = runner.invoke(
        app,
        [
            "thesis",
            "status",
            thesis_id,
            "--as-of",
            "2026-01-20T00:00:00",
            "--db",
            str(db),
        ],
    )
    assert naive.exit_code != 0
    assert "must include a timezone offset" in " ".join(naive.stderr.split())

    missing = runner.invoke(
        app,
        [
            "thesis",
            "transition",
            thesis_id,
            "--status",
            "weakened",
            "--reason",
            "x",
            "--evidence",
            "absent",
            "--as-of",
            T1.isoformat(),
            "--db",
            str(db),
        ],
    )
    assert missing.exit_code == 1
    assert "evidence observation not found" in " ".join(missing.stderr.split())

    missing_evidence_flag = runner.invoke(
        app,
        [
            "thesis",
            "transition",
            thesis_id,
            "--status",
            "weakened",
            "--reason",
            "x",
            "--as-of",
            T1.isoformat(),
            "--db",
            str(db),
        ],
    )
    assert missing_evidence_flag.exit_code == 2
    # Typer renders the BadParameter panel through rich, which wraps to the
    # console width; normalise the whitespace so the assertion tests the
    # message, not the terminal size.
    assert "at least one --evidence" in " ".join(missing_evidence_flag.stderr.split())


def test_cli_verify_fails_on_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    db = tmp_path / "janus.db"
    thesis_id, store = _seed_database(db)
    store.close()

    runner.invoke(
        app,
        [
            "thesis",
            "transition",
            thesis_id,
            "--status",
            "weakened",
            "--reason",
            "guidance cut",
            "--evidence",
            "obs-1",
            "--as-of",
            T1.isoformat(),
            "--db",
            str(db),
        ],
    )
    path = tmp_path / "home" / "lifecycle" / f"{thesis_id}.json"
    payload = json.loads(path.read_text())
    payload["transitions"][0]["reason"] = "rewritten"
    path.write_text(json.dumps(payload))

    verify = runner.invoke(
        app, ["thesis", "verify", thesis_id, "--db", str(db)]
    )
    assert verify.exit_code == 1
    assert "ok=False" in verify.output


def test_a_cut_before_the_first_transition_reports_creation_status(
    tmp_path: Path,
) -> None:
    """A query about a time before the first transition must not leak the head."""

    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)
    lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
    )

    before = lifecycle.report(thesis.id, as_of=THESIS_AS_OF + timedelta(days=10))

    assert before.history == ()
    assert before.status is ThesisStatus.active
    assert before.since == thesis.as_of


def test_a_rejected_append_leaves_no_partial_log(tmp_path: Path) -> None:
    """Both rejections must happen before the file and the row change."""

    store = JanusStore(":memory:")
    thesis = _thesis(store)
    _observation(store, "obs-1", published_at=T1 - timedelta(days=1))
    lifecycle = ThesisLifecycle(store, root=tmp_path)
    first = lifecycle.transition(
        thesis.id,
        status="weakened",
        reason="guidance cut",
        evidence=["obs-1"],
        as_of=T1,
        transition_id="t1",
    )
    head = first.head_digest

    with pytest.raises(LifecycleIntegrityError, match="moves backwards in time"):
        lifecycle.transition(
            thesis.id,
            status="broken",
            reason="late",
            evidence=["obs-1"],
            as_of=T1 - timedelta(days=1),
            expected_digest=head,
        )
    with pytest.raises(LifecycleIntegrityError, match="duplicate transition id: t1"):
        lifecycle.transition(
            thesis.id,
            status="broken",
            reason="again",
            evidence=["obs-1"],
            as_of=T2,
            transition_id="t1",
            expected_digest=head,
        )

    state = lifecycle.load(thesis.id)
    assert [item.transition_id for item in state.transitions] == ["t1"]
    assert state.head_digest == head
    assert store.get_thesis(thesis.id).status is ThesisStatus.weakened
    assert lifecycle.report(thesis.id, as_of=T2).status is ThesisStatus.weakened
