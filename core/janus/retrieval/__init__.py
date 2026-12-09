"""Point-in-time lexical retrieval with exact citation spans (#retrieval)."""

from .index import (
    DEFAULT_CHUNK_CHARS,
    INDEX_VERSION,
    Chunk,
    Citation,
    Document,
    DocumentError,
    IndexFormatError,
    RetrievalError,
    RetrievalIndex,
    SearchHit,
    chunk_spans,
    index_digest,
    load_documents,
    tokenize,
)

__all__ = [
    "DEFAULT_CHUNK_CHARS",
    "INDEX_VERSION",
    "Chunk",
    "Citation",
    "Document",
    "DocumentError",
    "IndexFormatError",
    "RetrievalError",
    "RetrievalIndex",
    "SearchHit",
    "chunk_spans",
    "index_digest",
    "load_documents",
    "tokenize",
]
