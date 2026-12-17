"""The per-caller store boundary: the path rule (#574) and the wiring (#575).

The two halves are tested together because the failure they guard against is
the same one: a caller whose research lands in someone else's database. The path
half proves a mapping is refused before it touches the filesystem; the wiring
half proves the process actually opens the file the rule named.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest


# #559 item 6: the SDK is optional, and only six of these tests need it -- the
# ones that actually build a server. Gating the file would retire 32 path-rule
# tests that run fine without it, so the gate sits at the dependency instead:
# every test that imports `janus.mcp.server` asks for the extra first, in place.
MCP_MISSING = "the mcp extra is not installed (`uv sync --extra mcp`)"

from janus.mcp.auth import AuditLedger, AuthorizationError
from janus.mcp.tenancy import (
    ENV_ISOLATION,
    TenancyError,
    caller_store_path,
    isolation_enabled,
    resolve_caller,
    store_digest,
)

TOKENS = {
    "callers": [
        {"id": "alice", "token": "alice-token-0001", "scopes": ["read", "write", "admin"]},
        {"id": "bob", "token": "bob-token-0002", "scopes": ["read", "write", "admin"]},
    ]
}

# #892: a configured password-bearing JANUS_DSN must never reach adoption output.
_DSN = "postgresql://u:hunter2@db.example:5432/janus"
_REDACTED_DSN = "postgresql://db.example:5432/janus"


def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caller: str) -> Path:
    """Put the process in isolated mode as ``caller`` and return the home."""

    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    monkeypatch.setenv(ENV_ISOLATION, "1")
    monkeypatch.setenv("JANUS_MCP_TOKENS", json.dumps(TOKENS))
    monkeypatch.setenv(
        "JANUS_MCP_TOKEN", "alice-token-0001" if caller == "alice" else "bob-token-0002"
    )
    return tmp_path


# -- #574: the pure path rule ------------------------------------------------


def test_path_shape(tmp_path: Path) -> None:
    path = caller_store_path(tmp_path, "alice")

    assert path == tmp_path / "callers" / "alice" / "janus.db"
    metadata = json.loads((tmp_path / "callers" / "alice" / "caller.json").read_text())
    assert metadata == {"caller_id": "alice"}
    # The card's as_of note: this slice decides the path, it does not open a
    # store, so no database file may appear.
    assert not path.exists()
    assert sorted(p.name for p in (tmp_path / "callers").iterdir()) == ["alice"]


def test_path_is_idempotent_for_one_spelling(tmp_path: Path) -> None:
    first = caller_store_path(tmp_path, "alice")
    second = caller_store_path(tmp_path, "alice")

    assert first == second
    assert sorted(p.name for p in (tmp_path / "callers").iterdir()) == ["alice"]


@pytest.mark.parametrize(
    "caller_id",
    [
        "../escape",
        "/etc/passwd",
        "Alice Smith",
        "",
        "a" * 65,
        # `re.match` with a `$` anchor accepts these, `re.fullmatch` does not:
        # without them a caller id can name a directory the published rule
        # refuses (#608 review F1).
        "foo\n",
        "foo\r",
    ],
)
def test_invalid_ids(tmp_path: Path, caller_id: str) -> None:
    with pytest.raises(TenancyError) as caught:
        caller_store_path(tmp_path, caller_id)

    assert caught.value.code == "caller_id_invalid"
    assert repr(caller_id) in caught.value.detail
    assert "^[a-z0-9][a-z0-9-]{0,63}$" in caught.value.detail
    # A refusal never creates anything: not the caller directory, not the
    # callers root.
    assert not (tmp_path / "callers").exists()


def test_collision(tmp_path: Path) -> None:
    first = caller_store_path(tmp_path, "Foo")

    with pytest.raises(TenancyError) as caught:
        caller_store_path(tmp_path, "foo")

    assert caught.value.code == "caller_id_collision"
    assert "'Foo'" in caught.value.detail
    assert "'foo'" in caught.value.detail
    # One directory: the second id did not get a store of its own, and the
    # first one was not rewritten.
    assert sorted(p.name for p in (tmp_path / "callers").iterdir()) == ["foo"]
    assert json.loads((first.parent / "caller.json").read_text()) == {"caller_id": "Foo"}


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE", "per-caller", "PER-CALLER"])
def test_isolation_switch_on(value: str) -> None:
    assert isolation_enabled({ENV_ISOLATION: value}) is True


def test_isolation_switch_defaults_on() -> None:
    """An unset switch means per-caller; the opt-in default protected nobody (#421)."""

    assert isolation_enabled({}) is True
    assert isolation_enabled({ENV_ISOLATION: ""}) is True


@pytest.mark.parametrize("value", ["shared", "0", "false", "no", "off", "SHARED"])
def test_isolation_switch_off(value: str) -> None:
    assert isolation_enabled({ENV_ISOLATION: value}) is False


def test_isolation_switch_refuses_a_typo() -> None:
    with pytest.raises(TenancyError) as caught:
        isolation_enabled({ENV_ISOLATION: "ture"})
    assert caught.value.code == "isolation_value_invalid"


def test_resolve_caller_authenticates_the_configured_token() -> None:
    caller = resolve_caller(
        {"JANUS_MCP_TOKENS": json.dumps(TOKENS), "JANUS_MCP_TOKEN": "bob-token-0002"}
    )
    assert caller.id == "bob"


def test_store_digest_is_twelve_hex_of_the_resolved_path(tmp_path: Path) -> None:
    path = tmp_path / "callers" / "alice" / "janus.db"
    expected = hashlib.sha256(os.path.realpath(str(path)).encode()).hexdigest()[:12]
    assert store_digest(path) == expected
    assert len(expected) == 12


def test_store_digest_ignores_the_spelling_of_the_same_file(tmp_path: Path) -> None:
    # One store, two paths: a symlinked home must not produce a second join key
    # for the same ``server.start`` row (#608 review F3).
    real = tmp_path / "home"
    (real / "callers" / "alice").mkdir(parents=True)
    (real / "callers" / "alice" / "janus.db").write_bytes(b"")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    assert store_digest(real / "callers" / "alice" / "janus.db") == store_digest(
        link / "callers" / "alice" / "janus.db"
    )


# -- #575: the wiring --------------------------------------------------------


def test_two_callers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("mcp", reason=MCP_MISSING)
    from janus.mcp.server import build_server
    from janus.memory.store import open_store

    home = _isolated(monkeypatch, tmp_path, "alice")
    build_server()

    alice_path = home / "callers" / "alice" / "janus.db"
    assert alice_path.exists(), "build_server did not open the caller store"

    # Write research through the store the server opened, then prove bob's
    # server — a second process, same home — cannot see it.
    from janus.mcp.service import JanusService

    alice = JanusService(open_store(alice_path))
    thesis = alice.create_thesis(
        entity_id="ACME",
        statement="ACME holds its trend.",
        horizon="1M",
        as_of="2026-01-01T00:00:00+00:00",
        falsifiers=["close below the 50-day average"],
    )

    _isolated(monkeypatch, tmp_path, "bob")
    build_server()
    bob_path = home / "callers" / "bob" / "janus.db"

    assert bob_path.exists()
    assert alice_path != bob_path
    bob_store = open_store(bob_path)
    assert bob_store.list_theses() == []
    assert bob_store.get_thesis(thesis["id"]) is None

    # And alice still has it: the isolation is not "nobody can read it".
    assert [row["id"] for row in alice.list_theses()] == [thesis["id"]]


def test_shared_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("mcp", reason=MCP_MISSING)
    from janus.mcp.server import build_server

    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    # #421 flipped the default to per-caller; `shared` is now explicit.
    monkeypatch.setenv(ENV_ISOLATION, "shared")
    monkeypatch.setenv("JANUS_MCP_TOKENS", json.dumps(TOKENS))

    for token in ("alice-token-0001", "bob-token-0002"):
        monkeypatch.setenv("JANUS_MCP_TOKEN", token)
        build_server()

    # Both tokens landed on settings.database, and nothing was isolated.
    assert (tmp_path / "janus.db").exists()
    assert not (tmp_path / "callers").exists()


def test_injected_store_needs_no_path_attribute(monkeypatch: pytest.MonkeyPatch) -> None:
    """An embedder's stand-in is accepted; the branch never opens a store.

    Only the isolated branch knows a real file path, so requiring ``.path`` on
    an injected store is a break surface for a code path that cannot use it
    (#608 review F2).
    """
    pytest.importorskip("mcp", reason=MCP_MISSING)
    from janus.mcp.server import build_server

    monkeypatch.delenv(ENV_ISOLATION, raising=False)
    monkeypatch.delenv("JANUS_MCP_TOKENS", raising=False)
    monkeypatch.delenv("JANUS_MCP_TOKEN", raising=False)

    class StandIn:
        """No ``path``, no database: the injected store simply wins."""

    build_server(store=StandIn())


@pytest.mark.parametrize("token", [None, "not-a-registered-token"])
def test_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, token: str | None) -> None:
    pytest.importorskip("mcp", reason=MCP_MISSING)
    from janus.mcp.server import build_server

    home = _isolated(monkeypatch, tmp_path, "alice")
    if token is None:
        monkeypatch.delenv("JANUS_MCP_TOKEN", raising=False)
    else:
        monkeypatch.setenv("JANUS_MCP_TOKEN", token)

    with pytest.raises(AuthorizationError) as caught:
        build_server()

    assert caught.value.code == "token_invalid"
    assert not (home / "callers").exists()
    assert not (home / "janus.db").exists()


def test_start_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("mcp", reason=MCP_MISSING)
    from janus.mcp.server import build_server
    from janus.memory.store import open_store

    home = _isolated(monkeypatch, tmp_path, "alice")
    build_server()

    store_path = home / "callers" / "alice" / "janus.db"
    rows = AuditLedger(open_store(store_path)).query()

    assert len(rows) == 1, rows
    row = rows[0]
    assert row["tool"] == "server.start"
    assert row["decision"] == "store_opened"
    assert row["caller_id"] == "alice"
    assert row["detail"] == f"sha256:{store_digest(store_path)}"

    serialized = json.dumps(rows)
    assert "alice-token-0001" not in serialized
    assert str(store_path) not in serialized
    assert str(home) not in serialized


# -- #421: the default flip and legacy adoption ------------------------------


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _legacy_store(path: Path, *, statement: str = "ACME holds its trend.") -> Path:
    """A populated pre-isolation store with a non-genesis audit chain."""

    from datetime import datetime, timezone

    from janus.memory.audit import AuditChain
    from janus.memory.models import Thesis
    from janus.memory.store import open_store

    path.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(path)
    try:
        store.insert_thesis(
            Thesis(
                id="th-legacy",
                entity_id="ACME",
                horizon="1M",
                statement=statement,
                as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        )
        AuditChain(store).append("share", "share-legacy", {"n": 1})
    finally:
        store.close()
    return path


def _counts(path: Path) -> dict[str, int]:
    import sqlite3

    connection = sqlite3.connect(str(path))
    try:
        names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            name: int(connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            for name in names
        }
    finally:
        connection.close()


def test_adopt_copies_and_proves_the_copy(tmp_path: Path) -> None:
    from janus.mcp.tenancy import adopt_caller_store
    from janus.memory.audit import AuditChain
    from janus.memory.store import open_store

    source = _legacy_store(tmp_path / "legacy" / "janus.db")
    before = _file_digest(source)
    source_counts = _counts(source)
    source_store = open_store(source)
    try:
        source_head = AuditChain(source_store).head()
    finally:
        source_store.close()

    plan = adopt_caller_store(tmp_path, "alice", source)

    target = tmp_path / "callers" / "alice" / "janus.db"
    assert plan.adopted is True
    assert plan.source == str(source)
    assert plan.target == str(target)
    assert target.exists()
    # Copied, never moved: the legacy store and its bytes are untouched.
    assert _file_digest(source) == before
    target_counts = _counts(target)
    # Every content table matches row for row. ``mcp_audit`` is the one
    # exception by design: the adoption itself appends exactly one row there.
    assert target_counts.pop("mcp_audit") == source_counts["mcp_audit"] + 1
    assert target_counts == {
        name: count for name, count in source_counts.items() if name != "mcp_audit"
    }

    target_store = open_store(target)
    try:
        assert AuditChain(target_store).head() == source_head
        adopted = [
            row for row in AuditLedger(target_store).query() if row["tool"] == "tenant.adopt"
        ]
        assert len(adopted) == 1, adopted
        assert adopted[0]["decision"] == "adopted"
        assert adopted[0]["caller_id"] == "alice"
        assert adopted[0]["detail"] == f"sha256:{store_digest(target)}"
    finally:
        target_store.close()


def test_adopt_refuses_to_overwrite(tmp_path: Path) -> None:
    from janus.mcp.tenancy import adopt_caller_store
    from janus.memory.store import open_store

    source = _legacy_store(tmp_path / "legacy" / "janus.db")
    existing = caller_store_path(tmp_path, "alice")
    store = open_store(existing)
    store.close()
    before = _file_digest(existing)

    with pytest.raises(TenancyError) as caught:
        adopt_caller_store(tmp_path, "alice", source)

    assert caught.value.code == "tenant_target_exists"
    assert _file_digest(existing) == before
    # A clean dry run plans but writes no namespace, no store, no temp file.
    plan = adopt_caller_store(tmp_path, "bob", source, dry_run=True)
    assert plan.dry_run is True and plan.adopted is False
    assert not (tmp_path / "callers" / "bob").exists()
    assert not list(tmp_path.glob(".tenant-adopt-*"))


def test_adopt_refuses_a_corrupt_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from janus.mcp import tenancy

    source = _legacy_store(tmp_path / "legacy" / "janus.db")
    real_copy = tenancy._copy_store

    def truncated(origin, destination) -> None:
        real_copy(origin, destination)
        # Drop a populated table after the row-count snapshot: exactly the
        # corruption the proof exists to catch.
        connection = sqlite3.connect(str(destination))
        connection.execute("DROP TABLE thesis")
        connection.commit()
        connection.close()

    monkeypatch.setattr(tenancy, "_copy_store", truncated)

    with pytest.raises(TenancyError) as caught:
        tenancy.adopt_caller_store(tmp_path, "alice", source)

    assert caught.value.code == "tenant_copy_mismatch"
    assert "thesis" in caught.value.detail
    assert not (tmp_path / "callers" / "alice" / "janus.db").exists()
    assert not list(tmp_path.glob(".tenant-adopt-*"))


def test_default_is_per_caller_and_shared_is_explicit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("mcp", reason=MCP_MISSING)
    from janus.mcp.server import build_server
    from janus.mcp.tenancy import tenant_status

    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    monkeypatch.setenv("JANUS_MCP_TOKENS", json.dumps(TOKENS))
    monkeypatch.setenv("JANUS_MCP_TOKEN", "alice-token-0001")

    # Default: the process opens alice's own store, and tenant status says so.
    monkeypatch.delenv(ENV_ISOLATION, raising=False)
    build_server()
    isolated = tenant_status(tmp_path, "alice", active_caller="alice")
    assert isolated["exists"] is True
    assert isolated["active"] is True
    assert not (tmp_path / "janus.db").exists()

    # `shared` is the explicit escape hatch: one store, no caller namespace.
    monkeypatch.setenv(ENV_ISOLATION, "shared")
    build_server()
    assert (tmp_path / "janus.db").exists()
    shared = tenant_status(tmp_path, "bob")
    assert shared["exists"] is False
    assert not (tmp_path / "callers" / "bob").exists()


def test_adopt_refuses_a_source_that_is_not_a_janus_store(tmp_path: Path) -> None:
    from janus.mcp.tenancy import adopt_caller_store

    plain = tmp_path / "notes.sqlite"
    plain.write_bytes(b"this is not a database")

    with pytest.raises(TenancyError) as caught:
        adopt_caller_store(tmp_path, "alice", plain)

    assert caught.value.code == "tenant_source_invalid"
    assert not (tmp_path / "callers").exists()
    assert not list(tmp_path.glob(".tenant-adopt-*"))


# -- #892: adoption errors never echo a DSN's password -----------------------


def test_adopt_redacts_a_dsn_source_in_the_tenancy_error(tmp_path: Path) -> None:
    from janus.mcp.tenancy import adopt_caller_store

    cases = [
        (_DSN, _REDACTED_DSN),
        ("postgresql://db.example/db?password=hunter2", "postgresql://db.example/db"),
    ]
    for source, redacted in cases:
        with pytest.raises(TenancyError) as caught:
            adopt_caller_store(tmp_path, "alice", source, dry_run=True)
        assert caught.value.code == "tenant_source_missing"
        payload = caught.value.to_dict()
        assert "hunter2" not in payload["detail"]
        assert source not in payload["detail"]
        assert redacted in payload["detail"]
        assert not (tmp_path / "callers").exists()


def test_adopt_missing_plain_file_keeps_the_original_path(tmp_path: Path) -> None:
    from janus.mcp.tenancy import adopt_caller_store

    missing = tmp_path / "nope.db"
    with pytest.raises(TenancyError) as caught:
        adopt_caller_store(tmp_path, "alice", missing, dry_run=True)
    assert caught.value.code == "tenant_source_missing"
    assert str(missing) in caught.value.detail
    assert not (tmp_path / "callers").exists()


def test_adopt_cli_default_source_redacts_a_configured_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_DSN", _DSN)

    result = CliRunner().invoke(
        app, ["mcp", "tenant", "adopt", "--caller", "abc", "--dry-run"]
    )

    assert result.exit_code != 0
    text = result.output + (getattr(result, "stderr", "") or "")
    assert "tenant_source_missing" in text
    assert "hunter2" not in text
    assert _DSN not in text
    assert _REDACTED_DSN in text
    assert not (tmp_path / "home" / "callers").exists()


def test_adopt_cli_explicit_dsn_source_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("JANUS_DSN", raising=False)

    result = CliRunner().invoke(
        app,
        ["mcp", "tenant", "adopt", "--caller", "abc", "--from", _DSN, "--dry-run"],
    )

    assert result.exit_code != 0
    text = result.output + (getattr(result, "stderr", "") or "")
    assert "tenant_source_missing" in text
    assert "hunter2" not in text
    assert _DSN not in text
    assert _REDACTED_DSN in text
    assert not (tmp_path / "home" / "callers").exists()
