"""Shared fixtures for the store contract suite (#873).

The SQLite half always runs. The PostgreSQL half is a named skip when
``JANUS_TEST_PG_DSN`` is unset, never a silent pass: the contract test module
asserts both the skip reason and that every contract case is collected for both
backends.
"""

from __future__ import annotations

import os
import uuid
from typing import Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest

POSTGRES_SKIP_REASON = "JANUS_TEST_PG_DSN not set: postgres half not run"


def _dsn_with_search_path(dsn: str, schema: str) -> str:
    """Point the base DSN at one fresh schema without changing its credentials."""

    parts = urlsplit(dsn)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "options"
    ]
    query.append(("options", f"-csearch_path={schema}"))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


@pytest.fixture
def postgres_dsn() -> Iterator[str]:
    """Yield a DSN scoped to a fresh schema; skip with a named reason if unset."""

    base = os.environ.get("JANUS_TEST_PG_DSN")
    if not base:
        pytest.skip(reason=POSTGRES_SKIP_REASON)

    import psycopg

    schema = f"janus_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(base, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    try:
        yield _dsn_with_search_path(base, schema)
    finally:
        with psycopg.connect(base, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture(
    params=[
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres"),
    ]
)
def backend(request, tmp_path) -> Iterator[object]:
    """Yield one fresh, migrated store for each backend name."""

    from janus.memory.store import JanusStore

    if request.param == "sqlite":
        target = str(tmp_path / "store-contract.db")
    else:
        target = request.getfixturevalue("postgres_dsn")
    store = JanusStore(target)
    try:
        yield store
    finally:
        store.close()
