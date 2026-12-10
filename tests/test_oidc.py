"""OIDC resource-server verification and role mapping."""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from janus.mcp.oidc import (
    OIDCConfig,
    OIDCError,
    OIDCVerifier,
)
from janus.mcp.team_auth import (
    AuthError,
    DenialAudit,
    TeamAuth,
)

NOW = 1_800_000_000.0
ISSUER = "https://idp.example"
AUDIENCE = "janus"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return _b64(raw)


def _keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "kid": "k1",
        "n": _uint(numbers.n),
        "e": _uint(numbers.e),
    }
    return key, {"keys": [jwk]}


def _jwt(key, claims, *, kid: str = "k1", alg: str = "RS256") -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    head = _b64(json.dumps(header, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{head}.{body}"
    signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64(signature)}"


def _claims(**overrides):
    base = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "analyst@example.com",
        "exp": NOW + 300,
        "iat": NOW - 10,
        "roles": ["researcher"],
    }
    base.update(overrides)
    return base


def _config(jwks=None, **overrides):
    if jwks is None:
        _, jwks = _keypair()
    values = {
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "jwks": jwks,
        "role_map": {"researcher": ["read", "write"], "admin": ["admin"]},
        "clock_skew_seconds": 30,
    }
    values.update(overrides)
    return OIDCConfig(**values)


def test_a_valid_token_maps_roles_to_scopes() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    principal = verifier.verify(_jwt(key, _claims()))
    assert principal.token_id == "analyst@example.com"
    assert principal.scopes.allows("write")
    assert not principal.scopes.admin


def test_an_expired_token_is_refused() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    with pytest.raises(OIDCError) as excinfo:
        verifier.verify(_jwt(key, _claims(exp=NOW - 120)))
    assert excinfo.value.code == "jwt_expired"


def test_a_future_not_before_is_refused() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    with pytest.raises(OIDCError) as excinfo:
        verifier.verify(_jwt(key, _claims(nbf=NOW + 300)))
    assert excinfo.value.code == "jwt_not_yet_valid"


def test_audience_and_issuer_must_match() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    for overrides, code in (
        ({"aud": "someone-else"}, "jwt_audience_mismatch"),
        ({"iss": "https://evil.example"}, "jwt_issuer_mismatch"),
    ):
        with pytest.raises(OIDCError) as excinfo:
            verifier.verify(_jwt(key, _claims(**overrides)))
        assert excinfo.value.code == code


def test_alg_none_is_refused_by_name() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    header = _b64(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    body = _b64(json.dumps(_claims()).encode())
    with pytest.raises(OIDCError) as excinfo:
        verifier.verify(f"{header}.{body}.")
    assert excinfo.value.code == "jwt_algorithm_refused"


def test_a_tampered_signature_is_refused() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    token = _jwt(key, _claims())
    head, body, signature = token.split(".")
    raw = bytearray(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)))
    raw[0] ^= 1
    with pytest.raises(OIDCError) as excinfo:
        verifier.verify(f"{head}.{body}.{_b64(bytes(raw))}")
    assert excinfo.value.code == "jwt_signature_invalid"


def test_an_unknown_key_id_is_refused() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    with pytest.raises(OIDCError) as excinfo:
        verifier.verify(_jwt(key, _claims(), kid="other"))
    assert excinfo.value.code == "jwt_unknown_key"


def test_a_role_that_maps_to_nothing_is_a_403() -> None:
    key, jwks = _keypair()
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    with pytest.raises(OIDCError) as excinfo:
        verifier.verify(_jwt(key, _claims(roles=["contractor"])))
    assert excinfo.value.status == 403
    assert excinfo.value.code == "insufficient_role"


def test_config_rejects_a_missing_jwks_and_a_bad_role_map() -> None:
    with pytest.raises(ValueError):
        OIDCConfig.from_config(
            {"issuer": ISSUER, "audience": AUDIENCE, "role_map": {"r": ["read"]}}
        )
    _, jwks = _keypair()
    with pytest.raises(ValueError):
        OIDCConfig.from_config(
            {
                "issuer": ISSUER,
                "audience": AUDIENCE,
                "jwks": jwks,
                "role_map": {"r": "read"},
            }
        )


def test_team_auth_accepts_oidc_only_config() -> None:
    key, jwks = _keypair()
    config = {
        "oidc": {
            "issuer": ISSUER,
            "audience": AUDIENCE,
            "jwks": jwks,
            "role_map": {"researcher": ["read"]},
        }
    }
    auth = TeamAuth.from_config(config, clock=lambda: NOW, oidc_clock=lambda: NOW)
    principal = auth.authorize({"Authorization": f"Bearer {_jwt(key, _claims())}"})
    assert principal.token_id == "analyst@example.com"


def test_team_auth_keeps_static_tokens_beside_oidc() -> None:
    key, jwks = _keypair()
    config = {
        "tokens": {
            "local": {"token": "x" * 40, "scopes": ["read"]},
        },
        "oidc": {
            "issuer": ISSUER,
            "audience": AUDIENCE,
            "jwks": jwks,
            "role_map": {"researcher": ["read"]},
        },
    }
    auth = TeamAuth.from_config(config, clock=lambda: NOW, oidc_clock=lambda: NOW)
    assert auth.authorize({"Authorization": f"Bearer {'x' * 40}"}).token_id == "local"
    assert (
        auth.authorize({"Authorization": f"Bearer {_jwt(key, _claims())}"}).token_id
        == "analyst@example.com"
    )


def test_team_auth_requires_scope_for_an_oidc_caller() -> None:
    key, jwks = _keypair()
    config = {
        "oidc": {
            "issuer": ISSUER,
            "audience": AUDIENCE,
            "jwks": jwks,
            "role_map": {"researcher": ["read"]},
        }
    }
    auth = TeamAuth.from_config(config, clock=lambda: NOW, oidc_clock=lambda: NOW)
    with pytest.raises(AuthError) as excinfo:
        auth.authorize(
            {"Authorization": f"Bearer {_jwt(key, _claims())}"},
            required="admin",
        )
    assert excinfo.value.status == 403


def test_a_refused_oidc_token_is_audited() -> None:
    key, jwks = _keypair()
    audit = DenialAudit()
    auth = TeamAuth.from_config(
        {
            "oidc": {
                "issuer": ISSUER,
                "audience": AUDIENCE,
                "jwks": jwks,
                "role_map": {"researcher": ["read"]},
            }
        },
        audit=audit,
        clock=lambda: NOW,
        oidc_clock=lambda: NOW,
    )
    with pytest.raises(AuthError):
        auth.authorize({"Authorization": f"Bearer {_jwt(key, _claims(exp=NOW - 120))}"})
    assert audit.entries()[-1]["reason"] == "jwt_expired"


def test_an_oidc_config_without_a_key_list_is_refused() -> None:
    with pytest.raises(ValueError):
        OIDCVerifier.from_config(
            {
                "issuer": ISSUER,
                "audience": AUDIENCE,
                "jwks": {"keys": []},
                "role_map": {"r": ["read"]},
            }
        )


def test_the_public_key_is_derivable_from_the_jwk() -> None:
    key, jwks = _keypair()
    entry = jwks["keys"][0]
    verifier = OIDCVerifier(_config(jwks), clock=lambda: NOW)
    assert verifier.verify(_jwt(key, _claims())).scopes.read
    # The JWK must describe the same key the token was signed with.
    pem = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    assert pem.startswith(b"-----BEGIN PUBLIC KEY-----")
    assert entry["kty"] == "RSA"
