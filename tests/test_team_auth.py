from __future__ import annotations

import pytest

from janus.mcp.team_auth import (
    MIN_TOKEN_LENGTH,
    AuthError,
    TeamAuth,
    TokenRecord,
    TokenScope,
)

# Configured tokens must clear the 32-character floor; tests spell them out so a
# failure here also proves the floor is enforced rather than special-cased.
READ_TOKEN = "read-token-" + "0123456789abcdef" * 2
WRITE_TOKEN = "write-token-" + "0123456789abcdef" * 2
ADMIN_TOKEN = "admin-token-" + "0123456789abcdef" * 2
SECRET = "s" * 32


def _auth() -> TeamAuth:
    return TeamAuth(
        {
            READ_TOKEN: TokenRecord("reader", TokenScope(read=True)),
            WRITE_TOKEN: TokenRecord("writer", TokenScope(write=True)),
            ADMIN_TOKEN: TokenRecord("admin", TokenScope(admin=True)),
        }
    )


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
            auth.authorize(supplied or {})
        assert excinfo.value.status == 401
        assert excinfo.value.reason == reason
        assert excinfo.value.headers()["WWW-Authenticate"] == 'Bearer realm="janus"'
        assert "nope" not in str(excinfo.value)


def test_scope_denial_names_the_required_scope_and_admin_implies_all() -> None:
    auth = _auth()
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(_headers(WRITE_TOKEN), required="read")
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
