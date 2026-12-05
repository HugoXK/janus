"""#422: bound tool inputs and outputs so a caller cannot exhaust the host.

``docs/SECURITY-THREAT-MODEL.md`` row 38 was the only ``not implemented`` row
the Owner's acceptance lines did not cover: a token holder could ask for an
unbounded result set, or point a file tool at a multi-gigabyte file, in the
process that holds the research record. These tests pin the bound at the
service layer, so the wrapper is not the only gate, and pin that an
out-of-range value is *refused with a typed code*, never silently clamped.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from janus.mcp.limits import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_TOOL_FILE_BYTES,
    InputBoundsError,
    LimitsConfigError,
    check_file_size,
    check_limit,
    load_limits,
)
from janus.mcp.server import page_payload
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

AS_OF = "2026-01-03T00:00:00+00:00"
T0 = datetime(2026, 1, 2, tzinfo=timezone.utc)
CROWD = 500


def _crowded_service() -> JanusService:
    """One entity with more observations than either bound allows in one page."""

    store = JanusStore(":memory:")
    for index in range(CROWD):
        store.insert_observation(
            Observation(
                id=f"obs-{index:04d}",
                entity_id="ACME",
                kind=ObservationKind.news,
                source="rss",
                published_at=T0,
                value={"headline": f"headline {index}"},
                raw_hash=f"hash-{index}",
            )
        )
    return JanusService(store)


def _sparse(path, size: int):
    """A file whose size is real but whose content is unreadable garbage.

    If the bound is checked before the read, the failure is the bound; if it is
    checked after, the failure is a JSON parse error. That distinction is the
    whole point of the test, so the garbage is written first.
    """

    path.write_bytes(b"this is not json at all\n")
    with path.open("r+b") as handle:
        handle.truncate(size)
    return path


def test_unbounded_query_uses_the_default() -> None:
    service = _crowded_service()
    first = service.as_of_query("ACME", AS_OF)
    assert len(first) == DEFAULT_LIMIT

    second = service.as_of_query("ACME", AS_OF, offset=DEFAULT_LIMIT)
    assert len(second) == DEFAULT_LIMIT
    assert {row["id"] for row in first}.isdisjoint({row["id"] for row in second})

    third = service.as_of_query(
        "ACME", AS_OF, offset=DEFAULT_LIMIT * 2, limit=MAX_LIMIT
    )
    assert len(third) == CROWD - DEFAULT_LIMIT * 2


def test_limit_out_of_range_is_refused_not_clamped() -> None:
    service = _crowded_service()

    for bad in (-1, MAX_LIMIT + 1):
        with pytest.raises(InputBoundsError) as excinfo:
            service.as_of_query("ACME", AS_OF, limit=bad)
        assert excinfo.value.code == "limit_out_of_range"
        assert excinfo.value.limit == bad
        assert excinfo.value.max == MAX_LIMIT
        assert str(MAX_LIMIT) in excinfo.value.message

    with pytest.raises(InputBoundsError) as excinfo:
        service.as_of_query("ACME", AS_OF, offset=-1)
    assert excinfo.value.code == "offset_out_of_range"

    # The direct service call is one of the gates: a caller cannot reach the
    # store with an off-bound value by skipping the MCP wrapper.
    assert len(service.as_of_query("ACME", AS_OF, limit=MAX_LIMIT)) == CROWD - 0


def test_oversized_file_is_refused_before_read(tmp_path) -> None:
    oversized = _sparse(tmp_path / "bundle.bin", MAX_TOOL_FILE_BYTES + 1)
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    huge_scenario = _sparse(scenarios / "huge.json", MAX_TOOL_FILE_BYTES + 1)

    service = JanusService(
        JanusStore(":memory:"), scenarios_root=scenarios, bundle_root=tmp_path
    )

    with pytest.raises(InputBoundsError) as excinfo:
        service.bundle_verify(str(oversized))
    assert excinfo.value.code == "payload_too_large"
    assert excinfo.value.limit_bytes == MAX_TOOL_FILE_BYTES
    assert "bundle" in excinfo.value.purpose

    for call, purpose in (
        (lambda: service.persona_tournament(str(huge_scenario), seed=7), "scenario"),
        (lambda: service.beliefbench(str(huge_scenario)), "scenario"),
    ):
        with pytest.raises(InputBoundsError) as excinfo:
            call()
        assert excinfo.value.code == "payload_too_large"
        assert excinfo.value.limit_bytes == MAX_TOOL_FILE_BYTES
        assert purpose in excinfo.value.purpose

    # The check is observable on the stat alone: the file is never opened.
    with pytest.raises(InputBoundsError) as excinfo:
        check_file_size(oversized, purpose="bundle")
    assert excinfo.value.code == "payload_too_large"


def test_env_override_is_validated(monkeypatch) -> None:
    for raw in ("0", "-1", "lots", "1.5"):
        with pytest.raises(LimitsConfigError) as excinfo:
            load_limits({"JANUS_MCP_MAX_LIMIT": raw})
        assert "JANUS_MCP_MAX_LIMIT" in str(excinfo.value)

    with pytest.raises(LimitsConfigError) as excinfo:
        load_limits({"JANUS_MCP_MAX_TOOL_FILE_BYTES": str(64 * 1024 * 1024 * 4)})
    assert "JANUS_MCP_MAX_TOOL_FILE_BYTES" in str(excinfo.value)

    with pytest.raises(LimitsConfigError) as excinfo:
        load_limits({"JANUS_MCP_MAX_LIMIT": "50", "JANUS_MCP_DEFAULT_LIMIT": "60"})
    assert "JANUS_MCP_DEFAULT_LIMIT" in str(excinfo.value)

    limits = load_limits({"JANUS_MCP_MAX_LIMIT": "50"})
    assert limits.max_limit == 50
    with pytest.raises(InputBoundsError) as excinfo:
        check_limit(51, limits=limits)
    assert excinfo.value.code == "limit_out_of_range"
    assert excinfo.value.max == 50
    assert check_limit(None, limits=limits) == 50  # default is clamped to the max

    # The service honours the environment at call time, not at import time.
    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "50")
    service = _crowded_service()
    with pytest.raises(InputBoundsError) as excinfo:
        service.as_of_query("ACME", AS_OF, limit=51)
    assert excinfo.value.max == 50
    assert len(service.as_of_query("ACME", AS_OF, limit=50)) == 50


def test_non_integer_limit_is_refused() -> None:
    for bad in (True, 2.5, "10"):
        with pytest.raises(InputBoundsError) as excinfo:
            check_limit(bad)  # type: ignore[arg-type]
        assert excinfo.value.code == "limit_out_of_range"

def test_page_payload_reports_the_bounds_it_applied() -> None:
    """The envelope is what tells "all rows" from "the first page" (#422)."""

    full = page_payload([{"id": "1"}, {"id": "2"}], limit=2, offset=0)
    assert (full["limit"], full["offset"], full["returned"]) == (2, 0, 2)
    assert full["has_more"] is True  # a full page may or may not be the last one

    short = page_payload([{"id": "1"}], limit=2, offset=4)
    assert (short["limit"], short["offset"], short["returned"]) == (2, 4, 1)
    assert short["has_more"] is False

    empty = page_payload([], limit=DEFAULT_LIMIT, offset=0)
    assert empty["returned"] == 0
    assert empty["has_more"] is False


def test_entity_list_refuses_an_out_of_range_limit() -> None:
    """The entity list is the other list-shaped tool: same gate, same refusal."""

    service = _crowded_service()

    with pytest.raises(InputBoundsError) as excinfo:
        service.list_entities(MAX_LIMIT + 1)
    assert excinfo.value.code == "limit_out_of_range"
    assert excinfo.value.max == MAX_LIMIT

    assert service.list_entities() == []  # the default page still answers


MIGRATED_LIST_CALLS = [
    ("theses", lambda service, **bounds: service.list_theses(**bounds)),
    ("forecasts", lambda service, **bounds: service.list_forecasts(**bounds)),
    ("personas", lambda service, **bounds: service.list_personas(**bounds)),
    (
        "universe",
        lambda service, **bounds: service.universe_members("SP500", AS_OF, **bounds),
    ),
]


@pytest.mark.parametrize(
    ("name", "call"), MIGRATED_LIST_CALLS, ids=[row[0] for row in MIGRATED_LIST_CALLS]
)
def test_the_migrated_list_tools_refuse_an_out_of_range_limit(name, call) -> None:
    """#492: the four migrated row-list tools join the same refusal table."""

    service = _crowded_service()

    with pytest.raises(InputBoundsError) as excinfo:
        call(service, limit=MAX_LIMIT + 1)
    assert excinfo.value.code == "limit_out_of_range"
    assert excinfo.value.max == MAX_LIMIT


@pytest.mark.parametrize(
    ("name", "call"), MIGRATED_LIST_CALLS, ids=[row[0] for row in MIGRATED_LIST_CALLS]
)
def test_the_migrated_list_tools_refuse_a_negative_offset(name, call) -> None:
    service = _crowded_service()

    with pytest.raises(InputBoundsError) as excinfo:
        call(service, offset=-1)
    assert excinfo.value.code == "offset_out_of_range"
