"""Point-in-time lexical retrieval and exact citation spans."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.retrieval.index import (
    INDEX_VERSION,
    Document,
    DocumentError,
    IndexFormatError,
    RetrievalIndex,
    chunk_spans,
    tokenize,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
runner = CliRunner()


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
    ]


def test_chunk_spans_are_exact_substrings() -> None:
    text = "First sentence. Second sentence is longer. Third."
    spans = chunk_spans(text, max_chars=100)
    assert spans
    for start, end in spans:
        assert text[start:end] == text[start:end].strip()
        assert text[start:end] in text


def test_chunk_spans_cover_the_text_in_order() -> None:
    text = "alpha beta gamma. " * 300
    spans = chunk_spans(text, max_chars=200)
    assert spans[0][0] < spans[1][0]
    assert all(end - start <= 200 for start, end in spans)
    joined = "".join(text[start:end] for start, end in spans)
    assert "".join(text.split()) == "".join(joined.split())


def test_chunk_spans_hard_split_a_long_wordless_run() -> None:
    text = "x" * 250
    spans = chunk_spans(text, max_chars=100)
    assert len(spans) == 3
    assert "".join(text[start:end] for start, end in spans) == text


def test_a_future_document_is_invisible_at_the_cut() -> None:
    index = RetrievalIndex(_docs())
    early = index.search("guidance", as_of=T0 + timedelta(days=1))
    assert {hit.document.doc_id for hit in early} == {"d1"}
    later = index.search("guidance", as_of=T0 + timedelta(days=60))
    assert {"d1", "d2"} <= {hit.document.doc_id for hit in later}


def test_observed_at_hides_a_backfilled_document() -> None:
    doc = Document(
        doc_id="d4",
        entity_id="ACME",
        source="filings",
        published_at=T0,
        observed_at=T0 + timedelta(days=90),
        text="ACME guidance was restated after the audit.",
    )
    index = RetrievalIndex([doc])
    assert index.search("guidance", as_of=T0 + timedelta(days=10)) == []
    assert len(index.search("guidance", as_of=T0 + timedelta(days=100))) == 1


def test_relevance_orders_the_matching_chunk_first() -> None:
    index = RetrievalIndex(_docs())
    hits = index.search("revenue guidance margins", as_of=T0 + timedelta(days=1))
    assert hits[0].document.doc_id == "d1"
    assert hits[0].score > 0


def test_entity_and_source_filters_apply_after_the_cut() -> None:
    index = RetrievalIndex(_docs())
    hits = index.search("estimates", as_of=T0 + timedelta(days=1), entity_id="BETA")
    assert [hit.document.doc_id for hit in hits] == ["d3"]
    assert index.search("estimates", as_of=T0, source="filings") == []


def test_ties_break_on_doc_id_and_chunk_index() -> None:
    first = Document(
        doc_id="a", entity_id="X", source="s", published_at=T0, text="same words"
    )
    second = Document(
        doc_id="b", entity_id="X", source="s", published_at=T0, text="same words"
    )
    index = RetrievalIndex([second, first])
    hits = index.search("same", as_of=T0, limit=5)
    assert [hit.document.doc_id for hit in hits] == ["a", "b"]


def test_citation_reproduces_the_exact_span() -> None:
    index = RetrievalIndex(_docs())
    hit = index.search("revenue", as_of=T0)[0]
    citation = index.citation(hit.chunk.chunk_id)
    assert citation.excerpt == hit.document.text[citation.start : citation.end]
    assert citation.doc_id == hit.document.doc_id


def test_save_and_load_preserve_the_digest(tmp_path: Path) -> None:
    index = RetrievalIndex(_docs())
    target = tmp_path / "index.json"
    digest = index.save(target)
    loaded = RetrievalIndex.load(target)
    assert loaded.digest() == digest
    assert len(loaded.documents) == 3


def test_a_tampered_chunk_is_refused(tmp_path: Path) -> None:
    index = RetrievalIndex(_docs())
    target = tmp_path / "index.json"
    index.save(target)
    raw = json.loads(target.read_text())
    raw["chunks"][0]["text"] = "rewritten"
    target.write_text(json.dumps(raw))
    with pytest.raises(IndexFormatError):
        RetrievalIndex.load(target)


def test_an_unknown_version_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "index.json"
    target.write_text(json.dumps({"version": "retrieval-index-v0"}))
    with pytest.raises(IndexFormatError):
        RetrievalIndex.load(target)


def test_duplicate_document_ids_are_refused() -> None:
    doc = _docs()[0]
    with pytest.raises(DocumentError):
        RetrievalIndex([doc, doc])


def test_a_naive_as_of_is_refused() -> None:
    index = RetrievalIndex(_docs())
    with pytest.raises(DocumentError):
        index.search("guidance", as_of=datetime(2026, 1, 2))


def test_tokenize_keeps_cjk_characters_and_words() -> None:
    assert tokenize("ACME 上调指引 Guidance!") == [
        "acme",
        "上",
        "调",
        "指",
        "引",
        "guidance",
    ]


def test_cli_build_search_and_cite(tmp_path: Path) -> None:
    source = tmp_path / "docs.jsonl"
    source.write_text(
        "\n".join(json.dumps(doc.to_dict()) for doc in _docs()) + "\n",
        encoding="utf-8",
    )
    index_path = tmp_path / "index.json"

    built = runner.invoke(
        app,
        ["retrieve", "build", "--input", str(source), "--out", str(index_path), "--json"],
    )
    assert built.exit_code == 0, built.output
    payload = json.loads(built.output)
    assert payload["documents"] == 3

    search = runner.invoke(
        app,
        [
            "retrieve",
            "search",
            "guidance revenue",
            "--index",
            str(index_path),
            "--as-of",
            T0.isoformat(),
            "--json",
        ],
    )
    assert search.exit_code == 0, search.output
    hits = json.loads(search.output)["hits"]
    assert hits and hits[0]["doc_id"] == "d1"

    cite = runner.invoke(
        app,
        ["retrieve", "cite", hits[0]["chunk_id"], "--index", str(index_path), "--json"],
    )
    assert cite.exit_code == 0, cite.output
    citation = json.loads(cite.output)
    assert citation["doc_id"] == "d1"
    assert citation["excerpt"] == hits[0]["text"]


def test_cli_search_refuses_a_naive_as_of(tmp_path: Path) -> None:
    index_path = tmp_path / "index.json"
    RetrievalIndex(_docs()).save(index_path)
    result = runner.invoke(
        app,
        [
            "retrieve",
            "search",
            "guidance",
            "--index",
            str(index_path),
            "--as-of",
            "2026-01-02",
        ],
    )
    assert result.exit_code == 2


def test_index_version_is_stamped(tmp_path: Path) -> None:
    target = tmp_path / "index.json"
    RetrievalIndex(_docs()).save(target)
    assert json.loads(target.read_text())["version"] == INDEX_VERSION
