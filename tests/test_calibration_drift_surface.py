"""The CLI and MCP surfaces for the calibration-drift report (#1134)."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.drift import build_drift_report
from janus.mcp.auth import Authorizer, TokenRegistry
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from tests.test_calibration_drift_dashboard import AS_OF, _settled_store

runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
OPTIONS = ("--window-days", "120", "--baseline-days", "200", "--min-samples", "5")


def _plain(text: str) -> str:
    return _ANSI.sub("", text)


def _fixture(db: Path) -> None:
    _settled_store(path=str(db)).close()


def _drift(db: Path, *extra: str):
    return runner.invoke(
        app,
        ["review", "drift", "--db", str(db), "--as-of", AS_OF.isoformat(), *OPTIONS, *extra],
    )


def _expected(db: Path) -> dict:
    points, skipped = JanusService(JanusStore(str(db)))._drift_points(AS_OF, None)
    return build_drift_report(
        points, as_of=AS_OF, window_days=120, baseline_days=200, min_samples=5,
        skipped_non_probabilistic=skipped,
    ).to_dict()


def test_cli_json_equals_engine_report_and_is_deterministic(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _fixture(db)
    first, second = _drift(db, "--json"), _drift(db, "--json")
    assert first.exit_code == 0, first.output
    assert first.stdout == second.stdout
    payload = json.loads(first.stdout)
    assert payload == _expected(db)
    assert payload["status"] == "degraded" and payload["digest"]
    human = _drift(db)
    assert human.exit_code == 0, human.output
    text = _plain(human.stdout)
    for value in (payload["status"], payload["as_of"], payload["digest"], "brier"):
        assert value in text


def test_regime_map_cohorts_and_unmapped_count(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _fixture(db)
    points, _ = JanusService(JanusStore(str(db)))._drift_points(AS_OF, None)
    visible = {
        p.prediction_id for p in points
        if AS_OF - timedelta(days=320) < p.realized_at <= AS_OF
    }
    path = tmp_path / "regimes.json"
    path.write_text(json.dumps({pid: "risk-on" for pid in sorted(visible)[:-2]}), "utf-8")
    payload = json.loads(_drift(db, "--regime-map", str(path), "--json").stdout)
    assert payload["missing_regime"] >= 2
    assert any(row["kind"] == "regime" and row["label"] == "risk-on"
               for row in payload["slices"])
    bare = json.loads(_drift(db, "--json").stdout)
    assert not any(row["kind"] == "regime" for row in bare["slices"])
    assert bare["regime_source"] == "caller-supplied"


def test_short_history_is_exit_3_and_names_shortfall(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    JanusStore(str(db)).close()
    result = runner.invoke(
        app, ["review", "drift", "--db", str(db), "--as-of", AS_OF.isoformat()]
    )
    assert result.exit_code == 3
    stderr = _plain(result.stderr)
    assert "insufficient settled history" in stderr and "need=20" in stderr


def test_bad_options_and_unknown_regime_ids_are_exit_2(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _fixture(db)
    bad = _drift(db, "--threshold", "brier=oops")
    assert bad.exit_code == 2
    assert "--threshold" in _plain(bad.stderr) and "brier" in _plain(bad.stderr)
    naive = runner.invoke(
        app, ["review", "drift", "--db", str(db), "--as-of", "2026-01-27T00:00:00"]
    )
    assert naive.exit_code == 2 and "--as-of" in _plain(naive.stderr)
    path = tmp_path / "regimes.json"
    path.write_text(json.dumps({"ghost-id": "risk-on"}), encoding="utf-8")
    unknown = _drift(db, "--regime-map", str(path))
    assert unknown.exit_code == 2
    assert "--regime-map" in _plain(unknown.stderr) and "ghost-id" in _plain(unknown.stderr)


def _server(store: JanusStore):
    pytest.importorskip("mcp")
    tokens = TokenRegistry.from_mapping(
        {"callers": [{"id": "reader", "token": "reader-token", "scopes": ["read"]}]}
    )
    from janus.mcp.server import build_server

    return build_server(store, authorizer=Authorizer(store, tokens=tokens, caller_token="reader-token"))


def _call(server, **arguments):
    result = asyncio.run(server.call_tool("janus_calibration_drift", arguments))
    assert not result.is_error, result
    payload = result.structured_content
    if payload is None:
        return json.loads(result.content[0].text)
    return payload["result"] if set(payload) == {"result"} else payload


def test_mcp_returns_same_report_and_requires_as_of(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _fixture(db)
    cli = json.loads(_drift(db, "--json").stdout)
    store = JanusStore(str(db))
    server = _server(store)
    tool = next(t for t in asyncio.run(server.list_tools())
                if t.name == "janus_calibration_drift")
    schema = getattr(tool, "input_schema", None) or tool.inputSchema
    assert "as_of" in schema["required"]
    payload = _call(
        server, as_of=AS_OF.isoformat(),
        window_days=120, baseline_days=200, min_samples=5,
    )
    assert payload.pop("provenance") == "computed"
    assert payload == cli
    error = _call(server, as_of=AS_OF.isoformat(), regime_map={"ghost-id": "risk-on"})
    assert error["error"]["code"] == "invalid_regime_map"
    assert "ghost-id" in error["error"]["message"]
    store.close()
