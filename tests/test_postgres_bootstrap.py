"""The Postgres v1 bootstrap: static DDL and an optional live smoke test."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.postgres_bootstrap import _redacted

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "postgres_bootstrap.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPT), *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_emit_prints_the_v1_tables_without_sqlite_only_syntax() -> None:
    result = _run("--emit")
    assert result.returncode == 0, result.stderr
    assert result.stdout == _run("--emit").stdout
    sql = result.stdout.lower()
    for table in (
        "observation", "thesis", "prediction", "outcome", "persona", "review", "schema_migrations",
    ):
        assert f"create table if not exists {table}" in sql
    for forbidden in ("autoincrement", "pragma", "sqlite_master", "strftime"):
        assert forbidden not in sql
    assert sql.count(";") == sql.count("create table") + sql.count("create index")


@pytest.mark.parametrize("dsn", ["sqlite:///tmp/janus.db", "mysql://user:hunter2@host/db"])
def test_apply_refuses_a_non_postgres_dsn(dsn: str) -> None:
    result = _run("--apply", "--dsn", dsn)
    assert result.returncode == 2
    assert "unsupported dsn" in result.stderr
    assert "sqlite:///" not in result.stderr
    assert "hunter2" not in result.stderr and "user" not in result.stderr


def test_apply_never_echoes_a_malformed_postgres_dsn() -> None:
    pytest.importorskip("psycopg", reason="psycopg is not installed")
    result = _run("--apply", "--dsn", 'postgresql://user:pa"ss@[bad/db')
    assert result.returncode == 2
    for part in ("pa", "ss@", "bad/db", "postgresql://"):
        assert part not in result.stderr


@pytest.mark.parametrize("message,dsn", [
    ('invalid URI: "postgresql://user:s3cr3t@[bad/db"', "postgresql://user:s3cr3t@[bad/db"),
    ('invalid URI: "postgresql://user:pa"ss@[bad/db"', 'postgresql://user:pa"ss@[bad/db'),
    ('unexpected spaces found in "my s3cr3t"', "postgresql://user:my s3cr3t@[bad/db"),
])
def test_redacted_masks_the_dsn_and_a_quoted_password(message: str, dsn: str) -> None:
    out = _redacted(message, dsn)
    assert "postgresql://" not in out and "s3cr3t" not in out and "ss@" not in out


def test_usage_errors() -> None:
    result = _run("--apply")
    assert result.returncode == 2 and "--apply requires --dsn" in result.stderr
    result = _run("--emit", "--dsn", "postgresql://user:pass@localhost/janus")
    assert result.returncode == 2 and "only applies with --apply" in result.stderr
    assert _run("--emit", "--apply", "--dsn", "postgresql://u:p@h/db").returncode == 2


@pytest.mark.skipif(not os.environ.get("JANUS_POSTGRES_DSN"), reason="JANUS_POSTGRES_DSN is not set")
def test_apply_is_idempotent_on_a_live_database() -> None:
    dsn = os.environ["JANUS_POSTGRES_DSN"]
    pytest.importorskip("psycopg", reason="psycopg is not installed")
    first, second = _run("--apply", "--dsn", dsn), _run("--apply", "--dsn", dsn)
    assert first.returncode == 0 and "applied" in first.stdout, first.stderr
    assert second.returncode == 0, second.stderr
    import psycopg
    with psycopg.connect(dsn) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone()[0] == 1
        cursor.execute("SELECT to_regclass('public.observation') IS NOT NULL")
        assert cursor.fetchone()[0] is True
