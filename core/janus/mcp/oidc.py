"""OIDC resource-server verification for ``janus serve`` (#51 follow-up).

The local token table in :mod:`janus.mcp.team_auth` answers *who* a caller is
only when the operator provisions every token by hand. An organisation that
already runs an identity provider should not have to ship static bearer tokens
to every analyst. This module verifies an RS256 JWT against a JWKS the operator
supplies, maps IdP roles to Janus scopes, and returns the same
:class:`~janus.mcp.team_auth.Principal` the token path uses.

It is deliberately small and offline:

* only RS256 is accepted; ``alg: none`` and HMAC-family algorithms are refused
  by name, because a resource server must not let the caller choose the
  verification key;
* issuer, audience, ``exp`` and ``nbf`` are checked with a bounded clock skew;
* the JWKS is a mapping the operator loads from a file or injects, so a test or
  an air-gapped install never reaches the network;
* a claim that maps to no scope is a refusal, not an empty principal.

The verifier is not an authorisation server and does not fetch discovery
documents. The operator publishes ``issuer``, ``audience``, ``jwks`` and
``role_map`` in the same local JSON file that already holds team tokens.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .team_auth import AuthError, Principal, TokenScope

ALGORITHM = "RS256"
MAX_TOKEN_BYTES = 16 * 1024
DEFAULT_CLOCK_SKEW_SECONDS = 60
DEFAULT_ROLE_CLAIM = "roles"


class OIDCError(AuthError):
    """A JWT that cannot be accepted; ``code`` is safe to audit."""

    def __init__(self, status: int, code: str, *, required: str | None = None) -> None:
        super().__init__(status, code, required=required)
        self.code = code


def _b64url_decode(value: str, *, field: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise OIDCError(401, "jwt_malformed")
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise OIDCError(401, "jwt_malformed") from exc


def _b64url_uint(value: str, *, field: str) -> int:
    raw = _b64url_decode(value, field=field)
    if not raw:
        raise OIDCError(401, "jwks_invalid")
    return int.from_bytes(raw, "big")


@dataclass(frozen=True)
class OIDCConfig:
    """The operator-supplied verification policy."""

    issuer: str
    audience: str
    jwks: Mapping[str, Any]
    role_map: Mapping[str, Iterable[str]]
    role_claim: str = DEFAULT_ROLE_CLAIM
    clock_skew_seconds: int = DEFAULT_CLOCK_SKEW_SECONDS
    algorithms: tuple[str, ...] = (ALGORITHM,)

    def __post_init__(self) -> None:
        if not self.issuer:
            raise ValueError("oidc issuer must not be empty")
        if not self.audience:
            raise ValueError("oidc audience must not be empty")
        if not isinstance(self.jwks, Mapping):
            raise ValueError("oidc jwks must be a mapping")
        if not isinstance(self.role_map, Mapping) or not self.role_map:
            raise ValueError("oidc role_map must be a non-empty mapping")
        if not self.role_claim:
            raise ValueError("oidc role_claim must not be empty")
        if (
            isinstance(self.clock_skew_seconds, bool)
            or not isinstance(self.clock_skew_seconds, int)
            or self.clock_skew_seconds < 0
        ):
            raise ValueError("oidc clock_skew_seconds must be an integer >= 0")
        if tuple(self.algorithms) != (ALGORITHM,):
            raise ValueError(f"oidc algorithms must be exactly ('{ALGORITHM}',)")

    @classmethod
    def from_config(cls, raw: Mapping[str, Any]) -> "OIDCConfig":
        if not isinstance(raw, Mapping):
            raise ValueError("oidc config must be a JSON object")
        missing = [
            key
            for key in ("issuer", "audience", "role_map")
            if key not in raw
        ]
        if missing:
            raise ValueError("oidc config is missing " + ", ".join(missing))
        jwks = raw.get("jwks")
        if jwks is None and raw.get("jwks_file") is not None:
            path = Path(str(raw["jwks_file"]))
            try:
                jwks = json.loads(path.read_text(encoding="utf-8"))
            except OSError as exc:
                raise ValueError(f"cannot read oidc jwks_file {path}: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise ValueError(f"oidc jwks_file {path} is not valid JSON: {exc}") from exc
        if not isinstance(jwks, Mapping):
            raise ValueError("oidc config needs a jwks object or jwks_file path")
        role_map = raw["role_map"]
        if not isinstance(role_map, Mapping):
            raise ValueError("oidc role_map must be a mapping")
        parsed_map: dict[str, tuple[str, ...]] = {}
        for role, scopes in role_map.items():
            if not isinstance(role, str) or not role:
                raise ValueError("oidc role names must be non-empty strings")
            if isinstance(scopes, (str, bytes)) or not isinstance(scopes, Iterable):
                raise ValueError(f"oidc role {role!r} scopes must be a list")
            try:
                parsed_map[role] = tuple(str(scope) for scope in scopes)
                TokenScope.parse(parsed_map[role])
            except ValueError as exc:
                raise ValueError(f"oidc role {role!r}: {exc}") from exc
        return cls(
            issuer=str(raw["issuer"]),
            audience=str(raw["audience"]),
            jwks=jwks,
            role_map=parsed_map,
            role_claim=str(raw.get("role_claim", DEFAULT_ROLE_CLAIM)),
            clock_skew_seconds=int(
                raw.get("clock_skew_seconds", DEFAULT_CLOCK_SKEW_SECONDS)
            ),
            algorithms=tuple(raw.get("algorithms", (ALGORITHM,))),
        )


class OIDCVerifier:
    """Verify RS256 JWTs and map role claims to Janus scopes."""

    def __init__(
        self,
        config: OIDCConfig,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._clock = clock
        self._keys = _load_jwks(config.jwks)

    @classmethod
    def from_config(
        cls,
        raw: Mapping[str, Any],
        *,
        clock: Callable[[], float] = time.time,
    ) -> "OIDCVerifier":
        return cls(OIDCConfig.from_config(raw), clock=clock)

    def verify(self, token: str) -> Principal:
        """Return the caller, or raise :class:`OIDCError`."""

        if not isinstance(token, str) or not token:
            raise OIDCError(401, "jwt_malformed")
        if len(token.encode("utf-8")) > MAX_TOKEN_BYTES:
            raise OIDCError(401, "jwt_too_large")
        parts = token.split(".")
        if len(parts) != 3:
            raise OIDCError(401, "jwt_malformed")
        header = self._json_part(parts[0], "header")
        payload = self._json_part(parts[1], "payload")
        if header.get("alg") != ALGORITHM:
            raise OIDCError(401, "jwt_algorithm_refused")
        if header.get("typ") not in (None, "JWT"):
            raise OIDCError(401, "jwt_malformed")
        key = self._select_key(header.get("kid"))
        signature = _b64url_decode(parts[2], field="signature")
        self._verify_signature(key, f"{parts[0]}.{parts[1]}".encode("ascii"), signature)
        self._verify_claims(payload)
        return self._principal(payload)

    # -- internals ------------------------------------------------------
    @staticmethod
    def _json_part(value: str, name: str) -> dict[str, Any]:
        raw = _b64url_decode(value, field=name)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OIDCError(401, "jwt_malformed") from exc
        if not isinstance(data, dict):
            raise OIDCError(401, "jwt_malformed")
        return data

    def _select_key(self, kid: Any) -> Any:
        if kid is not None:
            key = self._keys.get(str(kid))
            if key is None:
                raise OIDCError(401, "jwt_unknown_key")
            return key
        if len(self._keys) == 1:
            return next(iter(self._keys.values()))
        raise OIDCError(401, "jwt_missing_key_id")

    def _verify_signature(self, key: Any, signing_input: bytes, signature: bytes) -> None:
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise OIDCError(401, "jwt_unavailable") from exc
        try:
            key.verify(
                signature,
                signing_input,
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except InvalidSignature as exc:
            raise OIDCError(401, "jwt_signature_invalid") from exc
        except (ValueError, TypeError) as exc:
            raise OIDCError(401, "jwt_signature_invalid") from exc

    def _verify_claims(self, payload: Mapping[str, Any]) -> None:
        config = self.config
        if payload.get("iss") != config.issuer:
            raise OIDCError(401, "jwt_issuer_mismatch")
        audience = payload.get("aud")
        if isinstance(audience, str):
            audiences = {audience}
        elif isinstance(audience, list) and all(isinstance(item, str) for item in audience):
            audiences = set(audience)
        else:
            raise OIDCError(401, "jwt_audience_mismatch")
        if config.audience not in audiences:
            raise OIDCError(401, "jwt_audience_mismatch")
        now = self._clock()
        skew = config.clock_skew_seconds
        expiry = payload.get("exp")
        if not isinstance(expiry, (int, float)) or isinstance(expiry, bool):
            raise OIDCError(401, "jwt_expired")
        if float(expiry) + skew < now:
            raise OIDCError(401, "jwt_expired")
        not_before = payload.get("nbf")
        if not_before is not None:
            if not isinstance(not_before, (int, float)) or isinstance(not_before, bool):
                raise OIDCError(401, "jwt_not_yet_valid")
            if float(not_before) - skew > now:
                raise OIDCError(401, "jwt_not_yet_valid")
        issued = payload.get("iat")
        if issued is not None:
            if not isinstance(issued, (int, float)) or isinstance(issued, bool):
                raise OIDCError(401, "jwt_malformed")
            if float(issued) - skew > now:
                raise OIDCError(401, "jwt_not_yet_valid")

    def _principal(self, payload: Mapping[str, Any]) -> Principal:
        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            raise OIDCError(401, "jwt_missing_subject")
        raw_roles = payload.get(self.config.role_claim, [])
        if isinstance(raw_roles, str):
            roles = [raw_roles]
        elif isinstance(raw_roles, list) and all(isinstance(role, str) for role in raw_roles):
            roles = list(raw_roles)
        else:
            raise OIDCError(401, "jwt_role_claim_invalid")
        names: list[str] = []
        for role in roles:
            names.extend(self.config.role_map.get(role, ()))
        if not names:
            raise OIDCError(403, "insufficient_role")
        try:
            scopes = TokenScope.parse(names)
        except ValueError as exc:
            raise OIDCError(403, "insufficient_role") from exc
        return Principal(token_id=subject, scopes=scopes)


def _load_jwks(jwks: Mapping[str, Any]) -> dict[str, Any]:
    try:
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise ValueError("OIDC verification needs the 'cryptography' dependency") from exc
    keys = jwks.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ValueError("oidc jwks must contain a non-empty 'keys' list")
    loaded: dict[str, Any] = {}
    for index, entry in enumerate(keys):
        if not isinstance(entry, Mapping):
            raise ValueError(f"oidc jwks key {index} must be an object")
        if entry.get("kty") != "RSA":
            raise ValueError(f"oidc jwks key {index} is not RSA")
        if entry.get("use") not in (None, "sig"):
            raise ValueError(f"oidc jwks key {index} is not a signing key")
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            raise ValueError(f"oidc jwks key {index} needs a non-empty kid")
        if kid in loaded:
            raise ValueError(f"duplicate oidc jwks kid {kid!r}")
        try:
            modulus = _b64url_uint(str(entry["n"]), field="n")
            exponent = _b64url_uint(str(entry["e"]), field="e")
            loaded[kid] = RSAPublicNumbers(exponent, modulus).public_key()
        except (KeyError, OIDCError, ValueError) as exc:
            raise ValueError(f"oidc jwks key {kid!r} is malformed") from exc
    return loaded


def token_fingerprint(token: str) -> str:
    """A stable, non-reversible label for a JWT in logs and rate windows."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def now_utc() -> datetime:
    """The verifier's default clock, exposed for tests and callers."""

    return datetime.fromtimestamp(time.time(), tz=timezone.utc)
