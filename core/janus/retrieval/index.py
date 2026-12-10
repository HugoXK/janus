"""Point-in-time document retrieval with exact citation spans.

Janus already keeps observations, transcripts and source spans, but there is no
way to ask a corpus "what did we know at this cut that mentions this claim".
This module adds a small, deterministic lexical index:

* a :class:`Document` is visible only when its *available* time (the later of
  ``published_at`` and ``observed_at``) is at or before the requested ``as_of``;
* text is split into :class:`Chunk` objects that carry exact ``[start, end]``
  offsets into the original document, so a hit can be cited without re-reading
  or re-parsing the source;
* ranking is Okapi BM25 with a fixed ``k1``/``b`` and a deterministic
  tie-break on ``(doc_id, chunk_index)``, so the same index and query return the
  same order on every machine;
* the index is one versioned JSON file whose digest is stable across a save and
  reload.

It is lexical, not semantic: no embedding model, no network and no opaque
ranking. That is deliberate for a research record that must replay. A later
card can add a vector channel beside this one without changing the citation
contract.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

INDEX_VERSION = "retrieval-index-v1"
DEFAULT_CHUNK_CHARS = 900
MIN_CHUNK_CHARS = 100
MAX_CHUNK_CHARS = 20_000
BM25_K1 = 1.5
BM25_B = 0.75
MAX_INDEX_BYTES = 256 * 1024 * 1024

#: English/Numeric words and one CJK character each. Splitting CJK per
#: character keeps the index usable without a segmentation dependency; it is
#: coarser than a tokenizer but deterministic and adequate for citation lookup.
_TOKEN = re.compile(r"[a-z0-9_]+|[\u3400-\u4dbf\u4e00-\u9fff]")
_SENTENCE_END = ".!?\n\u3002\uff01\uff1f"
_TRIM = " \t\r\n"


class RetrievalError(ValueError):
    """Base class for retrieval failures; ``code`` is stable for callers."""

    code = "retrieval_error"


class DocumentError(RetrievalError):
    """A document or query argument is invalid."""

    code = "retrieval_document_invalid"


class IndexFormatError(RetrievalError):
    """A saved index is missing, oversized or structurally invalid."""

    code = "retrieval_index_invalid"


def _aware(value: datetime | str, *, name: str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise DocumentError(f"{name} must be an ISO-8601 timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise DocumentError(f"{name} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _require_text(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise DocumentError(f"{name} must be a string")
    if not allow_empty and not value.strip():
        raise DocumentError(f"{name} must not be empty")
    return value


@dataclass(frozen=True)
class Document:
    """One source document and the time it became available to Janus."""

    doc_id: str
    entity_id: str
    source: str
    published_at: datetime
    text: str
    title: str = ""
    url: str = ""
    observed_at: datetime | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_text(self.doc_id, "doc_id")
        _require_text(self.entity_id, "entity_id")
        _require_text(self.source, "source")
        _require_text(self.text, "text")
        _require_text(self.title, "title", allow_empty=True)
        _require_text(self.url, "url", allow_empty=True)
        object.__setattr__(self, "published_at", _aware(self.published_at, name="published_at"))
        if self.observed_at is not None:
            object.__setattr__(self, "observed_at", _aware(self.observed_at, name="observed_at"))
        if not isinstance(self.metadata, Mapping):
            raise DocumentError("metadata must be a mapping")
        # Copy so a caller mutating its dict cannot change an indexed document.
        object.__setattr__(self, "metadata", dict(self.metadata))

    @property
    def available_at(self) -> datetime:
        """When Janus could first have read this document."""

        if self.observed_at is None:
            return self.published_at
        return max(self.published_at, self.observed_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "entity_id": self.entity_id,
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "published_at": self.published_at.isoformat(),
            "observed_at": self.observed_at.isoformat() if self.observed_at else None,
            "text": self.text,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Document":
        if not isinstance(raw, Mapping):
            raise DocumentError("each document must be a JSON object")
        missing = [
            key
            for key in ("doc_id", "entity_id", "source", "published_at", "text")
            if key not in raw
        ]
        if missing:
            raise DocumentError("document is missing " + ", ".join(missing))
        metadata = raw.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise DocumentError("metadata must be a mapping")
        return cls(
            doc_id=raw["doc_id"],
            entity_id=raw["entity_id"],
            source=raw["source"],
            published_at=_aware(raw["published_at"], name="published_at"),
            observed_at=(
                _aware(raw["observed_at"], name="observed_at")
                if raw.get("observed_at") is not None
                else None
            ),
            text=raw["text"],
            title="" if raw.get("title") is None else raw["title"],
            url="" if raw.get("url") is None else raw["url"],
            metadata=dict(metadata),
        )


@dataclass(frozen=True)
class Chunk:
    """An exact span of one document, addressable by ``chunk_id``."""

    chunk_id: str
    doc_id: str
    index: int
    start: int
    end: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "index": self.index,
            "start": self.start,
            "end": self.end,
            "text": self.text,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Chunk":
        try:
            return cls(
                chunk_id=str(raw["chunk_id"]),
                doc_id=str(raw["doc_id"]),
                index=int(raw["index"]),
                start=int(raw["start"]),
                end=int(raw["end"]),
                text=str(raw["text"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise IndexFormatError("malformed chunk in index") from exc


@dataclass(frozen=True)
class Citation:
    """A verifiable pointer to the exact text a hit came from."""

    doc_id: str
    chunk_id: str
    source: str
    published_at: datetime
    start: int
    end: int
    excerpt: str
    url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "chunk_id": self.chunk_id,
            "source": self.source,
            "published_at": self.published_at.isoformat(),
            "start": self.start,
            "end": self.end,
            "excerpt": self.excerpt,
            "url": self.url,
        }


@dataclass(frozen=True)
class SearchHit:
    chunk: Chunk
    document: Document
    score: float

    @property
    def citation(self) -> Citation:
        return Citation(
            doc_id=self.document.doc_id,
            chunk_id=self.chunk.chunk_id,
            source=self.document.source,
            published_at=self.document.published_at,
            start=self.chunk.start,
            end=self.chunk.end,
            excerpt=self.chunk.text,
            url=self.document.url,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk.chunk_id,
            "doc_id": self.document.doc_id,
            "entity_id": self.document.entity_id,
            "source": self.document.source,
            "title": self.document.title,
            "published_at": self.document.published_at.isoformat(),
            "score": round(self.score, 6),
            "start": self.chunk.start,
            "end": self.chunk.end,
            "text": self.chunk.text,
            "citation": self.citation.to_dict(),
        }


def tokenize(text: str) -> list[str]:
    """Deterministic tokens: lowercase words, or one CJK character each."""

    return _TOKEN.findall(text.lower())


def chunk_spans(text: str, *, max_chars: int = DEFAULT_CHUNK_CHARS) -> list[tuple[int, int]]:
    """Split ``text`` into spans of at most ``max_chars``, snapping to a break.

    Offsets always point into the original ``text``; whitespace at a span edge
    is trimmed but the interior is untouched, so ``text[start:end]`` is exactly
    what a citation renders.
    """

    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise DocumentError("max_chars must be an integer")
    if not MIN_CHUNK_CHARS <= max_chars <= MAX_CHUNK_CHARS:
        raise DocumentError(
            f"max_chars must be between {MIN_CHUNK_CHARS} and {MAX_CHUNK_CHARS}"
        )
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    total = len(text)
    while start < total:
        end = min(total, start + max_chars)
        if end < total:
            window_start = start + max_chars // 2
            cut = max(text.rfind(char, window_start, end) for char in _SENTENCE_END)
            if cut >= window_start:
                end = cut + 1
            else:
                space = max(text.rfind(" ", window_start, end), text.rfind("\t", window_start, end))
                if space >= window_start:
                    end = space + 1
        left = start
        while left < end and text[left] in _TRIM:
            left += 1
        right = end
        while right > left and text[right - 1] in _TRIM:
            right -= 1
        if right > left:
            spans.append((left, right))
        start = end
    return spans


class RetrievalIndex:
    """A deterministic BM25 index over chunked documents."""

    def __init__(
        self,
        documents: Iterable[Document] = (),
        *,
        chunk_chars: int = DEFAULT_CHUNK_CHARS,
    ) -> None:
        if isinstance(chunk_chars, bool) or not isinstance(chunk_chars, int):
            raise DocumentError("chunk_chars must be an integer")
        if not MIN_CHUNK_CHARS <= chunk_chars <= MAX_CHUNK_CHARS:
            raise DocumentError(
                f"chunk_chars must be between {MIN_CHUNK_CHARS} and {MAX_CHUNK_CHARS}"
            )
        self.chunk_chars = chunk_chars
        self._documents: dict[str, Document] = {}
        self._chunks: list[Chunk] = []
        self._by_id: dict[str, Chunk] = {}
        self._tf: dict[str, dict[str, int]] = {}
        self._lengths: dict[str, int] = {}
        self._postings: dict[str, set[str]] = {}
        for document in documents:
            self.add(document)

    # -- construction ---------------------------------------------------
    def add(self, document: Document) -> None:
        if not isinstance(document, Document):
            raise DocumentError("add() needs a Document")
        if document.doc_id in self._documents:
            raise DocumentError(f"duplicate document id {document.doc_id!r}")
        self._documents[document.doc_id] = document
        for index, (start, end) in enumerate(
            chunk_spans(document.text, max_chars=self.chunk_chars)
        ):
            chunk = Chunk(
                chunk_id=f"{document.doc_id}#{index}",
                doc_id=document.doc_id,
                index=index,
                start=start,
                end=end,
                text=document.text[start:end],
            )
            self._chunks.append(chunk)
            self._by_id[chunk.chunk_id] = chunk
            counts: dict[str, int] = {}
            for token in tokenize(chunk.text):
                counts[token] = counts.get(token, 0) + 1
            self._tf[chunk.chunk_id] = counts
            self._lengths[chunk.chunk_id] = sum(counts.values())
            for token in counts:
                self._postings.setdefault(token, set()).add(chunk.chunk_id)

    @classmethod
    def build(
        cls, documents: Iterable[Document], *, chunk_chars: int = DEFAULT_CHUNK_CHARS
    ) -> "RetrievalIndex":
        return cls(documents, chunk_chars=chunk_chars)

    @classmethod
    def from_jsonl(
        cls, path: Path | str, *, chunk_chars: int = DEFAULT_CHUNK_CHARS
    ) -> "RetrievalIndex":
        target = Path(path)
        documents: list[Document] = []
        try:
            lines = target.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise DocumentError(f"cannot read documents: {exc}") from exc
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DocumentError(f"line {number}: invalid JSON: {exc}") from exc
            try:
                documents.append(Document.from_dict(raw))
            except DocumentError as exc:
                raise DocumentError(f"line {number}: {exc}") from exc
        return cls(documents, chunk_chars=chunk_chars)

    # -- reads ----------------------------------------------------------
    @property
    def documents(self) -> tuple[Document, ...]:
        return tuple(self._documents[key] for key in sorted(self._documents))

    @property
    def chunks(self) -> tuple[Chunk, ...]:
        return tuple(self._chunks)

    def document(self, doc_id: str) -> Document:
        try:
            return self._documents[doc_id]
        except KeyError as exc:
            raise DocumentError(f"unknown document {doc_id!r}") from exc

    def chunk(self, chunk_id: str) -> Chunk:
        try:
            return self._by_id[chunk_id]
        except KeyError as exc:
            raise DocumentError(f"unknown chunk {chunk_id!r}") from exc

    def citation(self, chunk_id: str) -> Citation:
        chunk = self.chunk(chunk_id)
        document = self.document(chunk.doc_id)
        return Citation(
            doc_id=document.doc_id,
            chunk_id=chunk.chunk_id,
            source=document.source,
            published_at=document.published_at,
            start=chunk.start,
            end=chunk.end,
            excerpt=chunk.text,
            url=document.url,
        )

    def search(
        self,
        query: str,
        *,
        as_of: datetime | str,
        limit: int = 10,
        entity_id: str | None = None,
        source: str | None = None,
    ) -> list[SearchHit]:
        """Return at most ``limit`` hits visible at ``as_of``.

        A document whose ``available_at`` is after the cut is invisible, even
        if it matches every query term. Scores are BM25; ties break on
        ``(doc_id, chunk_index)`` so the result is reproducible.
        """

        _require_text(query, "query")
        cut = _aware(as_of, name="as_of")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise DocumentError("limit must be an integer >= 1")
        terms = tokenize(query)
        if not terms:
            return []
        unique = list(dict.fromkeys(terms))
        candidates: set[str] = set()
        for term in unique:
            candidates |= self._postings.get(term, set())
        if not candidates:
            return []
        # BM25 statistics come from the set visible at the cut, not from the
        # whole index: a document published after it must not move an earlier
        # ranking, and its score must not leak into the answer (#780/B2).
        visible = {
            chunk.chunk_id
            for chunk in self._chunks
            if self._documents[chunk.doc_id].available_at <= cut
        }
        count = len(visible)
        if not count:
            return []
        average = sum(self._lengths[chunk_id] for chunk_id in visible) / count or 1.0
        frequencies = {
            term: sum(1 for chunk_id in visible if term in self._tf[chunk_id])
            for term in unique
        }
        scores: dict[str, float] = {}
        for chunk_id in candidates & visible:
            chunk = self._by_id[chunk_id]
            document = self._documents[chunk.doc_id]
            if entity_id is not None and document.entity_id != entity_id:
                continue
            if source is not None and document.source != source:
                continue
            score = 0.0
            counts = self._tf[chunk_id]
            length = self._lengths[chunk_id]
            for term in unique:
                frequency = counts.get(term, 0)
                if not frequency:
                    continue
                document_frequency = frequencies[term]
                idf = math.log(1.0 + (count - document_frequency + 0.5) / (document_frequency + 0.5))
                denominator = frequency + BM25_K1 * (
                    1.0 - BM25_B + BM25_B * length / average
                )
                score += idf * frequency * (BM25_K1 + 1.0) / denominator
            if score > 0:
                scores[chunk_id] = score
        ranked = sorted(
            scores,
            key=lambda chunk_id: (
                -scores[chunk_id],
                self._by_id[chunk_id].doc_id,
                self._by_id[chunk_id].index,
            ),
        )
        return [
            SearchHit(
                chunk=self._by_id[chunk_id],
                document=self._documents[self._by_id[chunk_id].doc_id],
                score=scores[chunk_id],
            )
            for chunk_id in ranked[:limit]
        ]

    # -- persistence ----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "version": INDEX_VERSION,
            "chunk_chars": self.chunk_chars,
            "documents": [self._documents[key].to_dict() for key in sorted(self._documents)],
            "chunks": [
                chunk.to_dict()
                for chunk in sorted(self._chunks, key=lambda c: (c.doc_id, c.index))
            ],
        }

    def digest(self) -> str:
        material = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    def save(self, path: Path | str) -> str:
        target = Path(path)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        size = len(payload.encode("utf-8"))
        if size > MAX_INDEX_BYTES:
            raise DocumentError(
                f"index is {size} bytes, over the {MAX_INDEX_BYTES}-byte cap"
            )
        # Compute the digest — which refuses non-finite metadata — before any
        # file is written, so a failed build never leaves an index behind.
        digest = self.digest()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")
        return digest

    @classmethod
    def load(cls, path: Path | str) -> "RetrievalIndex":
        target = Path(path)
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise IndexFormatError(f"cannot read index: {exc}") from exc
        if size > MAX_INDEX_BYTES:
            raise IndexFormatError(
                f"index is {size} bytes, over the {MAX_INDEX_BYTES}-byte cap"
            )
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise IndexFormatError(f"cannot read index: {exc}") from exc
        if len(raw) > MAX_INDEX_BYTES:
            raise IndexFormatError(
                f"index grew to {len(raw)} bytes, over the {MAX_INDEX_BYTES}-byte cap"
            )
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IndexFormatError(f"index is not valid JSON: {exc}") from exc
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RetrievalIndex":
        if not isinstance(raw, Mapping):
            raise IndexFormatError("index must be a JSON object")
        if raw.get("version") != INDEX_VERSION:
            raise IndexFormatError(
                f"unsupported index version {raw.get('version')!r}; "
                f"this build reads {INDEX_VERSION!r}"
            )
        try:
            chunk_chars = int(raw.get("chunk_chars", DEFAULT_CHUNK_CHARS))
        except (TypeError, ValueError) as exc:
            raise IndexFormatError("index chunk_chars must be an integer") from exc
        raw_documents = raw.get("documents")
        raw_chunks = raw.get("chunks")
        if not isinstance(raw_documents, list) or not isinstance(raw_chunks, list):
            raise IndexFormatError("index needs documents and chunks lists")
        try:
            documents = [Document.from_dict(item) for item in raw_documents]
        except DocumentError as exc:
            raise IndexFormatError(str(exc)) from exc
        index = cls(documents, chunk_chars=chunk_chars)
        if len(raw_chunks) != len(index._chunks):
            raise IndexFormatError(
                "index chunk list does not match its documents; rebuild it"
            )
        for position, item in enumerate(raw_chunks):
            stored = Chunk.from_dict(item) if isinstance(item, Mapping) else None
            expected = index._chunks[position]
            if stored is None or stored != expected:
                raise IndexFormatError(
                    f"index chunk {position} does not match the document text; rebuild it"
                )
        return index


def load_documents(rows: Iterable[Mapping[str, Any]]) -> list[Document]:
    """Validate an iterable of JSON objects as documents."""

    return [Document.from_dict(row) for row in rows]


def index_digest(index: RetrievalIndex) -> str:
    return index.digest()
