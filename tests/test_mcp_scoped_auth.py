from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from janus.mcp.auth import (
    RESOURCE_SCOPES,
    TOOL_SCOPES,
    ApprovalLedger,
    AuditLedger,
    AuthorizationError,
    Authorizer,
    TokenRegistry,
    authorizer_from_env,
    canonical_argument_hash,
)
from janus.mcp.registry import diff_tool_sets
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class Clock:
    """Mutable, injectable clock so approvals and the audit trail are testable."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _registry(*callers: dict[str, Any]) -> TokenRegistry:
    return TokenRegistry.from_mapping({"callers": list(callers)})


def _tokens() -> TokenRegistry:
    return _registry(
        {
            "id": "reader",
            "token": "reader-token",
            "scopes": ["read"],
        },
        {
            "id": "writer",
            "token": "writer-token",
            "scopes": ["read", "write"],
        },
        {
            "id": "admin",
            "token": "admin-token",
            "scopes": ["read", "admin"],
        },
    )


def _authorizer(
    store: JanusStore,
    token: str | None,
    *,
    enabled: bool = True,
    clock: Clock | None = None,
    ttl: int = 900,
    registry: TokenRegistry | None = None,
) -> Authorizer:
    return Authorizer(
        store,
        tokens=registry or _tokens(),
        caller_token=token,
        write_approvals_enabled=enabled,
        approval_ttl_seconds=ttl,
        clock=clock or Clock(),
    )


def _writer(store: JanusStore, **kwargs: Any) -> JanusService:
    return JanusService(store, authorizer=_authorizer(store, "writer-token", **kwargs))


def _admin(store: JanusStore, **kwargs: Any) -> JanusService:
    return JanusService(store, authorizer=_authorizer(store, "admin-token", **kwargs))


def _first_thesis_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "entity_id": "ACME",
        "statement": "ACME holds its trend.",
        "horizon": "1M",
        "as_of": "2026-01-01T00:00:00+00:00",
        "falsifiers": ["close below the 50-day average"],
    }
    args.update(overrides)
    return args


def _expect(code: str, call, *args: Any, **kwargs: Any) -> AuthorizationError:
    with pytest.raises(AuthorizationError) as excinfo:
        call(*args, **kwargs)
    assert excinfo.value.code == code, excinfo.value.to_dict()
    return excinfo.value


def test_missing_bad_and_expired_tokens_are_typed_and_audited() -> None:
    store = JanusStore(":memory:")
    audit = AuditLedger(store)

    missing = _expect(
        "token_invalid", _authorizer(store, None).require_read, "janus_thesis_list"
    )
    assert "token" in missing.message.lower()
    bad = _expect(
        "token_invalid", _authorizer(store, "not-a-token").require_read, "janus_thesis_list"
    )
    assert "not-a-token" not in json.dumps(bad.to_dict())

    expired_registry = _registry(
        {
            "id": "stale",
            "token": "stale-token",
            "scopes": ["read"],
            "expires_at": (T0 - timedelta(minutes=1)).isoformat(),
        }
    )
    clock = Clock()
    _expect(
        "token_expired",
        _authorizer(store, "stale-token", registry=expired_registry, clock=clock).require_read,
        "janus_thesis_list",
    )

    rows = audit.query()
    assert [row["code"] for row in rows] == ["token_invalid", "token_invalid", "token_expired"]
    assert all(row["tool"] == "janus_thesis_list" for row in rows)


def test_read_scope_is_enforced_on_service_and_resources() -> None:
    store = JanusStore(":memory:")
    tokenless = JanusService(store, authorizer=_authorizer(store, "admin-token"))
    assert tokenless.list_theses() == []

    store_without_read = JanusStore(":memory:")
    service = JanusService(
        store_without_read,
        authorizer=Authorizer(
            store_without_read,
            tokens=_registry({"id": "blind", "token": "blind-token", "scopes": ["write"]}),
            caller_token="blind-token",
            write_approvals_enabled=True,
            clock=Clock(),
        ),
    )
    _expect("scope_denied", service.require_resource, "janus://theses")
    _expect("scope_denied", service.list_theses)
    rows = AuditLedger(store_without_read).query()
    assert rows[-2]["tool"] == "janus://theses"
    assert rows[-2]["code"] == "scope_denied"
    assert rows[-1]["tool"] == "janus_thesis_list"


def test_undeclared_tool_or_resource_fails_closed() -> None:
    store = JanusStore(":memory:")
    authorizer = _authorizer(store, "reader-token")
    _expect("scope_denied", authorizer.require_read, "janus_not_registered")
    _expect("scope_denied", authorizer.require_resource, "janus://not-registered")


def _registrations() -> tuple[set[str], set[str]]:
    """Enumerate what the server actually registers, from its source."""

    import ast
    from pathlib import Path

    source = Path("core/janus/mcp/server.py").read_text()
    tree = ast.parse(source)
    tools: set[str] = set()
    resources: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            target = decorator.func
            if not isinstance(target, ast.Attribute) or not isinstance(
                target.value, ast.Name
            ):
                continue
            if target.value.id != "server":
                continue
            if target.attr == "tool":
                tools.add(node.name)
            elif target.attr == "resource":
                uri = decorator.args[0]
                if isinstance(uri, ast.Constant):
                    # A query template carries the same resource scope as its
                    # base URI, and both generations' registrations are in the
                    # source (only one runs), so normalise before comparing
                    # (#451).
                    resources.add(str(uri.value).split("{?")[0])
    return tools, resources


def test_every_registered_tool_and_resource_declares_a_scope() -> None:
    from janus.mcp.server import RESOURCES, TOOLS

    assert set(TOOL_SCOPES) == set(TOOLS)
    assert set(RESOURCE_SCOPES) == set(RESOURCES)

    registered_tools, registered_resources = _registrations()
    assert registered_tools == set(TOOLS)
    assert registered_resources == set(RESOURCES)
    assert all(scope in {"read", "write", "admin"} for scope in TOOL_SCOPES.values())
    assert all(scope in {"read", "write", "admin"} for scope in RESOURCE_SCOPES.values())


def test_audit_table_rejects_updates_and_deletes() -> None:
    import sqlite3

    store = JanusStore(":memory:")
    ledger = AuditLedger(store)
    ledger.append(
        recorded_at=T0,
        caller_id="reader",
        tool="janus_thesis_list",
        decision="denied",
        code="scope_denied",
    )
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.connection.execute("UPDATE mcp_audit SET decision = 'allowed'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.connection.execute("DELETE FROM mcp_audit")


def test_service_bypass_of_fastmcp_wrapper_is_denied() -> None:
    store = JanusStore(":memory:")
    service = _writer(store)
    _expect(
        "approval_required",
        service.create_thesis,
        **_first_thesis_args(),
    )
    assert service.list_theses() == []


def test_write_requires_approval_then_executes_exactly_once() -> None:
    store = JanusStore(":memory:")
    service = _writer(store)

    required = _expect(
        "approval_required", service.create_thesis, **_first_thesis_args()
    )
    assert required.approval_id
    assert service.list_theses() == []

    admin = _admin(store)
    approval = admin.decide_approval(required.approval_id, "approve")
    assert approval["decision"] == "approved"
    assert approval["tool"] == "janus_thesis_create"
    assert approval["argument_hash"] == canonical_argument_hash(
        "janus_thesis_create", _first_thesis_args()
    )

    created = service.create_thesis(**_first_thesis_args())
    assert created["entity_id"] == "ACME"
    assert len(service.list_theses()) == 1

    _expect("approval_consumed", service.create_thesis, **_first_thesis_args())
    assert len(service.list_theses()) == 1


def test_changed_arguments_need_a_new_approval_and_denial_blocks() -> None:
    store = JanusStore(":memory:")
    service = _writer(store)
    admin = _admin(store)

    first = _expect("approval_required", service.create_thesis, **_first_thesis_args())
    admin.decide_approval(first.approval_id, "deny")
    denied = _expect("approval_denied", service.create_thesis, **_first_thesis_args())
    assert denied.approval_id == first.approval_id

    changed = _first_thesis_args(statement="ACME breaks down.")
    second = _expect("approval_required", service.create_thesis, **changed)
    assert second.approval_id != first.approval_id
    assert second.argument_hash != first.argument_hash
    assert service.list_theses() == []


def test_expired_approval_is_rejected() -> None:
    store = JanusStore(":memory:")
    clock = Clock()
    service = _writer(store, clock=clock, ttl=60)
    admin = _admin(store, clock=clock)

    required = _expect("approval_required", service.create_thesis, **_first_thesis_args())
    admin.decide_approval(required.approval_id, "approve")
    clock.now = T0 + timedelta(seconds=61)

    _expect("approval_expired", service.create_thesis, **_first_thesis_args())
    assert service.list_theses() == []


def test_writes_are_disabled_by_default() -> None:
    store = JanusStore(":memory:")
    service = _writer(store, enabled=False)

    _expect("write_disabled", service.create_thesis, **_first_thesis_args())
    assert ApprovalLedger(store).list_all() == []

    disabled_admin = _admin(store, enabled=False)
    _expect("write_disabled", disabled_admin.decide_approval, "apv-does-not-exist", "approve")


def test_concurrent_execution_of_one_approval_succeeds_once() -> None:
    store = JanusStore(":memory:")
    service = _writer(store)
    admin = _admin(store)
    required = _expect("approval_required", service.create_thesis, **_first_thesis_args())
    admin.decide_approval(required.approval_id, "approve")

    barrier = threading.Barrier(2)

    def call() -> Any:
        barrier.wait(timeout=5)
        return service.create_thesis(**_first_thesis_args())

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call) for _ in range(2)]
        outcomes: list[Any] = []
        for future in futures:
            try:
                outcomes.append(future.result(timeout=10))
            except AuthorizationError as exc:
                outcomes.append(exc)

    created = [item for item in outcomes if isinstance(item, dict)]
    errors = [item for item in outcomes if isinstance(item, AuthorizationError)]
    assert len(created) == 1
    assert [error.code for error in errors] == ["approval_consumed"]
    assert len(service.list_theses()) == 1


def test_audit_is_append_only_ordered_and_as_of_queryable() -> None:
    store = JanusStore(":memory:")
    clock = Clock()
    legacy = _authorizer(store, "reader-token", clock=clock)
    _expect("scope_denied", legacy.require_read, "janus_thesis_create")
    clock.now = T0 + timedelta(minutes=5)
    _expect("scope_denied", legacy.require_read, "janus_not_registered")

    audit = AuditLedger(store)
    as_of_first = audit.query(as_of=T0)
    assert len(as_of_first) == 1
    assert as_of_first[0]["code"] == "scope_denied"
    full = audit.query()
    assert len(full) == 2
    stored = [row["recorded_at"] for row in full]
    assert stored == sorted(stored)
    assert full[0]["seq"] < full[1]["seq"]


def test_tokens_never_appear_in_errors_audit_or_responses() -> None:
    store = JanusStore(":memory:")
    authorizer = _authorizer(store, "reader-token")
    service = JanusService(store, authorizer=authorizer)
    denial = _expect(
        "scope_denied", service.create_thesis, **_first_thesis_args()
    )
    payload = json.dumps(
        {"error": denial.to_dict(), "audit": AuditLedger(store).query()},
        default=str,
    )
    assert "reader-token" not in payload
    assert "writer-token" not in payload
    assert "admin-token" not in payload


def test_canonical_argument_hash_is_stable_and_order_independent() -> None:
    left = canonical_argument_hash(
        "janus_thesis_create", {"b": 2, "a": 1, "nested": {"y": 1, "x": 2}}
    )
    right = canonical_argument_hash(
        "janus_thesis_create", {"nested": {"x": 2, "y": 1}, "a": 1, "b": 2}
    )
    changed = canonical_argument_hash("janus_thesis_create", {"a": 1, "b": 3})
    other_tool = canonical_argument_hash("janus_forecast_create", {"a": 1, "b": 2})
    assert left == right
    assert left != changed
    assert left != other_tool


def test_entity_reads_require_read_scope_and_are_audited() -> None:
    store = JanusStore(":memory:")
    blind = JanusService(
        store,
        authorizer=Authorizer(
            store,
            tokens=_registry({"id": "blind", "token": "blind-token", "scopes": ["write"]}),
            caller_token="blind-token",
            write_approvals_enabled=True,
            clock=Clock(),
        ),
    )
    _expect("scope_denied", blind.resolve_entity, "ACME")
    _expect("scope_denied", blind.get_entity, "ent-1")
    _expect("scope_denied", blind.list_entities)

    rows = AuditLedger(store).query()
    assert [row["tool"] for row in rows] == [
        "janus_entity_resolve",
        "janus_entity_show",
        "janus_entity_list",
    ]
    assert {row["decision"] for row in rows} == {"denied"}

    reader_store = JanusStore(":memory:")
    reader = JanusService(
        reader_store, authorizer=_authorizer(reader_store, "reader-token")
    )
    assert reader.list_entities() == []
    with pytest.raises(KeyError):
        reader.resolve_entity("missing")
    with pytest.raises(KeyError):
        reader.get_entity("missing")


def test_forecast_reads_require_read_scope_and_are_audited() -> None:
    store = JanusStore(":memory:")
    blind = JanusService(
        store,
        authorizer=Authorizer(
            store,
            tokens=_registry({"id": "blind", "token": "blind-token", "scopes": ["write"]}),
            caller_token="blind-token",
            write_approvals_enabled=True,
            clock=Clock(),
        ),
    )
    _expect(
        "scope_denied",
        blind.scenario_tree,
        entity_id="ACME",
        horizon="1M",
        as_of="2026-01-01T00:00:00+00:00",
        direction_probability=0.5,
    )
    _expect("scope_denied", blind.quantile_forecast, [0.01, -0.02, 0.03])

    rows = AuditLedger(store).query()
    assert [row["tool"] for row in rows] == [
        "janus_scenario_tree",
        "janus_quantile_forecast",
    ]
    assert {row["decision"] for row in rows} == {"denied"}

    reader_store = JanusStore(":memory:")
    reader = JanusService(
        reader_store, authorizer=_authorizer(reader_store, "reader-token")
    )
    tree = reader.scenario_tree(
        entity_id="ACME",
        horizon="1M",
        as_of="2026-01-01T00:00:00+00:00",
        direction_probability=0.5,
    )
    assert tree
    quantiles = reader.quantile_forecast([0.01, -0.02, 0.03])
    assert quantiles["width"] >= 0


def _blind_service(store: JanusStore) -> JanusService:
    return JanusService(
        store,
        authorizer=Authorizer(
            store,
            tokens=_registry(
                {"id": "blind", "token": "blind-token", "scopes": ["write"]}
            ),
            caller_token="blind-token",
            write_approvals_enabled=True,
            clock=Clock(),
        ),
    )


_READ_AS_OF = "2026-01-01T00:00:00+00:00"

def _budget_csv(sessions: int = 60) -> str:
    """A long panel with one name, enough history for the budget's warm-up."""

    import pandas as pd

    dates = pd.bdate_range(end="2026-01-01", periods=sessions)
    rows = ["date,symbol,close,volume"]
    rows += [
        f"{stamp.date().isoformat()},AAA,{100.0 * 1.001**index:.4f},1000000"
        for index, stamp in enumerate(dates)
    ]
    return "\n".join(rows) + "\n"


_BUDGET_CSV = _budget_csv()

#: One invocation per READ tool. The call may raise a domain error; the matrix
#: only requires that a read caller is not denied by the scope guard. The
#: version tool has no domain method (its guard lives in the server handler),
#: so it exercises the guard directly.
READ_INVOCATIONS = {
    "janus_version": lambda service: service.require_read("janus_version"),
    "janus_as_of_query": lambda service: service.as_of_query("ACME", _READ_AS_OF),
    "janus_thesis_list": lambda service: service.list_theses(),
    "janus_thesis_status": lambda service: service.thesis_status(
        "missing", _READ_AS_OF
    ),
    "janus_thesis_verify": lambda service: service.thesis_verify("missing"),
    "janus_forecast_list": lambda service: service.list_forecasts(),
    "janus_forecast_combine": lambda service: service.combine_forecasts(
        "thesis-1", _READ_AS_OF
    ),
    "janus_calibrate": lambda service: service.calibrate(),
    "janus_quality": lambda service: service.quality_report("ACME", _READ_AS_OF),
    "janus_conformal": lambda service: service.conformal_report(_READ_AS_OF),
    "janus_calibration_online": lambda service: service.online_calibration_report(
        _READ_AS_OF
    ),
    "janus_calibration_drift": lambda service: service.calibration_drift_report(
        _READ_AS_OF
    ),
    "janus_bundle_verify": lambda service: service.bundle_verify("missing-bundle"),
    "janus_leakage_fuzz": lambda service: service.leakage_fuzz(
        [], _READ_AS_OF
    ),
    "janus_liquidity": lambda service: service.liquidity_profile("ACME", _READ_AS_OF),
    "janus_entity_resolve": lambda service: service.resolve_entity("ACME"),
    "janus_entity_show": lambda service: service.get_entity("ent-1"),
    "janus_entity_list": lambda service: service.list_entities(),
    "janus_security_resolve": lambda service: service.security_resolve(
        "ACME", _READ_AS_OF
    ),
    "janus_universe_members": lambda service: service.universe_members(
        "SP500", _READ_AS_OF
    ),
    "janus_portfolio_budget": lambda service: service.portfolio_budget(
        prices_csv=_BUDGET_CSV,
        as_of=_READ_AS_OF,
        equity=1_000_000.0,
        forecasts={"AAA": 0.6},
    ),
    "janus_persona_list": lambda service: service.list_personas(),
    "janus_beliefbench_run": lambda service: service.beliefbench("bench.json"),
    "janus_counterfactual_replay": lambda service: service.counterfactual_replay(
        prediction_id="missing"
    ),
    "janus_persona_tournament": lambda service: service.persona_tournament(
        "bench.json"
    ),
    "janus_scenario_tree": lambda service: service.scenario_tree(
        entity_id="ACME",
        horizon="1M",
        as_of=_READ_AS_OF,
        direction_probability=0.5,
    ),
    "janus_quantile_forecast": lambda service: service.quantile_forecast(
        [0.01, -0.02, 0.03]
    ),
    "janus_corporate_actions": lambda service: service.corporate_actions(),
    "janus_adjust_price": lambda service: service.adjust_price(
        "sec-1", 100.0, _READ_AS_OF
    ),
    "janus_source_spans": lambda service: service.source_spans("obs-1"),
    "janus_source_citation": lambda service: service.source_citation("obs-1"),
    "janus_provenance_trace": lambda service: service.provenance_trace("obs-1"),
    "janus_feature_catalog": lambda service: service.feature_catalog(_READ_AS_OF),
    "janus_feature_entry": lambda service: service.feature_entry(
        "missing", _READ_AS_OF
    ),
    "janus_feature_values": lambda service: service.feature_values(
        "ACME", _READ_AS_OF
    ),
    "janus_feature_history": lambda service: service.feature_history(
        "ACME", "momentum", _READ_AS_OF
    ),
    "janus_retrieve_search": lambda service: service.retrieve_search(
        "guidance", _READ_AS_OF
    ),
    "janus_retrieve_cite": lambda service: service.retrieve_cite(
        "doc#0", _READ_AS_OF
    ),
    "janus_consensus_surprise": lambda service: service.consensus_surprise(
        "ACME", "eps", "2026Q1", 1.4, _READ_AS_OF
    ),
    "janus_consensus_latest": lambda service: service.consensus_latest(
        "ACME", _READ_AS_OF
    ),
    "janus_consensus_revision": lambda service: service.consensus_revision(
        "ACME", "eps", "2026Q1", _READ_AS_OF
    ),
    "janus_transcript_turns": lambda service: service.transcript_turns(
        "ACME", _READ_AS_OF
    ),
    "janus_casefile_export": lambda service: service.casefile_export(
        ["missing"], _READ_AS_OF
    ),
}


def test_read_scope_matrix_covers_every_read_tool() -> None:
    read_tools = {name for name, scope in TOOL_SCOPES.items() if scope == "read"}
    drift = diff_tool_sets(read_tools, set(READ_INVOCATIONS), kind="read tool")
    assert not drift, f"READ_INVOCATIONS drifted from the declared registry: {drift}"


@pytest.mark.parametrize(
    "tool", sorted(name for name, scope in TOOL_SCOPES.items() if scope == "read")
)
def test_every_read_tool_requires_read_scope_and_is_audited(tool: str) -> None:
    invocation = READ_INVOCATIONS[tool]

    denied_store = JanusStore(":memory:")
    _expect("scope_denied", invocation, _blind_service(denied_store))
    rows = AuditLedger(denied_store).query()
    assert [(row["tool"], row["decision"], row["code"]) for row in rows] == [
        (tool, "denied", "scope_denied")
    ]

    reader_store = JanusStore(":memory:")
    reader = JanusService(
        reader_store, authorizer=_authorizer(reader_store, "reader-token")
    )
    try:
        invocation(reader)
    except AuthorizationError as exc:
        pytest.fail(f"{tool} denied a read caller: {exc.to_dict()}")
    except Exception:
        pass  # reached the domain layer; missing fixtures are fine


def test_recalibrate_is_fail_closed_for_scoped_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pin is CLI-only until a write tool spec is registered.

    ``JanusService.recalibrate`` writes through ``self._write(...)``, so an
    authorizer-backed caller cannot reach the store: no tool spec declares
    ``janus_calibration_recalibrate``, and both a read caller and a write caller
    are denied before ``insert_calibration_version`` runs. The local CLI passes
    no authorizer, so ``janus calibration recalibrate`` keeps working.
    """

    store = JanusStore(":memory:")
    writes: list[Any] = []
    original = JanusStore.insert_calibration_version

    def spy(self: JanusStore, version: Any) -> bool:
        writes.append(version)
        return original(self, version)

    monkeypatch.setattr(JanusStore, "insert_calibration_version", spy)
    for token in ("reader-token", "writer-token"):
        service = JanusService(store, authorizer=_authorizer(store, token))
        error = _expect(
            "scope_denied",
            service.recalibrate,
            "2026-01-27T00:00:00+00:00",
        )
        assert "janus_calibration_recalibrate" in error.message

    assert writes == []
    rows = AuditLedger(store).query()
    assert [row["tool"] for row in rows] == ["janus_calibration_recalibrate"] * 2
    assert {row["decision"] for row in rows} == {"denied"}
    assert {row["code"] for row in rows} == {"scope_denied"}


def test_successful_read_is_audited() -> None:
    """#424: an allowed read leaves a row; the evidence gap was reads, not denies."""

    store = JanusStore(":memory:")
    service = JanusService(store, authorizer=_authorizer(store, "reader-token"))

    service.require_read("janus_version")  # the version guard lives in the handler
    rows = AuditLedger(store).query()
    assert [(row["caller_id"], row["tool"], row["decision"]) for row in rows] == [
        ("reader", "janus_version", "allowed")
    ]

    service.require_resource("janus://theses")
    rows = AuditLedger(store).query()
    assert [(row["tool"], row["decision"]) for row in rows] == [
        ("janus_version", "allowed"),
        ("janus://theses", "allowed"),
    ]


def test_read_audit_off_suppresses_only_allowed() -> None:
    import sqlite3

    store = JanusStore(":memory:")
    loud = _authorizer(store, "reader-token")
    loud.require_read("janus_version")

    registry = {
        "callers": [{"id": "reader", "token": "reader-token", "scopes": ["read"]}]
    }
    quiet = authorizer_from_env(
        store,
        env={
            "JANUS_MCP_TOKEN": "reader-token",
            "JANUS_MCP_TOKENS": json.dumps(registry),
            "JANUS_MCP_AUDIT_READS": "off",
        },
        clock=Clock(),
    )
    quiet.require_read("janus_version")
    assert AuditLedger(store).query()[-1]["tool"] == "janus_version"
    assert len(AuditLedger(store).query()) == 1

    _expect("scope_denied", quiet.require_read, "janus_thesis_create")
    rows = AuditLedger(store).query()
    assert [(row["decision"], row["tool"]) for row in rows] == [
        ("allowed", "janus_version"),
        ("denied", "janus_thesis_create"),
    ]

    # The row written while the flag was on is still append-only.
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.connection.execute("UPDATE mcp_audit SET decision = 'denied'")


def test_no_double_row_per_call() -> None:
    store = JanusStore(":memory:")
    blind = _blind_service(store)
    _expect("scope_denied", blind.list_theses)

    rows = AuditLedger(store).query()
    assert len(rows) == 1
    assert rows[0]["decision"] == "denied"
    assert rows[0]["tool"] == "janus_thesis_list"
def test_dashboard_templates_are_declared_once_as_read_scopes() -> None:
    """#52: a template URI is a first-class resource, declared exactly once."""

    from janus.mcp.server import RESOURCES

    templates = ("janus://sector/{name}", "janus://stock/{entity}")
    for uri in templates:
        assert RESOURCES.count(uri) == 1, uri
        assert RESOURCE_SCOPES[uri] == "read", uri

    store = JanusStore(":memory:")
    blind = _blind_service(store)
    for uri in templates:
        _expect("scope_denied", blind.require_resource, uri)

    reader_store = JanusStore(":memory:")
    reader = JanusService(
        reader_store, authorizer=_authorizer(reader_store, "reader-token")
    )
    for uri in templates:
        reader.require_resource(uri)
