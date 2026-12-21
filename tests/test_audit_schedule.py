"""Optional scheduled audit checkpoints: one schedule table, one signed anchor."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.audit import AuditChain
from janus.memory.retention_schedule import (
    DEFAULT_SCHEDULE_PATH,
    RetentionScheduleError,
    load_audit_checkpoint_schedule,
)
from janus.memory.store import JanusStore

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
runner = CliRunner()
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _plain(text: str) -> str:
    return _ANSI.sub("", text)


def _keys(tmp_path: Path) -> tuple[Path, Path]:
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "audit.pem"
    public = tmp_path / "audit.pub.pem"
    private.write_bytes(
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    public.write_bytes(
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    return private, public


def _chain(db: Path, minutes: int = 3) -> None:
    store = JanusStore(str(db))
    chain = AuditChain(store)
    for minute in range(minutes):
        chain.append(
            "override",
            f"p-{minute}",
            {"reason": "manual", "minute": minute},
            recorded_at=T0 + timedelta(minutes=minute),
        )
    store.close()


def _schedule(tmp_path: Path, body: str | None = None) -> Path:
    path = tmp_path / "schedule.toml"
    path.write_text(
        body
        if body is not None
        else (
            '[retention]\nat = "03:30"\ntimezone = "UTC"\n\n'
            '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n'
            'out = "audit-anchor.json"\n'
        ),
        encoding="utf-8",
    )
    return path


def _events(caplog) -> list[dict]:
    return [
        record.janus
        for record in caplog.records
        if hasattr(record, "janus")
        and record.janus.get("event") == "audit_checkpoint_run"
    ]


def test_schedule_loader_reads_optional_table_and_resolves_out(tmp_path: Path) -> None:
    schedule = load_audit_checkpoint_schedule(
        _schedule(tmp_path, body=(
            '[audit_checkpoint]\nat = "04:00"\ntimezone = "Europe/Berlin"\n'
            'out = "nested/anchor.json"\nkey_id = "release"\n'
        ))
    )
    assert schedule.at == "04:00"
    assert schedule.timezone == "Europe/Berlin"
    assert schedule.key_id == "release"
    assert schedule.out_path == tmp_path / "nested" / "anchor.json"


def test_default_schedule_file_loads_audit_checkpoint() -> None:
    schedule = load_audit_checkpoint_schedule(Path(DEFAULT_SCHEDULE_PATH))
    assert schedule.at == "04:00"
    assert schedule.timezone == "UTC"
    assert schedule.key_id == "local"
    assert schedule.out_path.name == "audit-anchor.json"


def test_schedule_loader_rejects_directory(tmp_path: Path) -> None:
    directory = tmp_path / "not-a-file"
    directory.mkdir()
    with pytest.raises(RetentionScheduleError, match="not a regular file"):
        load_audit_checkpoint_schedule(directory)


def test_schedule_loader_rejects_at_with_trailing_newline(tmp_path: Path) -> None:
    schedule = _schedule(
        tmp_path,
        body=(
            '[audit_checkpoint]\nat = "04:00\\n"\ntimezone = "UTC"\n'
            'out = "a.json"\n'
        ),
    )
    with pytest.raises(RetentionScheduleError, match="HH:MM"):
        load_audit_checkpoint_schedule(schedule)


def test_schedule_loader_rejects_nul_in_out(tmp_path: Path) -> None:
    schedule = _schedule(
        tmp_path,
        body=(
            '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n'
            'out = "a\\u0000.json"\n'
        ),
    )
    with pytest.raises(RetentionScheduleError, match="NUL"):
        load_audit_checkpoint_schedule(schedule)


def test_cli_schedule_directory_is_a_usage_error(tmp_path: Path, caplog) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    directory = tmp_path / "not-a-file"
    directory.mkdir()
    caplog.set_level(logging.INFO, logger="janus")

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--schedule",
            str(directory),
        ],
    )
    assert result.exit_code == 2, result.output
    assert "not a regular file" in result.output.lower()
    assert "Traceback" not in result.output
    assert _events(caplog) == []
    assert not (tmp_path / "audit-anchor.json").exists()


def test_cli_schedule_nul_out_is_refused_before_signing(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, _ = _keys(tmp_path)
    schedule = _schedule(
        tmp_path,
        body=(
            '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n'
            'out = "audit\\u0000anchor.json"\n'
        ),
    )
    calls: list[str] = []

    def _must_not_sign(*args, **kwargs):
        calls.append("signed")
        raise AssertionError("must not resolve a key or sign")

    monkeypatch.setattr("janus.cli._audit_signing_key", _must_not_sign)
    monkeypatch.setattr("janus.memory.audit_sign.sign_checkpoint", _must_not_sign)
    caplog.set_level(logging.INFO, logger="janus")

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--schedule",
            str(schedule),
            "--key",
            str(private),
        ],
    )
    assert result.exit_code == 2, result.output
    assert "NUL" in result.output
    assert "Traceback" not in result.output
    assert calls == []
    assert _events(caplog) == []
    assert not (tmp_path / "audit-anchor.json").exists()


def test_schedule_loader_keeps_absolute_out(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere" / "anchor.json"
    schedule = load_audit_checkpoint_schedule(
        _schedule(
            tmp_path,
            body=(
                '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n'
                f'out = "{target}"\n'
            ),
        )
    )
    assert schedule.out_path == target


def test_cli_schedule_dry_run_does_not_sign_or_write(tmp_path: Path, caplog) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    schedule = _schedule(tmp_path)
    caplog.set_level(logging.INFO, logger="janus")

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--schedule",
            str(schedule),
            "--dry-run",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(_plain(result.stdout))
    assert payload["count"] == 3
    assert payload["head_seq"] == 3
    assert len(payload["head_hash"]) == 64
    assert payload["out"] == str(tmp_path / "audit-anchor.json")
    assert payload["dry_run"] is True
    assert payload["as_of"].endswith("Z")
    assert not (tmp_path / "audit-anchor.json").exists()

    events = _events(caplog)
    assert len(events) == 1
    event = events[0]
    assert event["count"] == 3
    assert event["head_seq"] == 3
    assert event["out"] == payload["out"]
    assert event["timezone"] == "UTC"
    assert event["dry_run"] is True
    assert event["at"].endswith("Z")
    assert event["as_of"].endswith("Z")


def test_cli_schedule_signs_and_verifies(tmp_path: Path, caplog) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, public = _keys(tmp_path)
    schedule = _schedule(tmp_path)
    caplog.set_level(logging.INFO, logger="janus")

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--schedule",
            str(schedule),
            "--key",
            str(private),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    anchor = tmp_path / "audit-anchor.json"
    assert anchor.exists()
    payload = json.loads(_plain(result.stdout))
    assert payload["status"] == "signed"
    assert payload["count"] == 3
    assert payload["key_id"] == "local"

    verified = runner.invoke(
        app,
        [
            "audit",
            "verify",
            "--db",
            str(db),
            "--checkpoint",
            str(anchor),
            "--public-key",
            str(public),
        ],
    )
    assert verified.exit_code == 0, verified.output
    assert str(private) not in result.output

    events = _events(caplog)
    assert len(events) == 1
    assert events[0]["dry_run"] is False
    assert events[0]["count"] == 3
    assert events[0]["out"] == str(anchor)
    assert events[0]["timezone"] == "UTC"


def test_cli_schedule_without_key_refuses_and_writes_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("JANUS_AUDIT_KEY", raising=False)
    db = tmp_path / "janus.db"
    _chain(db)
    schedule = _schedule(tmp_path)

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--schedule",
            str(schedule),
        ],
    )
    assert result.exit_code == 2, result.output
    assert not (tmp_path / "audit-anchor.json").exists()


@pytest.mark.parametrize(
    "body",
    [
        '[retention]\nat = "03:30"\ntimezone = "UTC"\n',
        '[audit_checkpoint]\nat = "4:00"\ntimezone = "UTC"\nout = "a.json"\n',
        '[audit_checkpoint]\nat = "04:00\\n"\ntimezone = "UTC"\nout = "a.json"\n',
        '[audit_checkpoint]\nat = "04:00"\ntimezone = "Mars/Olympus"\nout = "a.json"\n',
        '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\nout = ""\n',
        '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\nout = "a.json"\nkey = "private.pem"\n',
        '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n',
        '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\nout = "a.json"\nkey_id = ""\n',
        '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\nout = "a.json"\nbroken = [\n',
    ],
)
def test_cli_invalid_schedule_is_a_usage_error(tmp_path: Path, body: str) -> None:
    schedule = _schedule(tmp_path, body=body)
    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(tmp_path / "janus.db"),
            "--schedule",
            str(schedule),
            "--dry-run",
        ],
    )
    assert result.exit_code == 2, result.output
    assert not (tmp_path / "a.json").exists()


def test_cli_missing_schedule_file_is_a_usage_error(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(tmp_path / "janus.db"),
            "--schedule",
            str(tmp_path / "missing.toml"),
            "--dry-run",
        ],
    )
    assert result.exit_code == 2, result.output
    assert "not found" in result.output.lower()


def test_cli_naive_as_of_is_refused_before_writing(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(tmp_path / "janus.db"),
            "--schedule",
            str(schedule),
            "--dry-run",
            "--as-of",
            "2026-01-01T00:00:00",
        ],
    )
    assert result.exit_code == 2, result.output
    assert "timezone" in result.output.lower()
    assert not (tmp_path / "audit-anchor.json").exists()


def test_legacy_checkpoint_uses_run_instant_and_logs_one_event(
    tmp_path: Path, caplog
) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    store = JanusStore(str(db))
    AuditChain(store).append(
        "override",
        "future",
        {"reason": "future"},
        recorded_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    store.close()
    private, _ = _keys(tmp_path)
    anchor = tmp_path / "anchor.json"
    caplog.set_level(logging.INFO, logger="janus")

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(anchor),
            "--key",
            str(private),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(_plain(result.stdout))["count"] == 3
    assert anchor.exists()

    events = _events(caplog)
    assert len(events) == 1
    assert events[0]["timezone"] == ""
    assert events[0]["dry_run"] is False
    assert events[0]["count"] == 3


def test_cli_checkpoint_requires_exactly_one_target(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    schedule = _schedule(tmp_path)
    out = tmp_path / "out.json"

    neither = runner.invoke(app, ["audit", "checkpoint", "--db", str(db)])
    assert neither.exit_code == 2, neither.output

    both = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(out),
            "--schedule",
            str(schedule),
        ],
    )
    assert both.exit_code == 2, both.output
    assert not out.exists()


def test_cli_schedule_overrides_key_id_but_not_explicit_option(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, _ = _keys(tmp_path)
    schedule = _schedule(
        tmp_path,
        body=(
            '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n'
            'out = "audit-anchor.json"\nkey_id = "scheduled"\n'
        ),
    )

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--schedule",
            str(schedule),
            "--key",
            str(private),
            "--key-id",
            "explicit",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(_plain(result.stdout))["key_id"] == "explicit"
    assert json.loads(_plain(result.stdout))["out"].endswith("audit-anchor.json")


def test_cli_schedule_key_id_falls_back_to_table(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JANUS_AUDIT_KEY_ID", raising=False)
    db = tmp_path / "janus.db"
    _chain(db)
    private, _ = _keys(tmp_path)
    schedule = _schedule(
        tmp_path,
        body=(
            '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n'
            'out = "audit-anchor.json"\nkey_id = "scheduled"\n'
        ),
    )

    result = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--schedule",
            str(schedule),
            "--key",
            str(private),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(_plain(result.stdout))["key_id"] == "scheduled"


def test_loader_rejects_unknown_key(tmp_path: Path) -> None:
    schedule = _schedule(
        tmp_path,
        body=(
            '[audit_checkpoint]\nat = "04:00"\ntimezone = "UTC"\n'
            'out = "a.json"\nkey = "private.pem"\n'
        ),
    )
    with pytest.raises(RetentionScheduleError, match="unknown key"):
        load_audit_checkpoint_schedule(schedule)


def test_legacy_out_path_output_and_payload_are_unchanged(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, _ = _keys(tmp_path)
    anchor = tmp_path / "anchor.json"

    text_run = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(anchor),
            "--key",
            str(private),
            "--key-id",
            "release",
        ],
    )
    assert text_run.exit_code == 0, text_run.output
    signed = json.loads(anchor.read_text(encoding="utf-8"))
    assert _plain(text_run.stdout).splitlines() == [
        f"audit anchor signed: 3 entries, head "
        f"{signed['checkpoint']['head_hash'][:12]} key release -> {anchor}"
    ]

    json_run = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(tmp_path / "second.json"),
            "--key",
            str(private),
            "--key-id",
            "release",
            "--json",
        ],
    )
    assert json_run.exit_code == 0, json_run.output
    assert set(json.loads(_plain(json_run.stdout))) == {
        "algorithm",
        "count",
        "head_hash",
        "head_seq",
        "key_id",
        "out",
        "status",
    }
