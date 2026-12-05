"""#492: the four remaining list tools return one bounded page (#422's convention).

``janus_thesis_list``, ``janus_forecast_list``, ``janus_persona_list`` and
``janus_universe_members`` used to serialise the whole table, so the threat-model
row for resource exhaustion was true of the boundary and false of four
documented tools. These tests pin the one convention the boundary already had
(``page_payload``), the bound at the service layer (a direct ``JanusService``
call gets the same page and the same refusal), and that the page is a SQL
``LIMIT``/``OFFSET`` rather than a slice of a fully materialised table.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from janus.mcp.auth import AuthorizationError, Authorizer, TokenRegistry
from janus.mcp.limits import DEFAULT_LIMIT, MAX_LIMIT, InputBoundsError
from janus.mcp.server import build_server
from janus.mcp.service import JanusService
from janus.memory.models import Persona, Prediction, Thesis
from janus.memory.security_master import Membership, Security, SecurityMaster
from janus.memory.store import JanusStore

CREATED = datetime(2026, 1, 1, tzinfo=timezone.utc)
AS_OF = "2026-01-03T00:00:00+00:00"
PAGE_KEYS = {"rows", "limit", "offset", "returned", "has_more"}
CROWD = 5000


def _authorizer(store: JanusStore, scopes: tuple[str, ...] = ("read",)) -> Authorizer:
    registry = TokenRegistry.from_mapping(
        {
            "callers": [
                {"id": "reader", "token": "reader-token", "scopes": list(scopes)},
            ]
        }
    )
    return Authorizer(store, tokens=registry, caller_token="reader-token")


def _service(store: JanusStore, scopes: tuple[str, ...] = ("read",)) -> JanusService:
    return JanusService(store, authorizer=_authorizer(store, scopes))


def _server(store: JanusStore, scopes: tuple[str, ...] = ("read",)):
    pytest.importorskip("mcp")
    return build_server(store, authorizer=_authorizer(store, scopes))


def _call(server, name: str, **arguments):
    """Call one MCP tool and return the payload FastMCP wraps in ``result``."""

    result = asyncio.run(server.call_tool(name, arguments))
    assert not result.is_error, result
    payload = result.structured_content
    # FastMCP unwraps a dict return into structured content; a bare list comes
    # back under "result". Normalise both so a call reads the same either way.
    return payload["result"] if set(payload) == {"result"} else payload


def _theses(count: int, *, identical_created_at: bool = False) -> JanusStore:
    store = JanusStore(":memory:")
    for index in range(count):
        created = CREATED if identical_created_at else CREATED + timedelta(minutes=index)
        store.insert_thesis(
            Thesis(
                id=f"thesis-{index:04d}",
                entity_id=f"E{index:04d}",
                horizon="1M",
                statement=f"thesis {index}",
                created_at=created,
                as_of=CREATED,
            )
        )
    return store


def _forecasts(count: int, *, identical_created_at: bool = False) -> JanusStore:
    store = _theses(1)
    for index in range(count):
        created = CREATED if identical_created_at else CREATED + timedelta(minutes=index)
        store.insert_prediction(
            Prediction(
                id=f"prediction-{index:04d}",
                thesis_id="thesis-0000",
                target="direction",
                horizon="1M",
                probability=0.5,
                model_version="logit-v1",
                features_hash=f"features-{index}",
                created_at=created,
                as_of=CREATED,
            )
        )
    return store


def _personas(count: int, *, identical_created_at: bool = False) -> JanusStore:
    store = JanusStore(":memory:")
    for index in range(count):
        created = CREATED if identical_created_at else CREATED + timedelta(minutes=index)
        store.insert_persona(
            Persona(
                id=f"persona-{index:04d}",
                name=f"persona {index}",
                profile={},
                weights={},
                created_at=created,
            )
        )
    return store


def _universe(count: int, *, identical_valid_from: bool = False) -> JanusStore:
    store = JanusStore(":memory:")
    master = SecurityMaster(store)
    for index in range(count):
        symbol = "SAME" if identical_valid_from else f"S{index:04d}"
        valid_from = CREATED if identical_valid_from else CREATED + timedelta(minutes=index)
        security = Security(
            id=f"security-{index:04d}",
            entity_id=f"E{index:04d}",
            symbol=symbol,
            valid_from=valid_from,
        )
        master.add_security(security)
        master.add_membership(
            Membership(
                universe="SP500",
                security_id=security.id,
                valid_from=valid_from,
            )
        )
    return store


# --- AC1: five tools, one envelope ------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("janus_thesis_list", {}),
        ("janus_forecast_list", {}),
        ("janus_persona_list", {}),
        ("janus_entity_list", {}),
        ("janus_universe_members", {"universe": "SP500", "as_of": AS_OF}),
    ],
)
def test_every_row_list_tool_returns_the_page_envelope(tool: str, arguments: dict) -> None:
    payload = _call(_server(JanusStore(":memory:")), tool, **arguments)

    assert set(payload) == PAGE_KEYS
    assert payload == {
        "rows": [],
        "limit": DEFAULT_LIMIT,
        "offset": 0,
        "returned": 0,
        "has_more": False,
    }


def test_the_envelope_applies_the_page_it_was_asked_for() -> None:
    payload = _call(_server(_theses(3)), "janus_thesis_list", limit=2, offset=1)

    assert payload["limit"] == 2
    assert payload["offset"] == 1
    assert payload["returned"] == 2
    assert payload["has_more"] is True
    assert [row["id"] for row in payload["rows"]] == ["thesis-0001", "thesis-0000"]


# --- AC3: the page is one bounded SQL read ----------------------------------


def test_a_page_costs_one_bounded_query() -> None:
    store = _theses(CROWD)
    statements: list[str] = []
    store.connection.set_trace_callback(statements.append)

    rows = _service(store).list_theses()

    store.connection.set_trace_callback(None)
    assert len(rows) == DEFAULT_LIMIT
    selects = [sql for sql in statements if "FROM thesis" in sql]
    assert len(selects) == 1
    assert "LIMIT" in selects[0].upper()


def test_a_second_page_is_a_second_bounded_query() -> None:
    store = _theses(CROWD)
    statements: list[str] = []
    service = _service(store)
    store.connection.set_trace_callback(statements.append)

    rows = service.list_theses(limit=10, offset=CROWD - 3)

    store.connection.set_trace_callback(None)
    assert len(rows) == 3
    assert len([sql for sql in statements if "FROM thesis" in sql]) == 1


# --- AC2: the bound lives in the service, with typed refusals ---------------

SERVICE_CALLS = [
    ("theses", lambda service, **bounds: service.list_theses(**bounds)),
    ("forecasts", lambda service, **bounds: service.list_forecasts(**bounds)),
    ("personas", lambda service, **bounds: service.list_personas(**bounds)),
    (
        "universe",
        lambda service, **bounds: service.universe_members(
            "SP500", AS_OF, **bounds
        ),
    ),
    ("entities", lambda service, **bounds: service.list_entities(**bounds)),
]


@pytest.mark.parametrize(("name", "call"), SERVICE_CALLS, ids=[row[0] for row in SERVICE_CALLS])
def test_limit_past_the_maximum_is_refused_not_clamped(name, call) -> None:
    service = _service(JanusStore(":memory:"))

    with pytest.raises(InputBoundsError) as excinfo:
        call(service, limit=MAX_LIMIT + 1)
    assert excinfo.value.code == "limit_out_of_range"
    assert excinfo.value.limit == MAX_LIMIT + 1
    assert excinfo.value.max == MAX_LIMIT
    assert str(MAX_LIMIT) in excinfo.value.message

    assert call(service, limit=MAX_LIMIT) == []


@pytest.mark.parametrize(("name", "call"), SERVICE_CALLS, ids=[row[0] for row in SERVICE_CALLS])
def test_zero_negative_boolean_and_string_limits_are_refused(name, call) -> None:
    service = _service(JanusStore(":memory:"))

    for bad in (0, -1, True, "10"):
        with pytest.raises(InputBoundsError) as excinfo:
            call(service, limit=bad)
        assert excinfo.value.code == "limit_out_of_range", bad
        assert str(MAX_LIMIT) in excinfo.value.message


@pytest.mark.parametrize(("name", "call"), SERVICE_CALLS, ids=[row[0] for row in SERVICE_CALLS])
def test_negative_offset_is_refused(name, call) -> None:
    service = _service(JanusStore(":memory:"))

    with pytest.raises(InputBoundsError) as excinfo:
        call(service, offset=-1)
    assert excinfo.value.code == "offset_out_of_range"


# --- AC7: the scope check still comes first ---------------------------------


@pytest.mark.parametrize(("name", "call"), SERVICE_CALLS, ids=[row[0] for row in SERVICE_CALLS])
def test_scope_denied_comes_before_any_bound(name, call) -> None:
    service = _service(JanusStore(":memory:"), scopes=("write",))

    with pytest.raises(AuthorizationError) as excinfo:
        call(service, limit=MAX_LIMIT + 1)
    assert excinfo.value.code == "scope_denied"


# --- AC4: order is total, so a page boundary is stable ----------------------


@pytest.mark.parametrize(
    ("build", "tool", "arguments"),
    [
        (lambda: _theses(2, identical_created_at=True), "janus_thesis_list", {}),
        (lambda: _forecasts(2, identical_created_at=True), "janus_forecast_list", {}),
        (lambda: _personas(2, identical_created_at=True), "janus_persona_list", {}),
        (
            lambda: _universe(2, identical_valid_from=True),
            "janus_universe_members",
            {"universe": "SP500", "as_of": AS_OF},
        ),
    ],
    ids=["theses", "forecasts", "personas", "universe"],
)
def test_two_rows_with_identical_timestamps_do_not_swap_between_pages(
    build, tool: str, arguments: dict
) -> None:
    store = build()
    server = _server(store)

    unpaged = _call(server, tool, limit=MAX_LIMIT, **arguments)["rows"]
    first = _call(server, tool, limit=1, **arguments)
    second = _call(server, tool, limit=1, offset=1, **arguments)

    assert [row["id"] for row in first["rows"] + second["rows"]] == [
        row["id"] for row in unpaged
    ]


# --- AC5: has_more is honest at the boundary --------------------------------


def test_an_exactly_full_last_page_says_has_more_then_ends() -> None:
    server = _server(_theses(3))

    first = _call(server, "janus_thesis_list", limit=3)
    assert (first["returned"], first["has_more"]) == (3, True)

    second = _call(server, "janus_thesis_list", limit=3, offset=3)
    assert second["rows"] == []
    assert (second["returned"], second["has_more"]) == (0, False)


# --- AC6: an empty answer is a page, not an error ---------------------------


def test_an_unknown_thesis_filter_is_an_empty_page() -> None:
    payload = _call(_server(_forecasts(2)), "janus_forecast_list", thesis_id="no-such-thesis")

    assert payload["rows"] == []
    assert payload["returned"] == 0
    assert payload["has_more"] is False


# --- AC8: the docs say which tools are pages --------------------------------


def test_docs_state_the_bound_on_every_row_list_tool(tmp_path) -> None:
    from pathlib import Path

    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")

    for tool in (
        "janus_thesis_list",
        "janus_forecast_list",
        "janus_persona_list",
        "janus_entity_list",
        "janus_universe_members",
    ):
        row = next(line for line in docs.splitlines() if line.startswith(f"| `{tool}` |"))
        assert "bounded page" in row, row
        assert "Bounds on tool inputs and outputs" in row, row

    bounds = " ".join(docs[docs.index("## Bounds on tool inputs and outputs") :].split())
    assert "`janus_entity_list` now returns the same envelope" in bounds
    assert "`janus://theses` and `janus://forecasts` resources are unchanged" in bounds


# --- B1: ``as_of`` is an instant, not text in the caller's own offset --------


def _cutoff_forecasts() -> JanusStore:
    """Two forecasts either side of ``2026-01-01T17:00:00Z``."""

    store = _theses(1)
    for prediction_id, as_of in (
        ("p_early", datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc)),
        ("p_late", datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)),
    ):
        store.insert_prediction(
            Prediction(
                id=prediction_id,
                thesis_id="thesis-0000",
                target="direction",
                horizon="1M",
                probability=0.5,
                model_version="logit-v1",
                features_hash="features-x",
                created_at=CREATED,
                as_of=as_of,
            )
        )
    return store


def test_as_of_compares_instants_across_the_callers_offset() -> None:
    # Same instant, two spellings: +00:00 and +08:00. Stored ``as_of`` text is
    # UTC, so a comparison that keeps the caller's offset reads ``p_late``
    # (23:00Z) as earlier than the cut (17:00Z) and answers with a future row.
    store = _cutoff_forecasts()
    server = _server(store)

    utc_page = _call(server, "janus_forecast_list", as_of="2026-01-01T17:00:00+00:00")
    offset_page = _call(server, "janus_forecast_list", as_of="2026-01-02T01:00:00+08:00")

    assert [row["id"] for row in utc_page["rows"]] == ["p_early"]
    assert [row["id"] for row in offset_page["rows"]] == ["p_early"]
    assert [row["id"] for row in offset_page["rows"]] == [
        row["id"] for row in utc_page["rows"]
    ]
    assert "p_late" not in [row["id"] for row in utc_page["rows"]]
    assert "p_late" not in [row["id"] for row in offset_page["rows"]]
    assert offset_page["has_more"] == utc_page["has_more"] is False
