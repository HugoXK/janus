"""The Postgres v1 bootstrap: static DDL and an optional live smoke test."""

import hashlib
import json
import contextlib
import io
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from scripts.postgres_bootstrap import _redacted

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "postgres_bootstrap.py"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPT), *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=False,
                          env={**os.environ, **(env or {})})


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


def _manifest() -> dict:
    result = _run("--emit", "--manifest")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _emitted_statements() -> list[str]:
    return [part.strip() for part in _run("--emit").stdout.split(";") if part.strip()]


def test_emit_manifest_is_one_json_object_without_sql() -> None:
    result = _run("--emit", "--manifest")
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert set(document) == {"schema_version", "statements", "manifest_sha256"}
    assert document["schema_version"] == 1
    assert result.stdout.count("\n") == 1 and ";" not in result.stdout
    assert len(document["statements"]) == len(_emitted_statements())
    for index, entry in enumerate(document["statements"]):
        assert entry["index"] == index
        assert set(entry) == {"index", "sha256", "head"}
        assert len(entry["sha256"]) == 64
        int(entry["sha256"], 16)
        assert len(entry["head"]) <= 60 and "\n" not in entry["head"]


def test_manifest_digests_cover_the_statement_text_and_canonical_body() -> None:
    document = _manifest()
    for entry, text in zip(document["statements"], _emitted_statements(), strict=True):
        assert entry["sha256"] == hashlib.sha256(text.encode()).hexdigest()
        assert entry["head"] == text.replace("\n", " ")[:60]
    body = {"schema_version": document["schema_version"], "statements": document["statements"]}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    assert document["manifest_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()


def test_manifest_is_stable_across_runs_and_environments() -> None:
    first = _run("--emit", "--manifest", env={"PYTHONHASHSEED": "0", "LC_ALL": "C"})
    second = _run("--emit", "--manifest", env={"PYTHONHASHSEED": "12345", "LC_ALL": "C.UTF-8"})
    assert first.stdout == second.stdout


def test_verify_accepts_the_checked_in_manifest() -> None:
    result = _run("--verify")
    assert result.returncode == 0, result.stderr
    assert "15 statements match" in result.stdout


def test_verify_names_the_first_drifted_statement(tmp_path: Path) -> None:
    document = _manifest()
    document["statements"][5]["sha256"] = "0" * 64
    target = tmp_path / "manifest.json"
    target.write_text(json.dumps(document))
    result = _run("--verify", str(target))
    assert result.returncode == 1
    assert "statement 5 drifted" in result.stderr
    assert document["statements"][5]["head"][:20] in result.stderr


def test_verify_names_a_statement_missing_from_the_manifest(tmp_path: Path) -> None:
    document = _manifest()
    dropped = document["statements"].pop()
    target = tmp_path / "manifest.json"
    target.write_text(json.dumps(document))
    result = _run("--verify", str(target))
    assert result.returncode == 1
    assert f"statement {dropped['index']} is missing" in result.stderr
    assert dropped["head"][:20] in result.stderr


def test_verify_refuses_an_unreadable_manifest(tmp_path: Path) -> None:
    result = _run("--verify", str(tmp_path / "missing.json"))
    assert result.returncode == 2
    assert "cannot read" in result.stderr


# --- #830: pgvector is an extra, and --with-vector is one named statement ----

VECTOR = "CREATE EXTENSION IF NOT EXISTS vector;"


def test_pgvector_is_installed_only_through_the_postgres_extra() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extra = project["optional-dependencies"]["postgres"]

    assert any(entry.startswith("psycopg") for entry in extra)
    assert any(entry.startswith("pgvector") for entry in extra)
    runtime = " ".join(project["dependencies"])
    assert "psycopg" not in runtime
    assert "pgvector" not in runtime


def test_with_vector_prepends_exactly_one_statement() -> None:
    plain = _run("--emit")
    vector = _run("--emit", "--with-vector")

    assert vector.returncode == 0, vector.stderr
    assert vector.stdout.startswith(VECTOR + "\n")
    assert vector.stdout[len(VECTOR) + 1 :] == plain.stdout
    assert vector.stdout.count("CREATE EXTENSION") == 1


def test_emit_without_the_flag_is_unchanged() -> None:
    assert "CREATE EXTENSION" not in _run("--emit").stdout


def test_the_manifest_covers_the_ddl_but_not_the_extension() -> None:
    """--with-vector is an operator action, so it stays out of the digest."""

    plain = _run("--emit", "--manifest").stdout
    assert _run("--emit", "--with-vector", "--manifest").stdout == plain


def test_the_extension_failure_is_named_and_the_driver_still_wins(monkeypatch) -> None:
    from scripts import postgres_bootstrap as module

    class Boom(Exception):
        pass

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, statement):
            raise Boom(f"could not open extension control file: {statement}")

    class Silent:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Connection(Silent):
        def cursor(self):
            return Cursor()

        def transaction(self):
            return Silent()

    fake = type("psycopg", (), {"connect": staticmethod(lambda dsn: Connection())})
    monkeypatch.setitem(sys.modules, "psycopg", fake)

    errors = io.StringIO()
    with contextlib.redirect_stderr(errors):
        code = module._apply("postgresql://127.0.0.1:1/none", with_vector=True)

    assert code == 2
    assert errors.getvalue().strip() == (
        "error: extension_missing: vector; run CREATE EXTENSION vector as a superuser"
    )

    monkeypatch.setitem(sys.modules, "psycopg", None)
    errors = io.StringIO()
    with contextlib.redirect_stderr(errors):
        code = module._apply("postgresql://127.0.0.1:1/none", with_vector=True)
    assert code == 2
    assert errors.getvalue().strip().startswith("error: postgres driver not installed")
