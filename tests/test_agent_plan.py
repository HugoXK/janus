"""Bounded read-only plans and detached operator approvals."""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.agent.plan import (
    MAX_STEPS,
    PlanError,
    approve_plan,
    canonical_bytes,
    load_approval,
    load_plan,
    parse_approval,
    parse_plan,
    parse_step,
    verify_plan,
)
from janus.cli import app
from janus.share.keys import Identity

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
CREATED = NOW - timedelta(days=1)
runner = CliRunner()


def _step(step: int = 1, **overrides):
    value = {
        "step": step,
        "tool": "janus_as_of_query",
        "as_of": NOW.isoformat(),
        "arguments": {"entity_id": "ACME"},
        "why": "Read the entity's point-in-time record.",
    }
    value.update(overrides)
    return value


def _raw(**overrides):
    value = {
        "version": "research-plan-v1",
        "objective": "Check whether margins were guided higher.",
        "as_of": NOW.isoformat(),
        "created_at": CREATED.isoformat(),
        "max_steps": 5,
        "steps": [_step()],
    }
    value.update(overrides)
    return value


def _plan(**overrides):
    return parse_plan(_raw(**overrides))


def _identity() -> Identity:
    return Identity.from_seed(b"p" * 32)


def _write(tmp_path, payload=None):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(payload or _raw()), encoding="utf-8")
    return path


def test_a_read_only_plan_round_trips_with_a_stable_hash() -> None:
    plan = _plan()
    again = parse_plan(_raw())
    assert plan.plan_hash == again.plan_hash
    assert plan.steps[0].argument_hash == again.steps[0].argument_hash
    assert plan.to_dict()["plan_hash"] == plan.plan_hash
    assert plan.replay()[0]["tool"] == "janus_as_of_query"


def test_an_unknown_tool_is_refused_by_name() -> None:
    with pytest.raises(PlanError) as excinfo:
        _plan(steps=[_step(tool="janus_not_a_tool")])
    assert excinfo.value.code == "plan_unknown_tool"


def test_a_write_tool_cannot_appear_in_a_plan() -> None:
    with pytest.raises(PlanError) as excinfo:
        _plan(steps=[_step(tool="janus_thesis_create")])
    assert excinfo.value.code == "plan_write_tool"


def test_an_admin_tool_cannot_appear_in_a_plan() -> None:
    with pytest.raises(PlanError) as excinfo:
        _plan(steps=[_step(tool="janus_mcp_approval_list")])
    assert excinfo.value.code == "plan_write_tool"


def test_a_step_cut_after_the_plan_cut_is_refused() -> None:
    with pytest.raises(PlanError) as excinfo:
        _plan(steps=[_step(as_of=(NOW + timedelta(days=1)).isoformat())])
    assert excinfo.value.code == "plan_future_cut"


def test_step_ids_must_strictly_increase() -> None:
    with pytest.raises(PlanError):
        _plan(steps=[_step(2), _step(2)])


def test_more_steps_than_the_declared_budget_is_refused() -> None:
    with pytest.raises(PlanError) as excinfo:
        _plan(max_steps=1, steps=[_step(1), _step(2)])
    assert excinfo.value.code == "plan_budget"


def test_the_hard_step_ceiling_is_enforced() -> None:
    with pytest.raises(PlanError):
        _plan(max_steps=MAX_STEPS + 1)


def test_a_non_increasing_or_oversized_step_budget_is_refused() -> None:
    with pytest.raises(PlanError):
        _plan(max_steps=0)
    with pytest.raises(PlanError):
        _plan(max_steps=True)


def test_an_unsafe_argument_key_is_refused_at_the_top_level_and_nested() -> None:
    with pytest.raises(PlanError) as excinfo:
        _plan(steps=[_step(arguments={"out_path": "/tmp/x"})])
    assert excinfo.value.code == "plan_unsafe_argument"
    with pytest.raises(PlanError) as excinfo:
        _plan(steps=[_step(arguments={"options": {"api-key": "x"}})])
    assert excinfo.value.code == "plan_unsafe_argument"


def test_naive_timestamps_are_refused() -> None:
    with pytest.raises(PlanError):
        _plan(as_of="2026-06-01T00:00:00")
    with pytest.raises(PlanError):
        _plan(created_at="2026-05-01T00:00:00")


def test_created_at_after_the_cut_is_refused() -> None:
    with pytest.raises(PlanError) as excinfo:
        _plan(created_at=(NOW + timedelta(days=1)).isoformat())
    assert excinfo.value.code == "plan_future_cut"


def test_an_empty_objective_or_rationale_is_refused() -> None:
    with pytest.raises(PlanError):
        _plan(objective="  ")
    with pytest.raises(PlanError):
        _plan(steps=[_step(why="")])


def test_unknown_fields_are_refused() -> None:
    with pytest.raises(PlanError):
        _plan(extra=True)
    with pytest.raises(PlanError):
        _plan(steps=[_step(execute=True)])


def test_a_tampered_body_does_not_match_the_declared_hash() -> None:
    payload = _raw()
    payload["plan_hash"] = _plan().plan_hash
    payload["objective"] = "A different objective."
    with pytest.raises(PlanError) as excinfo:
        parse_plan(payload)
    assert excinfo.value.code == "plan_hash_mismatch"


def test_load_plan_names_a_missing_file(tmp_path) -> None:
    with pytest.raises(PlanError) as excinfo:
        load_plan(tmp_path / "missing.json")
    assert "cannot read plan" in str(excinfo.value)


def test_load_plan_names_bad_json_and_oversized_files(tmp_path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(PlanError):
        load_plan(bad)
    big = tmp_path / "big.json"
    big.write_text("x" * (256 * 1024 + 1), encoding="utf-8")
    with pytest.raises(PlanError) as excinfo:
        load_plan(big)
    assert excinfo.value.code == "plan_budget"


def test_a_valid_plan_reports_no_approval() -> None:
    report = verify_plan(_raw())
    assert report["status"] == "valid"
    assert report["approved"] is False


def test_an_approval_verifies_against_its_own_plan_and_key() -> None:
    plan = _plan()
    identity = _identity()
    approval = approve_plan(plan, identity, approved_at=NOW)
    report = verify_plan(
        plan.to_dict(),
        approval=approval.to_dict(),
        trusted={identity.fingerprint(): identity.public_key_b64()},
        now=NOW + timedelta(days=1),
    )
    assert report["status"] == "valid"
    assert report["approved"] is True
    assert report["signer"] == identity.fingerprint()


def test_an_approval_cannot_be_moved_to_another_plan() -> None:
    identity = _identity()
    approval = approve_plan(_plan(), identity, approved_at=NOW)
    other = _plan(objective="A different objective.")
    report = verify_plan(
        other.to_dict(),
        approval=approval.to_dict(),
        trusted={identity.fingerprint(): identity.public_key_b64()},
    )
    assert report["status"] == "invalid"
    assert report["code"] == "plan_approval_mismatch"


def test_an_untrusted_or_empty_key_set_is_refused() -> None:
    identity = _identity()
    approval = approve_plan(_plan(), identity, approved_at=NOW)
    report = verify_plan(_plan().to_dict(), approval=approval.to_dict(), trusted={})
    assert report["code"] == "plan_unknown_signer"
    other = Identity.from_seed(b"q" * 32)
    report = verify_plan(
        _plan().to_dict(),
        approval=approval.to_dict(),
        trusted={other.fingerprint(): other.public_key_b64()},
    )
    assert report["code"] == "plan_unknown_signer"


def test_a_tampered_signature_is_refused() -> None:
    identity = _identity()
    approval = approve_plan(_plan(), identity, approved_at=NOW).to_dict()
    raw = base64.b64decode(approval["signature"])
    approval["signature"] = base64.b64encode(bytes([raw[0] ^ 1]) + raw[1:]).decode()
    report = verify_plan(
        _plan().to_dict(),
        approval=approval,
        trusted={identity.fingerprint(): identity.public_key_b64()},
    )
    assert report["status"] == "invalid"
    assert report["code"] == "plan_bad_signature"


def test_an_approval_dated_after_the_verification_instant_is_refused() -> None:
    identity = _identity()
    approval = approve_plan(_plan(), identity, approved_at=NOW)
    report = verify_plan(
        _plan().to_dict(),
        approval=approval.to_dict(),
        trusted={identity.fingerprint(): identity.public_key_b64()},
        now=NOW - timedelta(seconds=1),
    )
    assert report["code"] == "plan_not_yet_approved"


def test_an_approval_before_the_plan_creation_is_refused() -> None:
    with pytest.raises(PlanError) as excinfo:
        approve_plan(_plan(), _identity(), approved_at=CREATED - timedelta(days=1))
    assert excinfo.value.code == "plan_future_cut"


def test_a_signer_fingerprint_must_match_its_key() -> None:
    identity = _identity()
    approval = approve_plan(_plan(), identity, approved_at=NOW).to_dict()
    approval["signer"]["fingerprint"] = "0" * 16
    with pytest.raises(PlanError) as excinfo:
        parse_approval(approval)
    assert excinfo.value.code == "plan_unknown_signer"


def test_the_cli_verifies_and_replays_a_plan(tmp_path) -> None:
    path = _write(tmp_path)
    result = runner.invoke(app, ["agent", "plan", "verify", "--plan", str(path), "--json"])
    assert result.exit_code == 0, result.output + result.stderr
    assert json.loads(result.output)["status"] == "valid"
    replay = runner.invoke(app, ["agent", "plan", "replay", "--plan", str(path), "--json"])
    assert replay.exit_code == 0, replay.output + replay.stderr
    payload = json.loads(replay.output)
    assert payload["calls"][0]["tool"] == "janus_as_of_query"


def test_the_cli_exits_one_for_a_write_tool(tmp_path) -> None:
    path = _write(tmp_path, _raw(steps=[_step(tool="janus_thesis_create")]))
    result = runner.invoke(app, ["agent", "plan", "verify", "--plan", str(path)])
    assert result.exit_code == 1
    assert "plan_write_tool" in result.stderr


def test_the_cli_exits_two_for_a_malformed_plan(tmp_path) -> None:
    path = tmp_path / "plan.json"
    path.write_text("{", encoding="utf-8")
    result = runner.invoke(app, ["agent", "plan", "verify", "--plan", str(path)])
    assert result.exit_code == 2


def _identity_file(tmp_path) -> tuple[Identity, str]:
    directory = tmp_path / "identity"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    key = Identity.load_or_create(directory / "ed25519.pem")
    return key, str(directory / "ed25519.pem")


def test_the_cli_approves_and_then_verifies_with_the_key(tmp_path) -> None:
    _, key_path = _identity_file(tmp_path)
    plan_path = _write(tmp_path)
    out = tmp_path / "approval.json"
    result = runner.invoke(
        app,
        [
            "agent",
            "plan",
            "approve",
            "--plan",
            str(plan_path),
            "--identity",
            key_path,
            "--out",
            str(out),
            "--approved-at",
            NOW.isoformat(),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    approval = load_approval(out)
    checked = runner.invoke(
        app,
        [
            "agent",
            "plan",
            "verify",
            "--plan",
            str(plan_path),
            "--approval",
            str(out),
            "--public-key",
            f"{approval.fingerprint}={approval.public_key_b64}",
            "--json",
        ],
    )
    assert checked.exit_code == 0, checked.output + checked.stderr
    assert json.loads(checked.output)["approved"] is True


def test_the_cli_refuses_to_overwrite_an_approval(tmp_path) -> None:
    _, key_path = _identity_file(tmp_path)
    plan_path = _write(tmp_path)
    out = tmp_path / "approval.json"
    out.write_text("{}", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "agent",
            "plan",
            "approve",
            "--plan",
            str(plan_path),
            "--identity",
            key_path,
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 2
    assert "already exists" in result.stderr


def test_the_cli_refuses_a_missing_identity(tmp_path) -> None:
    result = runner.invoke(
        app,
        [
            "agent",
            "plan",
            "approve",
            "--plan",
            str(_write(tmp_path)),
            "--identity",
            str(tmp_path / "nope.pem"),
            "--out",
            str(tmp_path / "approval.json"),
        ],
    )
    assert result.exit_code == 2
    assert "refusing to create" in result.stderr


def test_the_cli_refuses_a_naive_now(tmp_path) -> None:
    result = runner.invoke(
        app,
        [
            "agent",
            "plan",
            "verify",
            "--plan",
            str(_write(tmp_path)),
            "--now",
            "2026-06-01T00:00:00",
        ],
    )
    assert result.exit_code == 2


def test_step_parsing_refuses_a_non_object() -> None:
    with pytest.raises(PlanError):
        parse_step([])  # type: ignore[arg-type]


def test_canonical_bytes_are_sorted_and_nan_free() -> None:
    assert canonical_bytes({"b": 1, "a": 2}) == b'{"a":2,"b":1}'
    with pytest.raises(ValueError):
        canonical_bytes({"x": float("nan")})
