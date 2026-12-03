from __future__ import annotations

import hashlib
import json
import stat
import threading
import urllib.error
import urllib.request

import pytest

from janus.mcp.team_auth import (
    AUDIT_MAX_BYTES,
    AUDIT_RING_SIZE,
    MIN_TOKEN_LENGTH,
    AuthError,
    DenialAudit,
    TeamAuth,
    TokenRecord,
    TokenScope,
    UNKNOWN_TOKEN_BUCKET_CAPACITY,
)
from janus.memory.store import JanusStore
from janus.server import make_server

# Configured tokens must clear the 32-character floor; tests spell them out so a
# failure here also proves the floor is enforced rather than special-cased.
READ_TOKEN = "read-token-" + "0123456789abcdef" * 2
WRITE_TOKEN = "write-token-" + "0123456789abcdef" * 2
ADMIN_TOKEN = "admin-token-" + "0123456789abcdef" * 2
SECRET = "s" * 32
UNKNOWN = "definitely-not-a-configured-token"


class Clock:
    """Injected monotonic clock; tests never sleep."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _auth(
    *,
    read_token: str = READ_TOKEN,
    read_limit: int = 60,
    write_token: str = WRITE_TOKEN,
    admin_token: str = ADMIN_TOKEN,
    clock: Clock | None = None,
) -> TeamAuth:
    auth = TeamAuth(
        {
            read_token: TokenRecord("reader", TokenScope(read=True), read_limit),
            write_token: TokenRecord("writer", TokenScope(write=True), 60),
            admin_token: TokenRecord("admin", TokenScope(admin=True), 60),
        },
        audit=DenialAudit(),
        clock=clock or Clock(),
    )
    return auth


def _headers(token: str | None) -> dict[str, str]:
    return {} if token is None else {"Authorization": f"Bearer {token}"}


def test_config_names_the_token_and_the_bad_field() -> None:
    with pytest.raises(ValueError, match="no team tokens configured"):
        TeamAuth.from_config({"tokens": {}})
    with pytest.raises(ValueError, match="token 'ops' is missing token"):
        TeamAuth.from_config({"tokens": {"ops": {"scopes": ["read"]}}})
    with pytest.raises(ValueError, match="token 'ops' is missing scopes"):
        TeamAuth.from_config({"tokens": {"ops": {"token": SECRET}}})
    with pytest.raises(ValueError, match="token 'ops': unknown scope\\(s\\): root"):
        TeamAuth.from_config(
            {"tokens": {"ops": {"token": SECRET, "scopes": ["read", "root"]}}}
        )
    with pytest.raises(ValueError, match="token 'ops': scopes must name at least one"):
        TeamAuth.from_config({"tokens": {"ops": {"token": SECRET, "scopes": []}}})
    with pytest.raises(ValueError, match="token 'ops' rate_limit_per_min"):
        TeamAuth.from_config(
            {
                "tokens": {
                    "ops": {"token": SECRET, "scopes": ["read"], "rate_limit_per_min": 0}
                }
            }
        )
    with pytest.raises(ValueError, match="no team tokens configured"):
        TeamAuth({})


@pytest.mark.parametrize(
    ("scopes", "kind"),
    [
        (None, "NoneType"),
        (5, "int"),
        (True, "bool"),
        ({"read": True}, "a mapping"),
    ],
)
def test_config_names_non_list_scopes_instead_of_a_traceback(scopes, kind) -> None:
    """A null/number/bool/mapping ``scopes`` is a named ValueError, never TypeError."""

    with pytest.raises(
        ValueError,
        match=f"token 'ops': scopes must be a list of scope names, not {kind}",
    ):
        TeamAuth.from_config(
            {"tokens": {"ops": {"token": SECRET, "scopes": scopes}}}
        )


@pytest.mark.parametrize("limit", [0, -1, True])
def test_token_record_refuses_a_non_positive_rate_limit(limit) -> None:
    """The public constructor enforces the same budget floor as the CLI path."""

    with pytest.raises(
        ValueError, match="rate_limit_per_min must be an integer >= 1"
    ):
        TokenRecord(
            token_id="ops", scopes=TokenScope(read=True), rate_limit_per_min=limit
        )


def test_tokens_shorter_than_32_characters_are_refused_by_name() -> None:
    short = SECRET[:31]
    with pytest.raises(
        ValueError, match="token for 'ops' must be at least 32 characters"
    ):
        TeamAuth({short: TokenRecord("ops", TokenScope(read=True))})
    with pytest.raises(
        ValueError, match="token 'ops' must be at least 32 characters \\(got 31\\)"
    ):
        TeamAuth.from_config(
            {"tokens": {"ops": {"token": short, "scopes": ["read"]}}}
        )
    # Exactly 32 characters is accepted; the floor is inclusive.
    auth = TeamAuth.from_config({"tokens": {"ops": {"token": SECRET, "scopes": ["read"]}}})
    assert auth.authorize(_headers(SECRET)).token_id == "ops"
    assert MIN_TOKEN_LENGTH == 32


def test_missing_malformed_and_unknown_tokens_are_one_indistinct_401() -> None:
    auth = _auth()
    for supplied, reason in (
        (None, "missing_token"),
        ({"Authorization": "Basic abc"}, "malformed_token"),
        ({"Authorization": "Bearer nope"}, "unknown_token"),
    ):
        with pytest.raises(AuthError) as excinfo:
            auth.authorize(supplied or {}, route="/api/theses")
        assert excinfo.value.status == 401
        assert excinfo.value.reason == reason
        assert excinfo.value.headers()["WWW-Authenticate"] == 'Bearer realm="janus"'
        assert "nope" not in str(excinfo.value)
    audit = auth.audit.entries()
    assert [line["reason"] for line in audit] == [
        "missing_token",
        "malformed_token",
        "unknown_token",
    ]
    assert audit[0]["token_hash_prefix"] == ""
    assert len(audit[2]["token_hash_prefix"]) == 8
    assert {line["route"] for line in audit} == {"/api/theses"}


def test_unresolved_token_refusals_share_one_bucket_then_answer_429() -> None:
    clock = Clock()
    auth = _auth(clock=clock)
    assert UNKNOWN_TOKEN_BUCKET_CAPACITY == 100
    for _ in range(UNKNOWN_TOKEN_BUCKET_CAPACITY):
        with pytest.raises(AuthError) as excinfo:
            auth.authorize(_headers(UNKNOWN), route="/api/theses")
        assert excinfo.value.status == 401
        assert excinfo.value.reason == "unknown_token"
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(_headers(UNKNOWN), route="/api/theses")
    assert excinfo.value.status == 429
    assert excinfo.value.reason == "rate_limited"
    assert int(excinfo.value.headers()["Retry-After"]) >= 1
    # 10 tokens per second: a quarter second buys two attempts back, not three.
    clock.advance(0.25)
    for _ in range(2):
        with pytest.raises(AuthError) as excinfo:
            auth.authorize(_headers(UNKNOWN), route="/api/theses")
        assert excinfo.value.status == 401
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(_headers(UNKNOWN), route="/api/theses")
    assert excinfo.value.status == 429
    assert [line["reason"] for line in auth.audit.entries()][-3:] == [
        "unknown_token",
        "unknown_token",
        "rate_limited",
    ]
    # An exhausted unknown-token bucket does not spend a valid caller's budget.
    assert auth.authorize(_headers(READ_TOKEN)).token_id == "reader"


def test_scope_denial_names_the_required_scope_and_admin_implies_all() -> None:
    auth = _auth()
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(_headers(WRITE_TOKEN), required="read", route="/api/as_of")
    assert excinfo.value.status == 403
    assert excinfo.value.headers()["WWW-Authenticate"] == (
        'Bearer error="insufficient_scope", scope="read"'
    )
    assert auth.authorize(_headers(READ_TOKEN)).token_id == "reader"
    for required in ("read", "write"):
        assert auth.authorize(_headers(ADMIN_TOKEN), required=required).token_id == "admin"
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(_headers(READ_TOKEN), required="admin")
    assert excinfo.value.status == 403
    with pytest.raises(ValueError, match="required scope must be one of"):
        auth.authorize(_headers(READ_TOKEN), required="root")


def test_rate_limit_boundary_retry_after_and_recovery() -> None:
    clock = Clock()
    auth = _auth(read_limit=2, clock=clock)
    assert auth.authorize(_headers(READ_TOKEN)).token_id == "reader"
    assert auth.authorize(_headers(READ_TOKEN)).token_id == "reader"
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(_headers(READ_TOKEN))
    assert excinfo.value.status == 429
    assert excinfo.value.headers()["Retry-After"] == "60"
    clock.advance(30)
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(_headers(READ_TOKEN))
    assert excinfo.value.headers()["Retry-After"] == "30"
    clock.advance(31)
    assert auth.authorize(_headers(READ_TOKEN)).token_id == "reader"
    assert [line["status"] for line in auth.audit.entries()] == [429, 429]


def test_each_token_has_its_own_quota() -> None:
    auth = _auth(read_limit=1)
    assert auth.authorize(_headers(READ_TOKEN)).token_id == "reader"
    with pytest.raises(AuthError):
        auth.authorize(_headers(READ_TOKEN))
    assert auth.authorize(_headers(WRITE_TOKEN), required="write").token_id == "writer"
    assert auth.authorize(_headers(ADMIN_TOKEN), required="admin").token_id == "admin"


def test_known_caller_denials_log_the_token_id_not_a_hash_of_the_secret() -> None:
    auth = _auth()
    with pytest.raises(AuthError):
        auth.authorize(_headers(WRITE_TOKEN), required="read", route="/api/brief")
    line = auth.audit.entries()[-1]
    assert line["status"] == 403
    assert line["token_id"] == "writer"
    assert line["token_hash_prefix"] == ""
    serialized = json.dumps(line)
    assert WRITE_TOKEN not in serialized
    assert hashlib.sha256(WRITE_TOKEN.encode("utf-8")).hexdigest()[:8] not in serialized


def test_unknown_caller_prefix_is_a_salted_hmac_not_the_secret_hash() -> None:
    auth = _auth()
    with pytest.raises(AuthError):
        auth.authorize(_headers("guessed-token"), route="/api/x")
    line = auth.audit.entries()[-1]
    assert line["token_id"] == ""
    prefix = line["token_hash_prefix"]
    assert len(prefix) == 8
    assert prefix != hashlib.sha256(b"guessed-token").hexdigest()[:8]
    assert "guessed-token" not in json.dumps(line)


def test_audit_file_gets_one_named_line_per_denial_without_the_token(tmp_path) -> None:
    path = tmp_path / "audit" / "denials.jsonl"
    auth = TeamAuth(
        {READ_TOKEN: TokenRecord("reader", TokenScope(read=True), 1)},
        audit=DenialAudit(path),
        clock=Clock(),
    )
    assert auth.authorize(_headers(READ_TOKEN)).token_id == "reader"
    with pytest.raises(AuthError):
        auth.authorize(_headers(READ_TOKEN), route="/api/brief")
    with pytest.raises(AuthError):
        auth.authorize(_headers(READ_TOKEN), required="write", route="/api/brief")
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [line["reason"] for line in lines] == ["rate_limited", "insufficient_scope"]
    assert [line["status"] for line in lines] == [429, 403]
    assert all(line["event"] == "denied" and line["route"] == "/api/brief" for line in lines)
    assert all(line["token_id"] == "reader" for line in lines)
    for line in lines:
        assert hashlib.sha256(READ_TOKEN.encode("utf-8")).hexdigest()[:8] not in json.dumps(line)
    text = path.read_text(encoding="utf-8")
    assert READ_TOKEN not in text


def test_audit_keeps_a_bounded_ring_of_the_newest_entries() -> None:
    audit = DenialAudit()
    for index in range(AUDIT_RING_SIZE + 5):
        audit.record(
            token_id="reader",
            token_hash_prefix="",
            route="/api/x",
            reason=f"reason-{index}",
            status=429,
        )
    entries = audit.entries()
    assert AUDIT_RING_SIZE == 1000
    assert len(entries) == AUDIT_RING_SIZE
    assert entries[0]["reason"] == "reason-5"
    assert entries[-1]["reason"] == f"reason-{AUDIT_RING_SIZE + 4}"


def test_audit_jsonl_rotates_at_one_mebibyte_and_stays_owner_only(tmp_path) -> None:
    path = tmp_path / "audit" / "denials.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("x" * AUDIT_MAX_BYTES, encoding="utf-8")
    audit = DenialAudit(path)
    audit.record(
        token_id="reader",
        token_hash_prefix="",
        route="/api/x",
        reason="missing_token",
        status=401,
    )
    rotated = path.with_name(path.name + ".1")
    assert rotated.exists()
    assert rotated.stat().st_size == AUDIT_MAX_BYTES
    written = path.read_text(encoding="utf-8")
    assert written.count("\n") == 1
    assert json.loads(written)["reason"] == "missing_token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    fresh = tmp_path / "fresh.jsonl"
    DenialAudit(fresh).record(
        token_id="", token_hash_prefix="abcdef12", route="/api/x", reason="x", status=401
    )
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600
    assert AUDIT_MAX_BYTES == 1024 * 1024


def test_two_token_ids_may_not_share_one_secret() -> None:
    shared = "same-" + "0" * 32
    with pytest.raises(ValueError, match="tokens 'alice' and 'bob' share one token"):
        TeamAuth.from_config(
            {
                "tokens": {
                    "alice": {"token": shared, "scopes": ["read"]},
                    "bob": {"token": shared, "scopes": ["admin"]},
                }
            }
        )
    with pytest.raises(ValueError, match="duplicate token_id 'ops'"):
        TeamAuth(
            {
                "first-" + "1" * 32: TokenRecord("ops", TokenScope(read=True)),
                "second-" + "2" * 32: TokenRecord("ops", TokenScope(read=True)),
            }
        )


def test_empty_token_id_is_a_startup_error() -> None:
    with pytest.raises(ValueError, match="token_id must not be empty"):
        TeamAuth({SECRET: TokenRecord("", TokenScope(read=True))})
    with pytest.raises(ValueError, match="token ids must be non-empty strings"):
        TeamAuth.from_config({"tokens": {"": {"token": SECRET, "scopes": ["read"]}}})
    with pytest.raises(ValueError, match="must be an object"):
        TeamAuth.from_config({"tokens": {"ops": "not-an-object"}})


def test_independent_quotas_hold_under_concurrent_calls() -> None:
    alpha = "alpha-" + "a" * 32
    beta = "beta-" + "b" * 32
    auth = TeamAuth(
        {
            alpha: TokenRecord("alpha", TokenScope(read=True), 2),
            beta: TokenRecord("beta", TokenScope(read=True), 2),
        },
        audit=DenialAudit(),
        clock=Clock(),
    )
    results: dict[str, list[object]] = {"alpha": [], "beta": []}
    barrier = threading.Barrier(2)

    def worker(name: str, token: str) -> None:
        barrier.wait()
        for _ in range(4):
            try:
                results[name].append(auth.authorize(_headers(token)).token_id)
            except AuthError as error:
                results[name].append(error.status)

    tokens = {"alpha": alpha, "beta": beta}
    threads = [
        threading.Thread(target=worker, args=(name, token))
        for name, token in tokens.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert results["alpha"].count("alpha") == 2
    assert results["beta"].count("beta") == 2
    assert results["alpha"].count(429) == 2
    assert results["beta"].count(429) == 2


def test_cli_refuses_an_audit_log_without_team_tokens(tmp_path) -> None:
    """The option pair is validated before any server binds its port."""

    import typer

    from janus.cli import serve

    with pytest.raises(typer.BadParameter, match="needs --team-tokens"):
        serve(host="127.0.0.1", port=0, db=None, team_tokens=None,
              audit_log=tmp_path / "audit.jsonl")


def test_cli_names_a_bad_token_table_instead_of_a_traceback(tmp_path) -> None:
    import typer

    from janus.cli import serve

    config = tmp_path / "tokens.json"
    config.write_text(
        json.dumps({"tokens": {"ops": {"token": SECRET, "scopes": ["root"]}}}),
        encoding="utf-8",
    )
    with pytest.raises(typer.BadParameter, match="token 'ops'"):
        serve(host="127.0.0.1", port=0, db=None, team_tokens=config,
              audit_log=None)


@pytest.mark.parametrize("scopes", [None, 5])
def test_cli_names_non_list_scopes_instead_of_a_traceback(tmp_path, scopes) -> None:
    """``janus serve`` turns a null/number scopes value into BadParameter."""

    import typer

    from janus.cli import serve

    config = tmp_path / "tokens.json"
    config.write_text(
        json.dumps({"tokens": {"ops": {"token": SECRET, "scopes": scopes}}}),
        encoding="utf-8",
    )
    with pytest.raises(
        typer.BadParameter, match="scopes must be a list of scope names"
    ):
        serve(host="127.0.0.1", port=0, db=None, team_tokens=config,
              audit_log=None)


def test_cli_names_a_short_token_as_a_startup_error(tmp_path) -> None:
    import typer

    from janus.cli import serve

    config = tmp_path / "tokens.json"
    config.write_text(
        json.dumps({"tokens": {"ops": {"token": "x", "scopes": ["read"]}}}),
        encoding="utf-8",
    )
    with pytest.raises(typer.BadParameter, match="at least 32 characters"):
        serve(host="127.0.0.1", port=0, db=None, team_tokens=config,
              audit_log=None)


def _start(server) -> str:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def _request(url: str, token: str | None, *, bearer: str | None = None) -> tuple[int, dict, dict]:
    request = urllib.request.Request(url)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    if bearer is not None:
        request.add_header("Authorization", bearer)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode()), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode()), dict(error.headers)


def test_server_team_mode_401_403_and_429_with_audit_and_no_token_leak(tmp_path) -> None:
    log = tmp_path / "denials.jsonl"
    auth = TeamAuth(
        {
            READ_TOKEN: TokenRecord("reader", TokenScope(read=True), 1),
            WRITE_TOKEN: TokenRecord("writer", TokenScope(write=True), 10),
        },
        audit=DenialAudit(log),
        clock=Clock(),
    )
    server = make_server(JanusStore(":memory:"), port=0, team_auth=auth)
    url = _start(server)
    try:
        status, body, _ = _request(f"{url}/api/theses", None)
        assert status == 401 and body["error"] == "unauthorized"
        status, body, headers = _request(f"{url}/api/theses", None, bearer=f"Bearer {READ_TOKEN}")
        assert status == 200 and body == []
        assert headers["X-Request-ID"]
        assert headers["X-Janus-Principal"] == "reader"
        assert "Access-Control-Allow-Origin" not in headers
        status, body, headers = _request(f"{url}/api/theses", READ_TOKEN)
        assert status == 429
        assert int(headers["Retry-After"]) >= 1
        status, body, _ = _request(f"{url}/api/theses", WRITE_TOKEN)
        assert status == 403
        assert body["required_scope"] == "read"
        assert READ_TOKEN not in json.dumps(body)
        assert _request(f"{url}/health", None)[0] == 200
    finally:
        server.shutdown()
        server.server_close()
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [record["reason"] for record in records] == [
        "missing_token",
        "rate_limited",
        "insufficient_scope",
    ]
    text = log.read_text(encoding="utf-8")
    assert READ_TOKEN not in text
    assert WRITE_TOKEN not in text
    assert hashlib.sha256(READ_TOKEN.encode("utf-8")).hexdigest()[:8] not in text


def test_team_mode_refuses_ambiguous_or_empty_configuration() -> None:
    with pytest.raises(ValueError, match="not both"):
        make_server(
            JanusStore(":memory:"),
            port=0,
            token="secret",
            team_auth=_auth(),
        )
    with pytest.raises(ValueError, match="refusing to start"):
        TeamAuth.from_config({"tokens": {}})
