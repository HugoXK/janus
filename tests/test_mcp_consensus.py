"""MCP consensus latest and revision tools (#933).

Both tools reuse the core ``ConsensusStore.require()`` / ``revision()`` rules
and return the same rows/documents as the CLI (plus the MCP ``provenance``
marker), with stable typed errors:
missing consensus, same-stamp ambiguity, insufficient revision history and
invalid inputs. They are read-scope only and take no path argument.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.analysis.consensus import ConsensusStore, revision
from janus.cli import app
from janus.mcp.auth import AuthorizationError, Authorizer, TokenRegistry
from janus.mcp.limits import InputBoundsError
from janus.mcp.server import build_server
from janus.mcp.service import ConsensusToolError, JanusService
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=10)
T1_ISO = T1.isoformat()
LATER_OBSERVED = T0 + timedelta(days=20)
AFTER_BOTH = (T0 + timedelta(days=25)).isoformat()
runner = CliRunner()


def _seed(store: JanusStore) -> None:
    consensus = ConsensusStore(store)
    consensus.import_snapshot(
        {
            "entity_id": "ACME",
            "source": "manual",
            "published_at": T0.isoformat(),
            "points": [
                {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": 1.20},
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
                {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": 1.30},
                {
                    "kind": "estimate",
                    "metric": "revenue",
                    "period": "2026Q1",
                    "value": 110.0,
                },
                {
                    "kind": "guidance",
                    "metric": "eps",
                    "period": "2026Q1",
                    "low": 1.25,
                    "high": 1.35,
                },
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


def test_latest_pages_the_require_order_and_matches_cli_rows(tmp_path) -> None:
    db = tmp_path / "janus.sqlite"
    store = JanusStore(str(db))
    _seed(store)
    service = _service(store)

    all_rows = service.consensus_latest("ACME", T1_ISO)
    assert set(all_rows) == {
        "entity_id",
        "requested_as_of",
        "mode",
        "rows",
        "limit",
        "offset",
        "returned",
        "has_more",
        "provenance",
    }
    assert all_rows["provenance"] == "stored"
    assert all_rows["requested_as_of"] == T1_ISO
    assert all_rows["mode"] == "published"
    assert all_rows["offset"] == 0
    assert all_rows["returned"] == len(all_rows["rows"])
    assert all_rows["has_more"] is False
    core_rows = [
        point.to_dict()
        for point in ConsensusStore(store).require("ACME", as_of=T1)
    ]
    assert all_rows["rows"] == core_rows
    assert [row["metric"] + "/" + row["kind"] for row in all_rows["rows"]] == [
        "eps/estimate",
        "eps/guidance",
        "revenue/estimate",
    ]

    result = runner.invoke(
        app,
        [
            "consensus",
            "show",
            "ACME",
            "--as-of",
            T1_ISO,
            "--db",
            str(db),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == all_rows["rows"]

    page = service.consensus_latest("ACME", T1_ISO, limit=2, offset=0)
    assert [row["metric"] + "/" + row["kind"] for row in page["rows"]] == [
        "eps/estimate",
        "eps/guidance",
    ]
    assert page["limit"] == 2
    assert page["returned"] == 2
    assert page["has_more"] is True
    tail = service.consensus_latest("ACME", T1_ISO, limit=2, offset=2)
    assert tail["returned"] == 1
    assert tail["has_more"] is False
    assert tail["rows"][0]["metric"] == "revenue"
    beyond = service.consensus_latest("ACME", T1_ISO, limit=2, offset=10)
    assert beyond["rows"] == []
    assert beyond["returned"] == 0
    assert beyond["has_more"] is False


def test_latest_filters_and_published_vs_observed_clocks() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    published = service.consensus_latest("ACME", T1_ISO)
    observed = service.consensus_latest("ACME", T1_ISO, mode="observed")
    published_eps = [row for row in published["rows"] if row["metric"] == "eps"]
    observed_eps = [row for row in observed["rows"] if row["metric"] == "eps"]
    assert published_eps[0]["value"] == 1.30
    assert observed_eps[0]["value"] == 1.20
    assert observed["requested_as_of"] == T1_ISO
    assert observed["mode"] == "observed"

    filtered = service.consensus_latest(
        "ACME", T1_ISO, metric="revenue", kind="estimate", period="2026Q1"
    )
    assert [row["metric"] for row in filtered["rows"]] == ["revenue"]
    assert filtered["rows"][0]["value"] == 110.0

    # Once the observed clock passes the late import, both modes agree.
    after = service.consensus_latest("ACME", AFTER_BOTH, mode="observed")
    after_eps = [row for row in after["rows"] if row["metric"] == "eps"]
    assert after_eps[0]["value"] == 1.30


def test_latest_missing_and_ambiguous_are_typed() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    for kwargs in (
        {"entity_id": "NOPE"},
        {"period": "2099Q1"},
        {"metric": "ebitda"},
    ):
        arguments: dict[str, object] = {"entity_id": "ACME", "as_of": T1_ISO}
        arguments.update(kwargs)
        with pytest.raises(ConsensusToolError) as excinfo:
            service.consensus_latest(**arguments)  # type: ignore[arg-type]
        assert excinfo.value.code == "consensus_not_found"

    before_any = (T0 - timedelta(days=1)).isoformat()
    with pytest.raises(ConsensusToolError) as excinfo:
        service.consensus_latest("ACME", before_any)
    assert excinfo.value.code == "consensus_not_found"

    payload = _call(
        _server(store),
        "janus_consensus_latest",
        entity_id="ACME",
        as_of=T1_ISO,
        period="2099Q1",
    )
    assert payload["error"]["code"] == "consensus_not_found"
    assert "rows" not in payload
    rendered = json.dumps(payload["error"])
    assert "Traceback" not in rendered

    ambiguous_store = JanusStore(":memory:")
    consensus = ConsensusStore(ambiguous_store)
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
    with pytest.raises(ConsensusToolError) as excinfo:
        _service(ambiguous_store).consensus_latest("ACME", T1_ISO)
    assert excinfo.value.code == "consensus_ambiguous"
    payload = _call(
        _server(ambiguous_store),
        "janus_consensus_latest",
        entity_id="ACME",
        as_of=T1_ISO,
    )
    assert payload["error"]["code"] == "consensus_ambiguous"


def test_revision_matches_core_and_cli_bytes(tmp_path) -> None:
    db = tmp_path / "janus.sqlite"
    store = JanusStore(str(db))
    _seed(store)
    payload = _service(store).consensus_revision(
        "ACME", "eps", "2026Q1", T1_ISO
    )
    expected = revision(
        ConsensusStore(store),
        "ACME",
        as_of=T1,
        metric="eps",
        period="2026Q1",
    ).to_dict()
    assert payload == {**expected, "provenance": "stored"}
    assert set(payload) == {
        "entity_id",
        "metric",
        "period",
        "kind",
        "direction",
        "previous",
        "current",
        "change",
        "change_pct",
        "previous_id",
        "current_id",
        "as_of",
        "provenance",
    }
    assert payload["previous"] == 1.20
    assert payload["current"] == 1.30
    assert payload["direction"] == "up"
    assert payload["as_of"] == T1_ISO

    result = runner.invoke(
        app,
        [
            "consensus",
            "revision",
            "ACME",
            "--as-of",
            T1_ISO,
            "--metric",
            "eps",
            "--period",
            "2026Q1",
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

    # At T1 the observed clock has seen only the first snapshot.
    with pytest.raises(ConsensusToolError) as excinfo:
        _service(store).consensus_revision(
            "ACME", "eps", "2026Q1", T1_ISO, mode="observed"
        )
    assert excinfo.value.code == "consensus_history_insufficient"
    observed = _service(store).consensus_revision(
        "ACME", "eps", "2026Q1", AFTER_BOTH, mode="observed"
    )
    assert observed["current"] == 1.30


def test_revision_history_insufficient_and_errors() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    early = (T0 + timedelta(days=1)).isoformat()
    with pytest.raises(ConsensusToolError) as excinfo:
        service.consensus_revision("ACME", "eps", "2026Q1", early)
    assert excinfo.value.code == "consensus_history_insufficient"

    payload = _call(
        _server(store),
        "janus_consensus_revision",
        entity_id="ACME",
        metric="eps",
        period="2026Q1",
        as_of=early,
    )
    assert payload["error"]["code"] == "consensus_history_insufficient"

    payload = _call(
        _server(store),
        "janus_consensus_revision",
        entity_id="ACME",
        metric="eps",
        period="2026Q1",
        as_of="2026-02-01T00:00:00",
    )
    assert payload["error"]["code"] == "consensus_input_invalid"
    assert "/" not in payload["error"]["message"]
    assert "Traceback" not in json.dumps(payload["error"])


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": "2026-02-11T00:00:00"},
        {"as_of": "not-a-time"},
        {"as_of": 12345},
        {"mode": "bogus"},
        {"entity_id": ""},
        {"entity_id": "   "},
        {"period": ""},
        {"metric": "   "},
    ],
)
def test_latest_invalid_inputs_are_typed(overrides: dict[str, object]) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    arguments: dict[str, object] = {"entity_id": "ACME", "as_of": T1_ISO}
    arguments.update(overrides)
    with pytest.raises(ConsensusToolError) as excinfo:
        _service(store).consensus_latest(**arguments)  # type: ignore[arg-type]
    assert excinfo.value.code == "consensus_input_invalid"

    if isinstance(arguments.get("as_of"), str):
        payload = _call(
            _server(store),
            "janus_consensus_latest",
            **arguments,
        )
        assert payload["error"]["code"] == "consensus_input_invalid"


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": "2026-02-11T00:00:00"},
        {"as_of": "not-a-time"},
        {"mode": "bogus"},
        {"entity_id": ""},
        {"metric": ""},
        {"period": "   "},
        {"kind": "bogus"},
    ],
)
def test_revision_invalid_inputs_are_typed(overrides: dict[str, object]) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    arguments: dict[str, object] = {
        "entity_id": "ACME",
        "metric": "eps",
        "period": "2026Q1",
        "as_of": T1_ISO,
    }
    arguments.update(overrides)
    with pytest.raises(ConsensusToolError) as excinfo:
        _service(store).consensus_revision(**arguments)  # type: ignore[arg-type]
    assert excinfo.value.code == "consensus_input_invalid"


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"limit": 0}, "limit_out_of_range"),
        ({"limit": -1}, "limit_out_of_range"),
        ({"limit": 100001}, "limit_out_of_range"),
        ({"limit": True}, "limit_out_of_range"),
        ({"limit": "5"}, "limit_out_of_range"),
        ({"offset": -1}, "offset_out_of_range"),
        ({"offset": "1"}, "offset_out_of_range"),
        ({"offset": True}, "offset_out_of_range"),
    ],
)
def test_latest_bounds_refuse_without_clamping(kwargs: dict, code: str) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    with pytest.raises(InputBoundsError) as excinfo:
        _service(store).consensus_latest("ACME", T1_ISO, **kwargs)
    assert excinfo.value.code == code

    # The MCP schema coerces bool/int-like strings to int; the service still
    # refuses non-int values before any store access.
    if not isinstance(next(iter(kwargs.values())), (bool, str)):
        payload = _call(
            _server(store),
            "janus_consensus_latest",
            entity_id="ACME",
            as_of=T1_ISO,
            **kwargs,
        )
        assert payload["error"]["code"] == code


def test_write_only_scope_is_denied_for_both_tools() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store, scopes=["write"])
    with pytest.raises(AuthorizationError) as excinfo:
        service.consensus_latest("ACME", T1_ISO)
    assert excinfo.value.code == "scope_denied"
    with pytest.raises(AuthorizationError) as excinfo:
        service.consensus_revision("ACME", "eps", "2026Q1", T1_ISO)
    assert excinfo.value.code == "scope_denied"

    server = _server(store, scopes=["write"])
    latest = _call(
        server, "janus_consensus_latest", entity_id="ACME", as_of=T1_ISO
    )
    assert latest["error"]["code"] == "scope_denied"
    revision_payload = _call(
        server,
        "janus_consensus_revision",
        entity_id="ACME",
        metric="eps",
        period="2026Q1",
        as_of=T1_ISO,
    )
    assert revision_payload["error"]["code"] == "scope_denied"
