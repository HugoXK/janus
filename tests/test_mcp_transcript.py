"""MCP transcript turns tool (#936).

``janus_transcript_turns`` is the read-only MCP path over
``TranscriptStore.turns()``: it keeps the published/observed clock cut, the
speaker/section filters and the stable row order, serves rows through the
MCP text-shaping layer and returns bounded pages. A missing call at the cut is a typed error; a call whose
turns the filters exclude is a legitimate empty page.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.transcripts import TranscriptStore
from janus.mcp.auth import AuthorizationError, Authorizer, TokenRegistry
from janus.mcp.limits import InputBoundsError
from janus.mcp.server import build_server
from janus.mcp.service import JanusService, TranscriptToolError
from janus.mcp.text import scrub_tree
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
T0_ISO = T0.isoformat()
ZWSP_TEXT = "Margin\u200b holds \u2014 " + "long evidence " * 20
runner = CliRunner()


def _call_a() -> dict:
    return {
        "entity_id": "ACME",
        "source": "manual",
        "published_at": (T0 - timedelta(days=60)).isoformat(),
        "turns": [
            {"section": "prepared", "speaker": "CEO", "role": "ceo", "text": ZWSP_TEXT},
            {"section": "prepared", "speaker": "CFO", "role": "cfo", "text": "Margins hold."},
            {"section": "qa", "speaker": "Analyst A", "role": "analyst", "text": "Guidance?"},
        ],
    }


def _call_b() -> dict:
    return {
        "entity_id": "ACME",
        "source": "manual",
        "published_at": (T0 - timedelta(days=10)).isoformat(),
        "turns": [
            {"section": "prepared", "speaker": "CEO", "role": "ceo", "text": "Q4 was solid."},
            {"section": "qa", "speaker": "Analyst B", "role": "analyst", "text": "Capex?"},
        ],
    }


def _seed(store: JanusStore) -> None:
    transcripts = TranscriptStore(store)
    # Call A was published long before T0 but only ingested after T0; call B
    # was both published and ingested before T0.
    transcripts.import_call(
        _call_a(), observed_at=T0 + timedelta(days=30)
    )
    transcripts.import_call(
        _call_b(), observed_at=T0 - timedelta(days=5)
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


def test_published_vs_observed_clock_and_row_order(tmp_path) -> None:
    db = tmp_path / "janus.sqlite"
    store = JanusStore(str(db))
    _seed(store)
    service = _service(store)

    published = service.transcript_turns("ACME", T0_ISO)
    assert set(published) == {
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
    assert published["provenance"] == "stored"
    assert published["requested_as_of"] == T0_ISO
    assert published["mode"] == "published"
    assert published["offset"] == 0
    assert published["returned"] == 5
    assert published["has_more"] is False
    assert [(row["speaker"], row["ordinal"]) for row in published["rows"]] == [
        ("CEO", 0),
        ("CFO", 1),
        ("Analyst A", 2),
        ("CEO", 0),
        ("Analyst B", 1),
    ]
    core_rows = [
        turn.to_dict()
        for turn in TranscriptStore(store).turns("ACME", as_of=T0)
    ]
    assert published["rows"] == scrub_tree(core_rows)
    # Stored bytes keep the zero-width space; the served row shows U+FFFD.
    assert core_rows[0]["text"] == ZWSP_TEXT.strip()
    assert "\u200b" in core_rows[0]["text"]
    assert "\u200b" not in published["rows"][0]["text"]
    assert "\ufffd" in published["rows"][0]["text"]

    observed = service.transcript_turns("ACME", T0_ISO, mode="observed")
    assert observed["mode"] == "observed"
    assert [(row["speaker"], row["ordinal"]) for row in observed["rows"]] == [
        ("CEO", 0),
        ("Analyst B", 1),
    ]

    # At T0-30d only call A is public; only call B had been ingested by then so
    # the observed clock sees no call at all for T0-30d.
    early = (T0 - timedelta(days=30)).isoformat()
    early_published = service.transcript_turns("ACME", early)
    assert [row["speaker"] for row in early_published["rows"]] == [
        "CEO",
        "CFO",
        "Analyst A",
    ]
    with pytest.raises(TranscriptToolError) as excinfo:
        service.transcript_turns("ACME", early, mode="observed")
    assert excinfo.value.code == "transcript_not_found"

    # The observed clock at T0 has only the late-published call B, whose
    # published_at precedes its observed_at.
    result = runner.invoke(
        app,
        [
            "transcript",
            "turns",
            "ACME",
            "--as-of",
            T0_ISO,
            "--db",
            str(db),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == core_rows
    assert published["rows"] == scrub_tree(core_rows)


def test_filters_and_pagination_with_empty_page() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    cfo = service.transcript_turns("ACME", T0_ISO, speaker="cfo")
    assert [row["speaker"] for row in cfo["rows"]] == ["CFO"]
    qa = service.transcript_turns("ACME", T0_ISO, section="QA")
    assert [row["speaker"] for row in qa["rows"]] == ["Analyst A", "Analyst B"]
    combined = service.transcript_turns(
        "ACME", T0_ISO, speaker="ceo", section="prepared"
    )
    assert [row["speaker"] for row in combined["rows"]] == ["CEO", "CEO"]

    # A filter that matches nothing is an empty page, not a missing transcript.
    none = service.transcript_turns("ACME", T0_ISO, speaker="Nobody")
    assert none["rows"] == []
    assert none["returned"] == 0
    assert none["has_more"] is False

    pages = []
    offset = 0
    while True:
        page = service.transcript_turns("ACME", T0_ISO, limit=2, offset=offset)
        pages.extend(row["ordinal"] for row in page["rows"])
        assert page["returned"] == len(page["rows"])
        if not page["has_more"]:
            break
        offset += 2
    assert pages == [0, 1, 2, 0, 1]
    assert offset == 4
    beyond = service.transcript_turns("ACME", T0_ISO, limit=2, offset=10)
    assert beyond["rows"] == []
    assert beyond["returned"] == 0
    assert beyond["has_more"] is False


def test_not_found_is_typed_and_carries_no_path() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    service = _service(store)

    with pytest.raises(TranscriptToolError) as excinfo:
        service.transcript_turns("NOPE", T0_ISO)
    assert excinfo.value.code == "transcript_not_found"

    before = (T0 - timedelta(days=100)).isoformat()
    payload = _call(
        _server(store),
        "janus_transcript_turns",
        entity_id="ACME",
        as_of=before,
    )
    assert payload["error"]["code"] == "transcript_not_found"
    assert "rows" not in payload
    rendered = json.dumps(payload["error"])
    assert "Traceback" not in rendered
    assert "/" not in payload["error"]["message"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": "2026-02-01T00:00:00"},
        {"as_of": "not-a-time"},
        {"as_of": 12345},
        {"mode": "bogus"},
        {"entity_id": ""},
        {"entity_id": "   "},
        {"speaker": ""},
        {"speaker": "   "},
        {"section": ""},
        {"section": "   "},
    ],
)
def test_invalid_inputs_are_typed(overrides: dict[str, object]) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    arguments: dict[str, object] = {"entity_id": "ACME", "as_of": T0_ISO}
    arguments.update(overrides)
    with pytest.raises(TranscriptToolError) as excinfo:
        _service(store).transcript_turns(**arguments)  # type: ignore[arg-type]
    assert excinfo.value.code == "transcript_input_invalid"

    if isinstance(arguments.get("as_of"), str):
        payload = _call(
            _server(store),
            "janus_transcript_turns",
            **arguments,
        )
        assert payload["error"]["code"] == "transcript_input_invalid"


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
def test_bounds_refuse_without_clamping(kwargs: dict, code: str) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    with pytest.raises(InputBoundsError) as excinfo:
        _service(store).transcript_turns("ACME", T0_ISO, **kwargs)
    assert excinfo.value.code == code

    if not isinstance(next(iter(kwargs.values())), (bool, str)):
        payload = _call(
            _server(store),
            "janus_transcript_turns",
            entity_id="ACME",
            as_of=T0_ISO,
            **kwargs,
        )
        assert payload["error"]["code"] == code


def test_write_only_scope_is_denied() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    with pytest.raises(AuthorizationError) as excinfo:
        _service(store, scopes=["write"]).transcript_turns("ACME", T0_ISO)
    assert excinfo.value.code == "scope_denied"

    payload = _call(
        _server(store, scopes=["write"]),
        "janus_transcript_turns",
        entity_id="ACME",
        as_of=T0_ISO,
    )
    assert payload["error"]["code"] == "scope_denied"
