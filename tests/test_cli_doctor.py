"""The first-run diagnosis command (#836).

The console reads feature vectors, not raw observations, so "the store has rows"
and "the desk can draw" are two different states. ``janus doctor`` has to name
both, and it has to say why a fresh console shows an empty desk instead of a
sample.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from typer.testing import CliRunner

from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()
CUT = datetime(2026, 1, 2, tzinfo=timezone.utc)
CUT_ISO = "2026-01-02T00:00:00+00:00"


def test_doctor_names_the_two_state_machines(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("JANUS_API_TOKEN", raising=False)
    path = tmp_path / "janus.db"

    result = runner.invoke(app, ["doctor", "--db", str(path), "--as-of", CUT_ISO])

    assert result.exit_code == 0, result.output
    assert "observations:  0" in result.output
    assert "panel:market: not materialized" in result.output
    assert "panel:sector: not materialized" in result.output
    assert "janus quickstart --serve --real" in result.output
    assert "sample fixtures are opt-in and labelled" in result.output
    assert "api auth:      token generated at janus serve start" in result.output


def test_doctor_says_the_console_is_ready_when_both_panels_exist(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    try:
        features = FeatureStore(store)
        features.materialize("panel:market", CUT, {"regime": "risk-on"})
        features.materialize("panel:sector", CUT, {"benchmark": "SPY"})
    finally:
        store.close()

    result = runner.invoke(app, ["doctor", "--db", str(path), "--as-of", CUT_ISO])

    assert result.exit_code == 0, result.output
    assert "panel:market: materialized" in result.output
    assert "panel:sector: materialized" in result.output
    assert "console:       ready at this cut" in result.output
    assert "To write the panels" not in result.output


def test_doctor_names_the_env_token_mode_without_printing_it(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_API_TOKEN", "do-not-print-this")
    path = tmp_path / "janus.db"

    result = runner.invoke(app, ["doctor", "--db", str(path), "--as-of", CUT_ISO])

    assert result.exit_code == 0, result.output
    assert "JANUS_API_TOKEN is set" in result.output
    assert "do-not-print-this" not in result.output


def test_doctor_reports_a_materialized_panel(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    try:
        digest = FeatureStore(store).materialize(
            "panel:market", CUT, {"regime": "risk-on"}
        )
    finally:
        store.close()

    result = runner.invoke(app, ["doctor", "--db", str(path), "--as-of", CUT_ISO])

    assert result.exit_code == 0, result.output
    assert "panel:market: materialized" in result.output
    assert digest in result.output
    assert "panel:sector: not materialized" in result.output
    assert "console:       an empty desk until the missing panel" in result.output


def test_doctor_separates_rows_from_materialization(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    try:
        store.insert_observation(
            Observation(
                id="price-1",
                entity_id="ACME",
                kind=ObservationKind.price,
                source="test",
                published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                value={"close": 10.0},
                raw_hash="0" * 64,
            )
        )
    finally:
        store.close()

    result = runner.invoke(app, ["doctor", "--db", str(path), "--as-of", CUT_ISO])

    assert result.exit_code == 0, result.output
    assert "observations:  1" in result.output
    assert "entities:      1" in result.output
    assert "latest_row:    2026-01-01T00:00:00+00:00" in result.output
    assert "panel:market: not materialized" in result.output
    # The rows exist, so the fix is materialization, not more ingestion.
    assert "janus ingest" not in result.output
    assert "janus features materialize --from-store --entity-id panel:market" in result.output
    assert "--as-of 2026-01-01T00:00:00+00:00" in result.output


def test_doctor_json_is_machine_readable(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    try:
        digest = FeatureStore(store).materialize(
            "panel:market", CUT, {"regime": "risk-on"}
        )
    finally:
        store.close()

    result = runner.invoke(
        app, ["doctor", "--db", str(path), "--as-of", CUT_ISO, "--json"]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["as_of"] == CUT_ISO
    assert payload["panels"]["panel:market"] == {
        "as_of": CUT_ISO,
        "features_hash": digest,
    }
    assert payload["panels"]["panel:sector"] is None
    assert payload["data_extra"]["name"] == "yfinance"
    assert payload["serve_auth"] in {"env", "generated"}


_DSN = "postgresql://u:hunter2@db.example:5432/janus"
_REDACTED_DSN = "postgresql://db.example:5432/janus"


def test_doctor_redacts_a_configured_dsn_password(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_DSN", _DSN)

    def fake_open_store(_db: object) -> JanusStore:
        return JanusStore(tmp_path / "fake.db")

    monkeypatch.setattr("janus.cli._open_store", fake_open_store)

    text = runner.invoke(app, ["doctor", "--as-of", CUT_ISO])
    assert text.exit_code == 0, text.output
    assert f"database:      {_REDACTED_DSN}" in text.output
    assert "db.example:5432" in text.output
    assert "hunter2" not in text.output
    assert _DSN not in text.output

    payload = runner.invoke(app, ["doctor", "--as-of", CUT_ISO, "--json"])
    assert payload.exit_code == 0, payload.output
    data = json.loads(payload.output)
    assert data["database"] == _REDACTED_DSN
    assert "db.example:5432" in payload.output
    assert "hunter2" not in payload.output
    assert _DSN not in payload.output


def test_doctor_keeps_an_explicit_db_verbatim_with_a_dsn_configured(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_DSN", _DSN)
    path = tmp_path / "janus.db"

    text = runner.invoke(app, ["doctor", "--db", str(path), "--as-of", CUT_ISO])
    assert text.exit_code == 0, text.output
    assert f"database:      {path}" in text.output
    assert "hunter2" not in text.output

    payload = runner.invoke(
        app, ["doctor", "--db", str(path), "--as-of", CUT_ISO, "--json"]
    )
    assert payload.exit_code == 0, payload.output
    assert json.loads(payload.output)["database"] == str(path)
    assert "hunter2" not in payload.output


def test_doctor_treats_a_blank_api_token_as_generated(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_API_TOKEN", " ")
    path = tmp_path / "janus.db"

    text = runner.invoke(app, ["doctor", "--db", str(path), "--as-of", CUT_ISO])
    assert text.exit_code == 0, text.output
    assert (
        "api auth:      token generated at janus serve start, printed once"
        in text.output
    )

    payload = runner.invoke(
        app, ["doctor", "--db", str(path), "--as-of", CUT_ISO, "--json"]
    )
    assert payload.exit_code == 0, payload.output
    assert json.loads(payload.output)["serve_auth"] == "generated"


def test_doctor_reports_a_non_blank_api_token_as_env_in_json(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_API_TOKEN", "do-not-print-this")
    path = tmp_path / "janus.db"

    payload = runner.invoke(
        app, ["doctor", "--db", str(path), "--as-of", CUT_ISO, "--json"]
    )
    assert payload.exit_code == 0, payload.output
    assert json.loads(payload.output)["serve_auth"] == "env"
    assert "do-not-print-this" not in payload.output
