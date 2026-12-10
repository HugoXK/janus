"""Asymmetric release signatures, standard library only (#734).

The HMAC envelope in :mod:`janus.release_sign` proves that the verifier and the
signer share a secret. That is enough to detect a changed manifest, but it cannot
prove *who* signed a public release: every installer would need the same secret
the release job holds.

This module adds an RSASSA-PKCS1-v1_5 / SHA-256 envelope over the same manifest
bytes. The private key stays with the release job (normally a KMS or a file that
is never committed); the public key is published with the release, so an
installer can check the manifest without holding a signing secret.

It is deliberately standard-library only, like the HMAC path (#453): the job that
holds the key must not execute the project's dependency tree. Key files are PEM
(PKCS#1 or PKCS#8 for private keys, SPKI or PKCS#1 for public keys) or raw DER.
Only RSA keys are accepted; a key of another type is refused by name rather than
misinterpreted.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any, Mapping

MANIFEST_NAME = "MANIFEST.json"
ASYMMETRIC_SIGNATURE_NAME = "MANIFEST.sig.rsa"
ASYMMETRIC_ALGORITHM = "rsa-sha256"
#: DER prefix of ``DigestInfo(SHA-256)``: SEQUENCE { AlgorithmIdentifier, OCTET STRING }.
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class AsymmetricSignatureError(Exception):
    """A key, a signature or an envelope this module cannot use."""


def _read(path: str | Path | bytes) -> bytes:
    if isinstance(path, (bytes, bytearray)):
        return bytes(path)
    try:
        return Path(path).read_bytes()
    except FileNotFoundError as exc:
        raise AsymmetricSignatureError(f"missing: {path}") from exc
    except OSError as exc:
        raise AsymmetricSignatureError(f"could not read {path}: {exc}") from exc


def _pem_der(value: str | Path | bytes) -> bytes:
    """Accept PEM or raw DER; a PEM label is not otherwise trusted."""

    data = _read(value)
    if b"-----BEGIN" not in data:
        return data
    text = data.decode("ascii", errors="strict")
    body = []
    inside = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("-----BEGIN"):
            inside = True
            continue
        if line.startswith("-----END"):
            inside = False
            continue
        if inside and line:
            body.append(line)
    if not body:
        raise AsymmetricSignatureError("PEM body is empty")
    try:
        return base64.b64decode("".join(body), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise AsymmetricSignatureError(f"PEM body is not base64: {exc}") from exc


def _tlv(data: bytes, offset: int = 0) -> tuple[int, bytes, int]:
    if offset + 2 > len(data):
        raise AsymmetricSignatureError("truncated DER value")
    tag = data[offset]
    length = data[offset + 1]
    cursor = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or cursor + count > len(data):
            raise AsymmetricSignatureError("invalid DER length")
        length = int.from_bytes(data[cursor : cursor + count], "big")
        cursor += count
    end = cursor + length
    if end > len(data):
        raise AsymmetricSignatureError("truncated DER value")
    return tag, data[cursor:end], end


def _sequence(value: bytes) -> list[tuple[int, bytes]]:
    items = []
    offset = 0
    while offset < len(value):
        tag, body, offset = _tlv(value, offset)
        items.append((tag, body))
    return items


def _integer(tag: int, value: bytes, label: str) -> int:
    if tag != 0x02:
        raise AsymmetricSignatureError(f"{label} is not a DER INTEGER")
    if not value:
        raise AsymmetricSignatureError(f"{label} is empty")
    return int.from_bytes(value, "big", signed=False)


def _rsa_public_from_spki(der: bytes) -> tuple[int, int]:
    tag, body, _ = _tlv(der, 0)
    if tag != 0x30:
        raise AsymmetricSignatureError("public key is not a DER SEQUENCE")
    items = _sequence(body)
    if len(items) < 2 or items[0][0] != 0x30 or items[1][0] != 0x03:
        raise AsymmetricSignatureError("public key is not an RSA SubjectPublicKeyInfo")
    bit_string = items[1][1]
    if not bit_string or bit_string[0] != 0:
        raise AsymmetricSignatureError("public key BIT STRING is not octet-aligned")
    inner_tag, inner, _ = _tlv(bit_string[1:], 0)
    if inner_tag != 0x30:
        raise AsymmetricSignatureError("public key is not an RSA key")
    parts = _sequence(inner)
    if len(parts) != 2:
        raise AsymmetricSignatureError("RSA public key does not carry modulus and exponent")
    return (
        _integer(parts[0][0], parts[0][1], "modulus"),
        _integer(parts[1][0], parts[1][1], "exponent"),
    )


def _rsa_public_from_pkcs1(der: bytes) -> tuple[int, int]:
    tag, body, _ = _tlv(der, 0)
    if tag != 0x30:
        raise AsymmetricSignatureError("public key is not a DER SEQUENCE")
    parts = _sequence(body)
    if len(parts) != 2:
        raise AsymmetricSignatureError("RSA public key does not carry modulus and exponent")
    return (
        _integer(parts[0][0], parts[0][1], "modulus"),
        _integer(parts[1][0], parts[1][1], "exponent"),
    )


def _rsa_private_from_pkcs1(der: bytes) -> tuple[int, int, int]:
    tag, body, _ = _tlv(der, 0)
    if tag != 0x30:
        raise AsymmetricSignatureError("private key is not a DER SEQUENCE")
    parts = _sequence(body)
    if len(parts) < 4:
        raise AsymmetricSignatureError("RSA private key is incomplete")
    version = _integer(parts[0][0], parts[0][1], "version")
    if version not in (0, 1):
        raise AsymmetricSignatureError(f"unsupported RSA private key version {version}")
    return (
        _integer(parts[1][0], parts[1][1], "modulus"),
        _integer(parts[2][0], parts[2][1], "public exponent"),
        _integer(parts[3][0], parts[3][1], "private exponent"),
    )


def read_public_key(value: str | Path | bytes) -> tuple[int, int]:
    """Return ``(modulus, exponent)`` from a PEM or DER RSA public key."""

    der = _pem_der(value)
    try:
        return _rsa_public_from_spki(der)
    except AsymmetricSignatureError:
        try:
            return _rsa_public_from_pkcs1(der)
        except AsymmetricSignatureError as exc:
            raise AsymmetricSignatureError(
                "not an RSA public key (SPKI or PKCS#1 PEM/DER)"
            ) from exc


def read_private_key(value: str | Path | bytes) -> tuple[int, int, int]:
    """Return ``(modulus, public_exponent, private_exponent)`` from a private key."""

    der = _pem_der(value)
    try:
        tag, body, _ = _tlv(der, 0)
        if tag != 0x30:
            raise AsymmetricSignatureError("private key is not a DER SEQUENCE")
        items = _sequence(body)
        # PKCS#8: SEQUENCE { INTEGER version, AlgorithmIdentifier, OCTET STRING }.
        if len(items) >= 3 and items[2][0] == 0x04:
            inner_tag, inner, _ = _tlv(items[2][1], 0)
            if inner_tag != 0x30:
                raise AsymmetricSignatureError("PKCS#8 payload is not an RSA key")
            return _rsa_private_from_pkcs1(items[2][1])
    except AsymmetricSignatureError:
        pass
    try:
        return _rsa_private_from_pkcs1(der)
    except AsymmetricSignatureError as exc:
        raise AsymmetricSignatureError(
            "not an RSA private key (PKCS#8 or PKCS#1 PEM/DER)"
        ) from exc


def _der_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    body = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def _der_integer(value: int) -> bytes:
    body = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    if body[0] & 0x80:
        body = b"\x00" + body
    return b"\x02" + _der_length(len(body)) + body


def _spki_der(modulus: int, exponent: int) -> bytes:
    rsa = _der_integer(modulus) + _der_integer(exponent)
    rsa = b"\x30" + _der_length(len(rsa)) + rsa
    # AlgorithmIdentifier for rsaEncryption, with NULL parameters.
    algorithm = bytes.fromhex("300d06092a864886f70d0101010500")
    bit_string = b"\x03" + _der_length(len(rsa) + 1) + b"\x00" + rsa
    body = algorithm + bit_string
    return b"\x30" + _der_length(len(body)) + body


def key_id_for_public_key(value: str | Path | bytes) -> str:
    """A stable fingerprint of the public key, safe to publish."""

    modulus, exponent = read_public_key(value)
    return hashlib.sha256(_spki_der(modulus, exponent)).hexdigest()


def _expected_encoded(digest: bytes, size: int) -> bytes:
    tail = _SHA256_DIGEST_INFO + digest
    if size < len(tail) + 11:
        raise AsymmetricSignatureError(
            f"RSA modulus is too small for a SHA-256 signature ({size} bytes)"
        )
    return b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail


def sign_manifest_bytes(
    manifest: bytes, private_key: str | Path | bytes, *, key_id: str = ""
) -> dict[str, str]:
    """Sign manifest bytes and return the published envelope."""

    modulus, _exponent, private_exponent = read_private_key(private_key)
    size = (modulus.bit_length() + 7) // 8
    encoded = _expected_encoded(hashlib.sha256(manifest).digest(), size)
    signature = pow(int.from_bytes(encoded, "big"), private_exponent, modulus)
    return {
        "algorithm": ASYMMETRIC_ALGORITHM,
        "key_id": key_id or key_id_for_public_key(_public_der(modulus, _exponent)),
        "signature": base64.b64encode(signature.to_bytes(size, "big")).decode("ascii"),
    }


def _public_der(modulus: int, exponent: int) -> bytes:
    return _spki_der(modulus, exponent)


def verify_manifest_bytes(
    manifest: bytes,
    envelope: Mapping[str, Any] | str | bytes,
    public_key: str | Path | bytes,
) -> None:
    """Verify an asymmetric envelope; raise on any disagreement.

    The check covers the manifest *file bytes*, so it can be done by a tool that
    never rebuilt the manifest. A malformed envelope, an unsupported algorithm or
    a wrong key is refused by name; a wrong signature is ``signature invalid``.
    """

    if isinstance(envelope, (str, bytes)):
        try:
            payload = json.loads(envelope)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AsymmetricSignatureError(f"signature is not valid JSON: {exc}") from exc
    else:
        payload = dict(envelope)
    if not isinstance(payload, dict):
        raise AsymmetricSignatureError("signature envelope is not a JSON object")
    algorithm = payload.get("algorithm")
    if algorithm != ASYMMETRIC_ALGORITHM:
        raise AsymmetricSignatureError(
            f"unsupported asymmetric algorithm {algorithm!r}; expected {ASYMMETRIC_ALGORITHM!r}"
        )
    encoded = payload.get("signature")
    if not isinstance(encoded, str) or not encoded:
        raise AsymmetricSignatureError("signature envelope has no signature")
    try:
        signature = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise AsymmetricSignatureError(f"signature is not base64: {exc}") from exc
    modulus, exponent = read_public_key(public_key)
    size = (modulus.bit_length() + 7) // 8
    if len(signature) != size:
        raise AsymmetricSignatureError(
            f"signature invalid: {len(signature)} bytes, key expects {size}"
        )
    actual = pow(int.from_bytes(signature, "big"), exponent, modulus).to_bytes(size, "big")
    expected = _expected_encoded(hashlib.sha256(manifest).digest(), size)
    if not hmac.compare_digest(actual, expected):
        raise AsymmetricSignatureError("signature invalid: does not match the manifest")


def write_signature(
    manifest_path: str | Path,
    out: str | Path,
    *,
    private_key: str | Path | bytes,
    key_id: str = "",
) -> dict[str, str]:
    """Write the asymmetric envelope over the manifest bytes, atomically."""

    manifest_path = Path(manifest_path)
    manifest = _read(manifest_path)
    payload = sign_manifest_bytes(manifest, private_key, key_id=key_id)
    target = Path(out)
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        tmp.replace(target)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise AsymmetricSignatureError(f"could not write {target}: {exc}") from exc
    return payload
