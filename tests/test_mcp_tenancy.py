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


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE"])
def test_isolation_switch_on(value: str) -> None:
    assert isolation_enabled({ENV_ISOLATION: value}) is True


@pytest.mark.parametrize("value", [None, "", "shared", "0", "false", "no", "off"])
def test_isolation_switch_off(value: str | None) -> None:
    env = {} if value is None else {ENV_ISOLATION: value}
    assert isolation_enabled(env) is False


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
    from janus.mcp.server import build_server

    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    monkeypatch.delenv(ENV_ISOLATION, raising=False)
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
    from janus.mcp.server import build_server

    monkeypatch.delenv(ENV_ISOLATION, raising=False)
    monkeypatch.delenv("JANUS_MCP_TOKENS", raising=False)
    monkeypatch.delenv("JANUS_MCP_TOKEN", raising=False)

    class StandIn:
        """No ``path``, no database: the injected store simply wins."""

    build_server(store=StandIn())


@pytest.mark.parametrize("token", [None, "not-a-registered-token"])
def test_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, token: str | None) -> None:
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
