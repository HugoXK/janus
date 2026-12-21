"""MCP consensus surprise tool (#935).

``janus_consensus_surprise`` exposes ``analysis.consensus.surprise()`` as one
read-scope tool: it reuses the same publish/observation clocks and serves
``Surprise.to_dict()`` with its ``computed`` provenance marker, so the domain
payload is the CLI ``--json`` document.
Inputs are validated before the core call, so a bool/string/NaN/Infinity actual
or a naive ``as_of`` never reaches the arithmetic and every failure carries a
stable, path-free code through the MCP boundary.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.analysis.consensus import ConsensusStore, surprise
from janus.cli import app
from janus.mcp.auth import AuthorizationError, Authorizer, TokenRegistry
from janus.mcp.server import build_server
from janus.mcp.service import ConsensusToolError, JanusService
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=10)
T1_ISO = T1.isoformat()
LATER_OBSERVED = T0 + timedelta(days=20)
AFTER_BOTH = (T0 + timedelta(days=25)).isoformat()

EXPECTED_KEYS = {
    "entity_id",
    "metric",
    "period",
    "kind",
    "direction",
    "estimate",
    "actual",
    "surprise",
    "surprise_pct",
    "point_id",
    "as_of",
}


def _seed(store: JanusStore) -> None:
    """Baseline published/observed at T0, plus a later snapshot imported late.

    At T1 (T0 + 10 days) the later snapshot is visible on the published clock
    (published T0 + 5d) but not on the observed clock (imported T0 + 20d), so
    ``mode`` decides which estimate answers.
    """

    consensus = ConsensusStore(store)
    consensus.import_snapshot(
        {
            "entity_id": "ACME",
            "source": "manual",
            "published_at": T0.isoformat(),
            "points": [
                {
                    "kind": "estimate",
                    "metric": "eps",
                    "period": "2026Q1",
                    "value": 1.20,
                },
                {
                    "kind": "estimate",
                    "metric": "revenue",
                    "period": "2026Q1",
                    "value": 100.0,
                },
                {
                    "kind": "guidance",
                    "metric": "eps",
                    "period": "2026Q1",
                    "low": 1.15,
                    "high": 1.25,
                },
            ],
        },
        observed_at=T0,
    )
    consensus.import_snapshot(
        {
            "entity_id": "ACME",
            "source": "manual",
            "published_at": (T0 + timedelta(days=5)).isoformat(),
            "points": [
                {
                    "kind": "estimate",
                    "metric": "eps",
                    "period": "2026Q1",
                    "value": 1.30,
                }
            ],
        },
        observed_at=LATER_OBSERVED,
    )


def _authorizer(store: JanusStore, scopes: list[str] | None = None) -> Authorizer:
    scopes = ["read"] if scopes is None else scopes
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "caller", "token": "caller-token", "scopes": scopes}]}
    )
    return Authorizer(store, tokens=registry, caller_token="caller-token")


def _service(store: JanusStore, scopes: list[str] | None = None) -> JanusService:
    return JanusService(store, authorizer=_authorizer(store, scopes))


def _server(store: JanusStore, scopes: list[str] | None = None):
    pytest.importorskip("mcp")
    return build_server(store, authorizer=_authorizer(store, scopes))


def _call(server, name: str, **arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    assert not result.is_error, result
    payload = result.structured_content
    if payload is None:
        return json.loads(result.content[0].text)
    return payload["result"] if set(payload) == {"result"} else payload


@pytest.mark.parametrize(
    ("actual", "direction"),
    [(1.40, "beat"), (1.10, "miss"), (1.30, "inline")],
)
def test_surprise_matches_core_for_beat_miss_and_inline(
    actual: float, direction: str
) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    payload = service.consensus_surprise(
        "ACME", "eps", "2026Q1", actual, T1_ISO
    )
    expected = surprise(
        ConsensusStore(store),
        "ACME",
        as_of=T1,
        metric="eps",
        period="2026Q1",
        actual=actual,
        kind="estimate",
        mode="published",
    ).to_dict()

    assert payload == {**expected, "provenance": "computed"}
    assert set(payload) == EXPECTED_KEYS | {"provenance"}
    assert payload["direction"] == direction
    assert payload["estimate"] == 1.30
    assert payload["actual"] == actual
    assert payload["surprise"] == actual - 1.30
    assert payload["as_of"] == T1_ISO
    assert payload["point_id"]


def test_guidance_uses_the_range_midpoint() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    payload = service.consensus_surprise(
        "ACME", "eps", "2026Q1", 1.25, T1_ISO, kind="guidance"
    )
    expected = surprise(
        ConsensusStore(store),
        "ACME",
        as_of=T1,
        metric="eps",
        period="2026Q1",
        actual=1.25,
        kind="guidance",
        mode="published",
    ).to_dict()

    assert payload == {**expected, "provenance": "computed"}
    assert payload["estimate"] == 1.20
    assert payload["direction"] == "beat"


@pytest.mark.parametrize("actual", [1.40, 1.10, 1.30])
def test_mcp_payload_equals_cli_json(tmp_path, actual: float) -> None:
    db = tmp_path / "janus.sqlite"
    store = JanusStore(str(db))
    _seed(store)
    service = _service(store)

    payload = service.consensus_surprise(
        "ACME", "eps", "2026Q1", actual, T1_ISO
    )
    result = CliRunner().invoke(
        app,
        [
            "consensus",
            "surprise",
            "ACME",
            "--as-of",
            T1_ISO,
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--actual",
            str(actual),
            "--db",
            str(db),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    cli_payload = json.loads(result.stdout)
    without_marker = {k: v for k, v in payload.items() if k != "provenance"}
    assert without_marker == cli_payload
    assert json.dumps(without_marker, sort_keys=True, allow_nan=False) == json.dumps(
        cli_payload, sort_keys=True, allow_nan=False
    )


def test_mcp_tool_returns_the_same_document_as_the_service() -> None:
    pytest.importorskip("mcp")
    store = JanusStore(":memory:")
    _seed(store)
    server = _server(store)

    payload = _call(
        server,
        "janus_consensus_surprise",
        entity_id="ACME",
        metric="eps",
        period="2026Q1",
        actual=1.40,
        as_of=T1_ISO,
    )
    expected = surprise(
        ConsensusStore(store),
        "ACME",
        as_of=T1,
        metric="eps",
        period="2026Q1",
        actual=1.4,
        kind="estimate",
        mode="published",
    ).to_dict()

    assert payload == {**expected, "provenance": "computed"}
    assert set(payload) == EXPECTED_KEYS | {"provenance"}
    assert "error" not in payload


def test_published_and_observed_clocks_answer_differently() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    published = service.consensus_surprise(
        "ACME", "eps", "2026Q1", 1.40, T1_ISO, mode="published"
    )
    observed = service.consensus_surprise(
        "ACME", "eps", "2026Q1", 1.40, T1_ISO, mode="observed"
    )
    assert published["estimate"] == 1.30
    assert observed["estimate"] == 1.20
    assert published["surprise"] == pytest.approx(0.10)
    assert observed["surprise"] == pytest.approx(0.20)

    # Once the observed clock also passes the late import, both modes agree.
    after = service.consensus_surprise(
        "ACME", "eps", "2026Q1", 1.40, AFTER_BOTH, mode="observed"
    )
    assert after["estimate"] == 1.30

    server = _server(store)
    mcp_observed = _call(
        server,
        "janus_consensus_surprise",
        entity_id="ACME",
        metric="eps",
        period="2026Q1",
        actual=1.40,
        as_of=T1_ISO,
        mode="observed",
    )
    assert mcp_observed["estimate"] == 1.20


def test_missing_consensus_is_not_found() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    for kwargs in (
        {"entity_id": "NOPE"},
        {"period": "2099Q1"},
        {"metric": "ebitda"},
    ):
        arguments = {
            "entity_id": "ACME",
            "metric": "eps",
            "period": "2026Q1",
            "actual": 1.40,
            "as_of": T1_ISO,
        }
        arguments.update(kwargs)
        with pytest.raises(ConsensusToolError) as excinfo:
            service.consensus_surprise(**arguments)
        assert excinfo.value.code == "consensus_not_found"

    server = _server(store)
    payload = _call(
        server,
        "janus_consensus_surprise",
        entity_id="ACME",
        metric="eps",
        period="2099Q1",
        actual=1.40,
        as_of=T1_ISO,
    )
    assert payload["error"]["code"] == "consensus_not_found"
    assert "estimate" not in payload


def test_same_instant_disagreement_is_ambiguous() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    for value in (1.20, 1.30):
        consensus.import_snapshot(
            {
                "entity_id": "ACME",
                "source": "manual",
                "published_at": T0.isoformat(),
                "points": [
                    {
                        "kind": "estimate",
                        "metric": "eps",
                        "period": "2026Q1",
                        "value": value,
                    }
                ],
            },
            observed_at=T0,
        )
    service = _service(store)
    with pytest.raises(ConsensusToolError) as excinfo:
        service.consensus_surprise("ACME", "eps", "2026Q1", 1.40, T1_ISO)
    assert excinfo.value.code == "consensus_ambiguous"

    payload = _call(
        _server(store),
        "janus_consensus_surprise",
        entity_id="ACME",
        metric="eps",
        period="2026Q1",
        actual=1.40,
        as_of=T1_ISO,
    )
    assert payload["error"]["code"] == "consensus_ambiguous"
    assert "estimate" not in payload


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": "2026-02-11T00:00:00"},
        {"as_of": "not-a-time"},
        {"as_of": 12345},
        {"mode": "bogus"},
        {"kind": "bogus"},
        {"metric": ""},
        {"metric": "   "},
        {"period": ""},
        {"entity_id": ""},
        {"actual": True},
        {"actual": False},
        {"actual": "1.4"},
        {"actual": float("nan")},
        {"actual": float("inf")},
        {"actual": float("-inf")},
        {"actual": None},
    ],
)
def test_invalid_inputs_are_consensus_input_invalid(
    overrides: dict[str, object],
) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)
    arguments: dict[str, object] = {
        "entity_id": "ACME",
        "metric": "eps",
        "period": "2026Q1",
        "actual": 1.40,
        "as_of": T1_ISO,
    }
    arguments.update(overrides)

    with pytest.raises(ConsensusToolError) as excinfo:
        service.consensus_surprise(**arguments)
    assert excinfo.value.code == "consensus_input_invalid"


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": "2026-02-11T00:00:00"},
        {"as_of": "not-a-time"},
        {"mode": "bogus"},
        {"actual": True},
        {"actual": "1.4"},
        {"actual": float("nan")},
        {"actual": float("inf")},
        {"metric": ""},
        {"period": "   "},
    ],
)
def test_mcp_returns_consensus_input_invalid_without_a_traceback(
    overrides: dict[str, object],
) -> None:
    pytest.importorskip("mcp")
    store = JanusStore(":memory:")
    _seed(store)
    arguments: dict[str, object] = {
        "entity_id": "ACME",
        "metric": "eps",
        "period": "2026Q1",
        "actual": 1.40,
        "as_of": T1_ISO,
    }
    arguments.update(overrides)

    payload = _call(_server(store), "janus_consensus_surprise", **arguments)

    assert payload["error"]["code"] == "consensus_input_invalid"
    assert "estimate" not in payload
    rendered = json.dumps(payload)
    assert "Traceback" not in rendered


def test_write_only_caller_is_denied() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store, scopes=["write"])

    with pytest.raises(AuthorizationError) as excinfo:
        service.consensus_surprise("ACME", "eps", "2026Q1", 1.40, T1_ISO)
    assert excinfo.value.code == "scope_denied"

    payload = _call(
        _server(store, scopes=["write"]),
        "janus_consensus_surprise",
        entity_id="ACME",
        metric="eps",
        period="2026Q1",
        actual=1.40,
        as_of=T1_ISO,
    )
    assert payload["error"]["code"] == "scope_denied"


def test_error_payload_has_no_path_and_no_stack() -> None:
    pytest.importorskip("mcp")
    store = JanusStore(":memory:")
    _seed(store)
    payload = _call(
        _server(store),
        "janus_consensus_surprise",
        entity_id="/home/xuke/private",
        metric="eps",
        period="2026Q1",
        actual=1.40,
        as_of=T1_ISO,
    )

    assert payload["error"]["code"] == "consensus_not_found"
    rendered = json.dumps(payload)
    assert "/home/xuke/private" not in rendered
    assert "<path>" in payload["error"]["message"]
    assert "Traceback" not in rendered


def test_the_tool_is_read_only_and_deterministic() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)
    before = store.connection.execute(
        "SELECT COUNT(*) FROM consensus_point"
    ).fetchone()[0]

    first = service.consensus_surprise("ACME", "eps", "2026Q1", 1.40, T1_ISO)
    second = service.consensus_surprise("ACME", "eps", "2026Q1", 1.40, T1_ISO)

    after = store.connection.execute(
        "SELECT COUNT(*) FROM consensus_point"
    ).fetchone()[0]
    assert first == second
    assert after == before
