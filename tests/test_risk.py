"""Model risk scorecard and approval chain tests (#135, S1).

Every test starts from a validated card and checks one S1 guarantee: the card
digest is recomputed on load, the approval chain links each entry to the
previous digest, the owner cannot approve their own card, and `risk verify`
names a broken record instead of trusting it. Promotion verdicts and monitoring
evaluation are S2.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.risk import (
    RISK_VERSION,
    InvalidApproval,
    RiskCard,
    RiskIntegrityError,
    RiskStore,
    RiskThreshold,
)

CARD_AS_OF = datetime(2026, 1, 2, tzinfo=timezone.utc)
APPROVED_AT = datetime(2026, 1, 3, tzinfo=timezone.utc)
runner = CliRunner()


def _thresholds() -> tuple[RiskThreshold, ...]:
    return (
        RiskThreshold("brier", warn=0.2, fail=0.3),
        RiskThreshold("auc", warn=0.6, fail=0.5, direction="lower_is_worse"),
    )


def _card(**overrides: object) -> RiskCard:
    payload: dict[str, object] = {
        "artifact_id": "logit-2026-01-02",
        "owner": "alice",
        "as_of": CARD_AS_OF,
        "validation": {"brier": 0.12, "n": 40.0, "auc": 0.74},
        "limitations": ("single regime",),
        "thresholds": _thresholds(),
        "monitoring_window_days": 30,
        "notes": "fixture",
    }
    payload.update(overrides)
    return RiskCard(**payload)  # type: ignore[arg-type]


def _store(tmp_path: Path) -> RiskStore:
    return RiskStore(tmp_path / "risk")


def _approved(tmp_path: Path) -> tuple[RiskStore, RiskCard]:
    store = _store(tmp_path)
    card = _card()
    store.save(card)
    store.approve(
        card.artifact_id,
        reviewer="bob",
        decision="approve",
        rationale="validated offline",
        as_of=APPROVED_AT,
    )
    return store, card


def test_card_round_trips_with_a_recomputed_digest(tmp_path: Path) -> None:
    store = _store(tmp_path)
    card = _card()

    saved = store.save(card)
    loaded = store.load(card.artifact_id)

    assert saved.card.digest == card.digest
    assert loaded.card == card
    assert loaded.digest
    assert loaded.approvals == ()
    assert loaded.card.version == RISK_VERSION
    assert (tmp_path / "risk" / "logit-2026-01-02.json").exists()
    assert list((tmp_path / "risk").glob("*.tmp")) == []


def test_the_owner_cannot_approve_their_own_card(tmp_path: Path) -> None:
    store = _store(tmp_path)
    card = _card()
    store.save(card)

    with pytest.raises(InvalidApproval, match="must not be the card owner"):
        store.approve(
            card.artifact_id,
            reviewer="alice",
            decision="approve",
            rationale="self review",
            as_of=APPROVED_AT,
        )


def test_approval_order_is_sorted_and_the_chain_links(tmp_path: Path) -> None:
    store = _store(tmp_path)
    card = _card()
    store.save(card)
    store.approve(
        card.artifact_id,
        reviewer="bob",
        decision="reject",
        rationale="first pass",
        as_of=APPROVED_AT,
    )
    store.approve(
        card.artifact_id,
        reviewer="carol",
        decision="approve",
        rationale="second pass",
        as_of=APPROVED_AT + timedelta(hours=1),
    )

    record = store.load(card.artifact_id)

    assert [item.reviewer for item in record.approvals] == ["bob", "carol"]
    assert record.approvals[0].prev_digest == ""
    assert record.approvals[1].prev_digest == record.approvals[0].digest


def test_duplicate_approval_id_is_rejected(tmp_path: Path) -> None:
    store, card = _approved(tmp_path)

    with pytest.raises(InvalidApproval, match="duplicate approval id"):
        store.approve(
            card.artifact_id,
            reviewer="carol",
            decision="approve",
            rationale="duplicate",
            as_of=APPROVED_AT + timedelta(hours=1),
            approval_id="approval-1",
        )


def test_tampering_with_the_card_or_an_approval_is_detected(tmp_path: Path) -> None:
    store, card = _approved(tmp_path)
    path = tmp_path / "risk" / f"{card.artifact_id}.json"

    payload = json.loads(path.read_text())
    payload["card"]["owner"] = "mallory"
    path.write_text(json.dumps(payload))

    ok, errors, digest = store.verify(card.artifact_id)
    assert ok is False
    assert digest == ""
    assert any("digest does not match" in error for error in errors)

    store2, card2 = _approved(tmp_path / "second")
    path2 = tmp_path / "second" / "risk" / f"{card2.artifact_id}.json"
    payload2 = json.loads(path2.read_text())
    payload2["approvals"][0]["rationale"] = "rewritten"
    path2.write_text(json.dumps(payload2))

    ok2, errors2, _ = store2.verify(card2.artifact_id)
    assert ok2 is False
    assert any("approval digest does not match" in error for error in errors2)


def _write_card(tmp_path: Path, card: RiskCard) -> Path:
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card.to_dict()))
    return path


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    return tmp_path


def test_cli_writes_and_approves(tmp_path: Path, home: Path) -> None:
    card = _card()
    path = _write_card(tmp_path, card)

    write_result = runner.invoke(app, ["risk", "write", "--file", str(path), "--json"])
    assert write_result.exit_code == 0, write_result.output
    written = json.loads(write_result.stdout)
    assert written["artifact_id"] == card.artifact_id
    assert written["digest"] == card.digest
    approve_result = runner.invoke(
        app,
        [
            "risk",
            "approve",
            card.artifact_id,
            "--reviewer",
            "bob",
            "--decision",
            "approve",
            "--rationale",
            "validated offline",
            "--as-of",
            APPROVED_AT.isoformat(),
            "--json",
        ],
    )
    assert approve_result.exit_code == 0, approve_result.output
    assert json.loads(approve_result.stdout)["approvals"][0]["reviewer"] == "bob"


def test_cli_refuses_a_silent_overwrite_without_the_digest(
    tmp_path: Path, home: Path
) -> None:
    card = _card()
    path = _write_card(tmp_path, card)
    first = runner.invoke(app, ["risk", "write", "--file", str(path), "--json"])
    assert first.exit_code == 0, first.output
    digest = json.loads(first.stdout)["digest"]

    changed = _write_card(tmp_path, _card(notes="revised"))
    refused = runner.invoke(app, ["risk", "write", "--file", str(changed)])
    assert refused.exit_code == 1
    assert "already exists" in refused.output

    replaced = runner.invoke(
        app,
        [
            "risk",
            "write",
            "--file",
            str(changed),
            "--expect-digest",
            digest,
            "--json",
        ],
    )
    assert replaced.exit_code == 0, replaced.output
    assert json.loads(replaced.stdout)["notes"] == "revised"


def test_cli_verify_prints_the_digest_and_refuses_a_tampered_chain(
    tmp_path: Path, home: Path
) -> None:
    card = _card()
    path = _write_card(tmp_path, card)
    assert runner.invoke(app, ["risk", "write", "--file", str(path)]).exit_code == 0
    approved = runner.invoke(
        app,
        [
            "risk",
            "approve",
            card.artifact_id,
            "--reviewer",
            "bob",
            "--decision",
            "approve",
            "--rationale",
            "validated offline",
            "--as-of",
            APPROVED_AT.isoformat(),
        ],
    )
    assert approved.exit_code == 0, approved.output

    store = RiskStore(Path(home) / "home" / "risk")
    record_digest = store.load(card.artifact_id).digest
    verified = runner.invoke(app, ["risk", "verify", card.artifact_id])
    assert verified.exit_code == 0, verified.output
    assert f"ok {card.artifact_id} digest={record_digest}" in verified.stdout

    stored = Path(home) / "home" / "risk" / f"{card.artifact_id}.json"
    payload = json.loads(stored.read_text(encoding="utf-8"))
    payload["card"]["owner"] = "mallory"
    stored.write_text(json.dumps(payload), encoding="utf-8")

    broken = runner.invoke(app, ["risk", "verify", card.artifact_id])
    assert broken.exit_code == 1, broken.output
    assert "does not match its stored content" in broken.output
    assert "digest does not match its content" in broken.output

    with pytest.raises(RiskIntegrityError, match="digest does not match its content"):
        store.load(card.artifact_id)


@pytest.mark.parametrize(
    ("field", "value", "named"),
    [
        ("monitoring_window_days", "abc", "monitoring_window_days"),
        ("thresholds", None, "thresholds"),
        ("limitations", [1], "limitations[0]"),
    ],
)
def test_a_malformed_card_field_is_a_typed_error(
    tmp_path: Path, home: Path, field: str, value: object, named: str
) -> None:
    payload = _card().to_dict()
    payload.pop("digest", None)
    payload[field] = value
    path = tmp_path / "broken.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    written = runner.invoke(app, ["risk", "write", "--file", str(path)])
    assert written.exit_code == 1, written.output
    assert named in written.output, written.output
    assert not isinstance(written.exception, ValueError)
    assert not isinstance(written.exception, TypeError)


def test_an_approval_before_the_card_as_of_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(_card())

    with pytest.raises(InvalidApproval, match="predates the card"):
        store.approve(
            "logit-2026-01-02",
            reviewer="bob",
            decision="approve",
            rationale="early",
            as_of=CARD_AS_OF - timedelta(days=1),
        )


def test_the_digest_does_not_depend_on_the_store_root(tmp_path: Path) -> None:
    first = RiskStore(tmp_path / "one")
    second = RiskStore(tmp_path / "two")
    card = _card()
    first.save(card)
    second.save(card)

    assert first.load(card.artifact_id).card.digest == card.digest
    assert second.load(card.artifact_id).card.digest == card.digest


def test_the_owner_cannot_approve_their_own_card_whatever_the_case(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.save(_card())

    with pytest.raises(InvalidApproval, match="owner"):
        store.approve(
            "logit-2026-01-02",
            reviewer="Alice",
            decision="approve",
            rationale="same person, different casing",
            as_of=APPROVED_AT,
        )
