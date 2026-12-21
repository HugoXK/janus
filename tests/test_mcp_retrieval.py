"""MCP retrieval tools (#923): point-in-time search and exact citation spans.

The retrieval index is CLI-only today; these two read-scope tools expose it
without turning the MCP server into an arbitrary file reader: the index path
comes only from ``JANUS_RETRIEVAL_INDEX``, ``as_of`` is required and strict,
and every failure carries a stable code through the sanitized MCP boundary.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.mcp.auth import AuthorizationError, Authorizer, TokenRegistry
from janus.mcp.limits import DEFAULT_LIMIT, InputBoundsError
from janus.mcp.server import build_server
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.retrieval.index import Document, RetrievalIndex

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T_ISO = T0.isoformat()
T1_ISO = (T0 + timedelta(days=1)).isoformat()
T60_ISO = (T0 + timedelta(days=60)).isoformat()
T90_ISO = (T0 + timedelta(days=91)).isoformat()
ENV = "JANUS_RETRIEVAL_INDEX"


def _docs() -> list[Document]:
    return [
        Document(
            doc_id="d1",
            entity_id="ACME",
            source="filings",
            published_at=T0,
            title="ACME FY26 outlook",
            text=(
                "ACME raised guidance for fiscal 2026. Revenue grew twelve percent. "
                "Margins expanded in every region."
            ),
        ),
        Document(
            doc_id="d2",
            entity_id="ACME",
            source="news",
            published_at=T0 + timedelta(days=30),
            text="ACME faces a regulatory probe. Guidance may fall next year.",
        ),
        Document(
            doc_id="d3",
            entity_id="BETA",
            source="news",
            published_at=T0,
            text="BETA beat estimates and raised its dividend.",
        ),
        Document(
            doc_id="d4",
            entity_id="ACME",
            source="filings",
            published_at=T0,
            observed_at=T0 + timedelta(days=90),
            text="ACME guidance was restated after the audit.",
        ),
    ]


def _write_index(tmp_path: Path, docs: list[Document] | None = None) -> Path:
    path = tmp_path / "retrieval.index.json"
    RetrievalIndex(_docs() if docs is None else docs).save(path)
    return path


def _authorizer(store: JanusStore, scopes: list[str] | None = None) -> Authorizer:
    scopes = ["read"] if scopes is None else scopes
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "caller", "token": "caller-token", "scopes": scopes}]}
    )
    return Authorizer(store, tokens=registry, caller_token="caller-token")


def _service(scopes: list[str] | None = None) -> JanusService:
    store = JanusStore(":memory:")
    return JanusService(store, authorizer=_authorizer(store, scopes))


def _server(scopes: list[str] | None = None):
    pytest.importorskip("mcp")
    store = JanusStore(":memory:")
    return build_server(store, authorizer=_authorizer(store, scopes))


def _call(server, name: str, **arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    assert not result.is_error, result
    payload = result.structured_content
    if payload is None:
        return json.loads(result.content[0].text)
    return payload["result"] if set(payload) == {"result"} else payload


def _configured_service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> JanusService:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    return _service()


def test_the_tool_returns_the_cli_search_payload_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    payload = _call(
        _server(), "janus_retrieve_search", query="guidance", as_of=T60_ISO
    )

    assert payload["as_of"] == T60_ISO
    assert payload["limit"] == DEFAULT_LIMIT
    assert payload["offset"] == 0
    assert payload["returned"] == len(payload["hits"]) == 2
    assert payload["has_more"] is False
    assert [hit["doc_id"] for hit in payload["hits"]] == ["d2", "d1"]
    scores = [hit["score"] for hit in payload["hits"]]
    assert scores == sorted(scores, reverse=True)
    for hit in payload["hits"]:
        assert set(hit) == {
            "chunk_id",
            "doc_id",
            "entity_id",
            "source",
            "title",
            "published_at",
            "score",
            "start",
            "end",
            "text",
            "citation",
        }
    repeated = _call(
        _server(), "janus_retrieve_search", query="guidance", as_of=T60_ISO
    )
    assert json.dumps(payload, sort_keys=True) == json.dumps(repeated, sort_keys=True)


def test_entity_and_source_filters_apply_after_the_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    server = _server()

    beta = _call(
        server,
        "janus_retrieve_search",
        query="estimates",
        as_of=T60_ISO,
        entity="BETA",
    )
    assert [hit["doc_id"] for hit in beta["hits"]] == ["d3"]

    filings = _call(
        server,
        "janus_retrieve_search",
        query="guidance",
        as_of=T60_ISO,
        source="filings",
    )
    assert [hit["doc_id"] for hit in filings["hits"]] == ["d1"]


def test_limit_and_offset_page_without_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    server = _server()

    first = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T60_ISO, limit=1
    )
    assert [hit["doc_id"] for hit in first["hits"]] == ["d2"]
    assert first["returned"] == 1
    assert first["has_more"] is True

    second = _call(
        server,
        "janus_retrieve_search",
        query="guidance",
        as_of=T60_ISO,
        limit=1,
        offset=1,
    )
    assert [hit["doc_id"] for hit in second["hits"]] == ["d1"]
    assert second["offset"] == 1
    assert second["has_more"] is False

    empty_tail = _call(
        server,
        "janus_retrieve_search",
        query="guidance",
        as_of=T60_ISO,
        limit=1,
        offset=5,
    )
    assert empty_tail["hits"] == []
    assert empty_tail["returned"] == 0
    assert empty_tail["has_more"] is False

    too_big = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T60_ISO, limit=1001
    )
    assert too_big["error"]["code"] == "limit_out_of_range"

    negative = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T60_ISO, offset=-1
    )
    assert negative["error"]["code"] == "offset_out_of_range"

    service = _service()
    for bad_limit in (0, 1001, "3", True):
        with pytest.raises(InputBoundsError) as excinfo:
            service.retrieve_search("guidance", T60_ISO, limit=bad_limit)
        assert excinfo.value.code == "limit_out_of_range"
    with pytest.raises(InputBoundsError) as excinfo:
        service.retrieve_search("guidance", T60_ISO, offset=-1)
    assert excinfo.value.code == "offset_out_of_range"


def test_an_empty_result_is_a_zero_row_success_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    payload = _call(
        _server(), "janus_retrieve_search", query="unobtainium", as_of=T60_ISO
    )

    assert payload["hits"] == []
    assert payload["returned"] == 0
    assert payload["has_more"] is False
    assert "error" not in payload


def test_search_and_cite_honour_published_at_and_observed_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    server = _server()

    early = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T1_ISO
    )
    assert [hit["doc_id"] for hit in early["hits"]] == ["d1"]

    middle = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T60_ISO
    )
    assert {hit["doc_id"] for hit in middle["hits"]} == {"d1", "d2"}

    observed = _call(
        server, "janus_retrieve_search", query="restated", as_of=T60_ISO
    )
    assert observed["hits"] == []
    after_observe = _call(
        server, "janus_retrieve_search", query="restated", as_of=T90_ISO
    )
    assert [hit["doc_id"] for hit in after_observe["hits"]] == ["d4"]


def test_the_cut_is_normalized_to_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    payload = _call(
        _server(),
        "janus_retrieve_search",
        query="guidance",
        as_of="2026-01-02T08:00:00+08:00",
    )

    assert payload["as_of"] == "2026-01-02T00:00:00+00:00"
    assert [hit["doc_id"] for hit in payload["hits"]] == ["d1"]


def test_cite_returns_the_exact_span_and_requested_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    payload = _call(
        _server(), "janus_retrieve_cite", chunk_id="d1#0", as_of=T1_ISO
    )

    assert payload["doc_id"] == "d1"
    assert payload["chunk_id"] == "d1#0"
    assert payload["source"] == "filings"
    assert payload["requested_as_of"] == T1_ISO
    assert payload["excerpt"].startswith("ACME raised guidance")
    assert payload["excerpt"] in _docs()[0].text
    assert payload["start"] < payload["end"]


@pytest.mark.parametrize("chunk_id", ["d2#0", "d4#0"])
def test_cite_refuses_a_document_not_visible_at_the_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk_id: str
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    payload = _call(
        _server(),
        "janus_retrieve_cite",
        chunk_id=chunk_id,
        as_of=T1_ISO if chunk_id == "d2#0" else T60_ISO,
    )

    assert payload["error"]["code"] == "retrieval_document_not_visible"
    assert "excerpt" not in json.dumps(payload)
    assert "ACME" not in json.dumps(payload)


def test_cite_unknown_chunk_is_a_stable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    payload = _call(
        _server(), "janus_retrieve_cite", chunk_id="nope#9", as_of=T1_ISO
    )

    assert payload["error"]["code"] == "retrieval_chunk_not_found"


def test_unset_index_is_unavailable_not_an_empty_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV, raising=False)
    server = _server()

    search = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T1_ISO
    )
    cite = _call(server, "janus_retrieve_cite", chunk_id="d1#0", as_of=T1_ISO)
    assert search["error"]["code"] == "retrieval_index_unavailable"
    assert cite["error"]["code"] == "retrieval_index_unavailable"

    monkeypatch.setenv(ENV, "   ")
    blank = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T1_ISO
    )
    assert blank["error"]["code"] == "retrieval_index_unavailable"


def test_missing_and_corrupt_indexes_are_invalid_without_leaking_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _server()
    missing = tmp_path / "missing.json"
    monkeypatch.setenv(ENV, str(missing))
    payload = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T1_ISO
    )

    assert payload["error"]["code"] == "retrieval_index_invalid"
    rendered = json.dumps(payload)
    assert str(tmp_path) not in rendered
    assert "Traceback" not in rendered
    assert "<path>" in payload["error"]["message"]

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv(ENV, str(corrupt))
    broken = _call(server, "janus_retrieve_cite", chunk_id="d1#0", as_of=T1_ISO)
    assert broken["error"]["code"] == "retrieval_index_invalid"
    assert str(tmp_path) not in json.dumps(broken)
    assert "Traceback" not in json.dumps(broken)


@pytest.mark.parametrize("value", ["2026-01-02T00:00:00", "not-a-time"])
def test_naive_or_unparseable_as_of_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    server = _server()

    search = _call(
        server, "janus_retrieve_search", query="guidance", as_of=value
    )
    cite = _call(server, "janus_retrieve_cite", chunk_id="d1#0", as_of=value)

    assert search["error"]["message"].startswith("as_of")
    assert cite["error"]["message"].startswith("as_of")
    assert "hits" not in search
    assert "excerpt" not in cite


def test_empty_query_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    payload = _call(
        _server(), "janus_retrieve_search", query="   ", as_of=T1_ISO
    )

    assert payload["error"]["code"] == "retrieval_document_invalid"
    assert "query" in payload["error"]["message"]


def test_write_only_caller_is_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    service = _service(scopes=["write"])
    with pytest.raises(AuthorizationError) as excinfo:
        service.retrieve_search("guidance", T1_ISO)
    assert excinfo.value.code == "scope_denied"
    with pytest.raises(AuthorizationError) as excinfo:
        service.retrieve_cite("d1#0", T1_ISO)
    assert excinfo.value.code == "scope_denied"

    server = _server(scopes=["write"])
    search = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T1_ISO
    )
    cite = _call(server, "janus_retrieve_cite", chunk_id="d1#0", as_of=T1_ISO)
    assert search["error"]["code"] == "scope_denied"
    assert cite["error"]["code"] == "scope_denied"


def test_no_tool_argument_accepts_an_index_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, str(_write_index(tmp_path)))
    service = _service()

    with pytest.raises(TypeError):
        service.retrieve_search("guidance", T1_ISO, path=str(tmp_path / "other.json"))
    with pytest.raises(TypeError):
        service.retrieve_cite("d1#0", T1_ISO, index_path=str(tmp_path / "other.json"))


def test_retrieval_payloads_are_shaped_and_normal_citations_keep_their_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shaped_text = "ACME\u202e guidance\u200b " + " ".join(["alpha"] * 2000)
    index = RetrievalIndex(
        [
            Document(
                doc_id="shaped",
                entity_id="ACME",
                source="filings",
                published_at=T0,
                title="ACME\u202e guidance\u200b",
                text=shaped_text,
            ),
            Document(
                doc_id="normal",
                entity_id="BETA",
                source="news",
                published_at=T0,
                title="BETA outlook",
                text="BETA guidance is steady.",
            ),
        ],
        chunk_chars=20_000,
    )
    path = tmp_path / "retrieval.index.json"
    index.save(path)
    monkeypatch.setenv(ENV, str(path))
    server = _server()

    search = _call(
        server, "janus_retrieve_search", query="guidance", as_of=T1_ISO
    )
    assert search["provenance"] == "stored"
    ordered_docs = [hit["doc_id"] for hit in search["hits"]]
    hits = {hit["doc_id"]: hit for hit in search["hits"]}
    shaped = hits["shaped"]
    shaped_index = ordered_docs.index("shaped")
    assert "\ufffd" in shaped["title"]
    assert "\u202e" not in shaped["title"] and "\u200b" not in shaped["title"]
    assert shaped["text"].startswith("ACME\ufffd guidance\ufffd ")
    assert "[truncated " in shaped["text"]
    assert shaped["citation"]["excerpt"].startswith("ACME\ufffd guidance\ufffd ")
    assert "[truncated " in shaped["citation"]["excerpt"]
    assert "provenance" not in shaped["citation"]
    assert f"hits.{shaped_index}.text" in search["truncated_fields"]
    assert f"hits.{shaped_index}.citation.excerpt" in search["truncated_fields"]
    assert shaped["start"] == 0
    assert shaped["end"] == len(shaped_text)
    assert "\u202e" not in shaped["text"] and "\u200b" not in shaped["text"]
    # #923's SearchHit key set is unchanged: provenance lives on the page.
    assert set(shaped) == {
        "chunk_id",
        "doc_id",
        "entity_id",
        "source",
        "title",
        "published_at",
        "score",
        "start",
        "end",
        "text",
        "citation",
    }

    normal = hits["normal"]
    assert normal["title"] == "BETA outlook"
    assert normal["text"] == "BETA guidance is steady."
    assert "truncated" not in normal["text"]

    shaped_cite = _call(
        server, "janus_retrieve_cite", chunk_id="shaped#0", as_of=T1_ISO
    )
    assert shaped_cite["provenance"] == "stored"
    assert shaped_cite["excerpt"].startswith("ACME\ufffd guidance\ufffd ")
    assert "[truncated " in shaped_cite["excerpt"]
    assert shaped_cite["truncated_fields"] == ["excerpt"]
    assert shaped_cite["start"] == 0
    assert shaped_cite["end"] == len(shaped_text)

    normal_cite = _call(
        server, "janus_retrieve_cite", chunk_id="normal#0", as_of=T1_ISO
    )
    assert normal_cite["provenance"] == "stored"
    assert normal_cite["excerpt"] == "BETA guidance is steady."
    assert normal_cite["start"] == 0
    assert normal_cite["end"] == len("BETA guidance is steady.")
    assert "truncated_fields" not in normal_cite
