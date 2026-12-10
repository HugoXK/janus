"""Vendor entitlement windows, seat limits and the export gate."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.entitlements import (
    EntitlementBook,
    EntitlementError,
    EntitlementInactive,
    load_entitlements,
)
from janus.config import Settings
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _register(**overrides):
    contract = {
        "vendor": "Tiingo",
        "sources": ["tiingo"],
        "valid_from": "2026-01-01T00:00:00+00:00",
        "valid_to": "2027-01-01T00:00:00+00:00",
        "seats": 5,
        "sla_hours": 24,
        "support": "support@tiingo.example",
    }
    contract.update(overrides)
    return {"contracts": [contract]}


def _book(**overrides) -> EntitlementBook:
    return EntitlementBook.from_config(_register(**overrides))


def _write(tmp_path: Path, payload=None) -> Path:
    path = tmp_path / "entitlements.json"
    path.write_text(json.dumps(payload or _register()), encoding="utf-8")
    return path


def test_a_source_is_active_inside_its_window_only() -> None:
    book = _book()
    assert book.contract_for("tiingo", NOW) is not None
    assert book.contract_for("tiingo", datetime(2025, 12, 31, tzinfo=timezone.utc)) is None
    assert book.contract_for("tiingo", datetime(2027, 1, 1, tzinfo=timezone.utc)) is None


def test_an_observation_source_prefix_resolves_to_its_vendor() -> None:
    assert _book().contract_for("tiingo:ACME", NOW) is not None


def test_status_names_active_expired_and_not_yet() -> None:
    book = _book()
    assert book.status(NOW)[0]["state"] == "active"
    assert book.status(datetime(2027, 2, 1, tzinfo=timezone.utc))[0]["state"] == "expired"
    assert book.status(datetime(2025, 1, 1, tzinfo=timezone.utc))[0]["state"] == "not_yet"


def test_seat_usage_is_checked_against_the_contract() -> None:
    book = _book()
    row = book.status(NOW, seats_by_source={"tiingo": 4})[0]
    assert row["seats_used"] == 4
    assert row["seat_ok"] is True
    row = book.status(NOW, seats_by_source={"tiingo": 6})[0]
    assert row["seat_ok"] is False


def test_an_expired_contract_raises_a_named_inactive_error() -> None:
    with pytest.raises(EntitlementInactive) as excinfo:
        _book().require("tiingo", datetime(2027, 2, 1, tzinfo=timezone.utc))
    assert "tiingo" in str(excinfo.value)


def test_overlapping_windows_for_one_source_are_refused() -> None:
    payload = {
        "contracts": [
            _register()["contracts"][0],
            {
                "vendor": "Tiingo renewal",
                "sources": ["tiingo"],
                "valid_from": "2026-12-01T00:00:00+00:00",
                "valid_to": "2027-12-01T00:00:00+00:00",
            },
        ]
    }
    with pytest.raises(EntitlementError) as excinfo:
        EntitlementBook.from_config(payload)
    assert "overlap" in str(excinfo.value)


def test_naive_or_reversed_windows_are_refused() -> None:
    with pytest.raises(EntitlementError):
        _book(valid_from="2026-01-01T00:00:00")
    with pytest.raises(EntitlementError):
        _book(valid_to="2025-01-01T00:00:00+00:00")


def test_a_string_sources_field_is_refused() -> None:
    with pytest.raises(EntitlementError):
        EntitlementBook.from_config(
            {
                "contracts": [
                    {
                        "vendor": "X",
                        "sources": "tiingo",
                        "valid_from": "2026-01-01T00:00:00+00:00",
                        "valid_to": "2027-01-01T00:00:00+00:00",
                    }
                ]
            }
        )


def test_the_file_digest_is_stable_and_content_addressed(tmp_path: Path) -> None:
    first = EntitlementBook.from_file(_write(tmp_path))
    second = EntitlementBook.from_file(_write(tmp_path))
    assert first.digest == second.digest
    assert len(first.digest) == 64


def test_load_entitlements_accepts_a_path_or_inline_object(tmp_path: Path) -> None:
    path = _write(tmp_path)
    from_path = load_entitlements(Settings(data={"entitlements": str(path)}))
    inline = load_entitlements(Settings(data={"entitlements": _register()}))
    assert from_path is not None and inline is not None
    assert from_path.contract_for("tiingo", NOW) is not None
    assert inline.contract_for("tiingo", NOW) is not None
    assert load_entitlements(Settings()) is None


def test_the_cli_reports_an_active_contract(tmp_path: Path) -> None:
    path = _write(tmp_path)
    result = runner.invoke(
        app,
        [
            "license",
            "entitlements",
            "--file",
            str(path),
            "--as-of",
            NOW.isoformat(),
            "--seat",
            "tiingo=6",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    payload = json.loads(result.output)
    row = payload["contracts"][0]
    assert row["state"] == "active"
    assert row["seat_ok"] is False
    assert payload["digest"] == EntitlementBook.from_file(path).digest


def test_the_cli_single_source_exits_one_when_expired(tmp_path: Path) -> None:
    path = _write(tmp_path)
    result = runner.invoke(
        app,
        [
            "license",
            "entitlement",
            "tiingo",
            "--file",
            str(path),
            "--as-of",
            "2027-02-01T00:00:00+00:00",
        ],
    )
    assert result.exit_code == 1
    assert "state=expired" in result.output


def test_the_cli_refuses_a_naive_as_of(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "license",
            "entitlement",
            "tiingo",
            "--file",
            str(_write(tmp_path)),
            "--as-of",
            "2026-06-01T00:00:00",
        ],
    )
    assert result.exit_code == 2


def _observation(obs_id: str, source: str) -> Observation:
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=ObservationKind.price,
        source=source,
        published_at=NOW - timedelta(days=1),
        value={"close": 100.0},
        raw_hash=f"hash:{obs_id}",
    )


def _config(tmp_path: Path, entitlements: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        "[data]\nentitlements = " + json.dumps(str(entitlements)) + "\n",
        encoding="utf-8",
    )
    return path


def test_an_expired_contract_blocks_an_otherwise_allowed_export(
    monkeypatch, tmp_path: Path
) -> None:
    register = _write(
        tmp_path,
        {
            "contracts": [
                {
                    "vendor": "SEC",
                    "sources": ["sec_edgar"],
                    "valid_from": "2025-01-01T00:00:00+00:00",
                    "valid_to": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_CONFIG", str(_config(tmp_path, register)))

    db = tmp_path / "store.db"
    store = JanusStore(db)
    store.insert_observation(_observation("sec:ACME", "sec_edgar"))

    out = tmp_path / "export.jsonl"
    result = runner.invoke(
        app,
        [
            "retention",
            "export",
            "ACME",
            "--as-of",
            NOW.isoformat(),
            "--out",
            str(out),
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 1
    assert "entitlement_inactive" in result.output
    assert not out.exists()


def test_an_active_contract_leaves_an_allowed_export_alone(
    monkeypatch, tmp_path: Path
) -> None:
    register = _write(
        tmp_path,
        {
            "contracts": [
                {
                    "vendor": "SEC",
                    "sources": ["sec_edgar"],
                    "valid_from": "2025-01-01T00:00:00+00:00",
                    "valid_to": "2027-01-01T00:00:00+00:00",
                    "seats": 10,
                }
            ]
        },
    )
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_CONFIG", str(_config(tmp_path, register)))

    db = tmp_path / "store.db"
    store = JanusStore(db)
    store.insert_observation(_observation("sec:ACME", "sec_edgar"))

    out = tmp_path / "export.jsonl"
    result = runner.invoke(
        app,
        [
            "retention",
            "export",
            "ACME",
            "--as-of",
            NOW.isoformat(),
            "--out",
            str(out),
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    assert out.exists()


def test_without_a_register_the_export_gate_is_unchanged(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_CONFIG", str(tmp_path / "missing.toml"))

    db = tmp_path / "store.db"
    store = JanusStore(db)
    store.insert_observation(_observation("sec:ACME", "sec_edgar"))
    out = tmp_path / "export.jsonl"
    result = runner.invoke(
        app,
        [
            "retention",
            "export",
            "ACME",
            "--as-of",
            NOW.isoformat(),
            "--out",
            str(out),
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr


def test_a_denied_posture_still_wins_over_an_active_contract(
    monkeypatch, tmp_path: Path
) -> None:
    register = _write(
        tmp_path,
        {
            "contracts": [
                {
                    "vendor": "Tiingo",
                    "sources": ["tiingo"],
                    "valid_from": "2025-01-01T00:00:00+00:00",
                    "valid_to": "2027-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_CONFIG", str(_config(tmp_path, register)))
    db = tmp_path / "store.db"
    store = JanusStore(db)
    store.insert_observation(_observation("tiingo:ACME", "tiingo"))
    out = tmp_path / "export.jsonl"
    result = runner.invoke(
        app,
        [
            "retention",
            "export",
            "ACME",
            "--as-of",
            NOW.isoformat(),
            "--out",
            str(out),
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 1
    assert "license_export_denied" in result.output
    assert not out.exists()
