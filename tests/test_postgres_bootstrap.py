"""The Postgres v1 bootstrap: static DDL and an optional live smoke test."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "postgres_bootstrap.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_emit_prints_the_v1_tables_without_sqlite_only_syntax() -> None:
    result = _run("--emit")
    assert result.returncode == 0, result.stderr
    sql = result.stdout.lower()
    for table in (
        "observation",
        "thesis",
        "prediction",
        "outcome",
        "persona",
        "review",
        "schema_migrations",
    ):
        assert f"create table if not exists {table}" in sql
    for forbidden in ("autoincrement", "pragma", "sqlite_master", "strftime"):
        assert forbidden not in sql
    assert sql.count(";") == sql.count("create table") + sql.count("create index")


def test_emit_is_deterministic() -> None:
    first = _run("--emit")
    second = _run("--emit")
    assert first.returncode == second.returncode == 0
    assert first.stdout == second.stdout


def test_apply_refuses_a_non_postgres_dsn() -> None:
    result = _run("--apply", "--dsn", "sqlite:///tmp/janus.db")
    assert result.returncode == 2
    assert "unsupported dsn" in result.stderr
    assert "sqlite" in result.stderr
    assert "sqlite:///" not in result.stderr


def test_apply_never_echoes_the_credentials_of_a_wrong_dsn() -> None:
    result = _run("--apply", "--dsn", "mysql://user:hunter2@host/db")
    assert result.returncode == 2
    assert "hunter2" not in result.stderr
    assert "user" not in result.stderr
    assert "unsupported dsn" in result.stderr
    assert "mysql" in result.stderr


def test_apply_without_a_dsn_is_a_usage_error() -> None:
    result = _run("--apply")
    assert result.returncode == 2
    assert "--apply requires --dsn" in result.stderr


def test_emit_and_apply_are_exclusive() -> None:
    result = _run("--emit", "--apply", "--dsn", "postgresql://user:pass@localhost/janus")
    assert result.returncode == 2


def test_dsn_with_emit_is_refused() -> None:
    result = _run("--emit", "--dsn", "postgresql://user:pass@localhost/janus")
    assert result.returncode == 2
    assert "only applies with --apply" in result.stderr


@pytest.mark.skipif(
    not os.environ.get("JANUS_POSTGRES_DSN"),
    reason="JANUS_POSTGRES_DSN is not set",
)
def test_apply_is_idempotent_on_a_live_database() -> None:
    dsn = os.environ["JANUS_POSTGRES_DSN"]
    pytest.importorskip("psycopg", reason="psycopg is not installed")

    first = _run("--apply", "--dsn", dsn)
    assert first.returncode == 0, first.stderr
    assert "applied" in first.stdout
    second = _run("--apply", "--dsn", dsn)
    assert second.returncode == 0, second.stderr

    import psycopg

    with psycopg.connect(dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone()[0] == 1
            cursor.execute("SELECT to_regclass('public.observation') IS NOT NULL")
            assert cursor.fetchone()[0] is True
