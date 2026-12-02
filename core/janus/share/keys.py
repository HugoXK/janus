"""Ed25519 identities for signed share bundles (#22).

The private key lives in one file with mode ``0600``. ``load_or_create`` refuses
a key another account can read and never rewrites an existing one: losing the
seed would silently change the fingerprint every receiver has pinned, so a bad
file is an error, not a rotation. Public keys are raw 32 bytes, base64-encoded
when they cross the wire, and the fingerprint is the first 16 hex characters of
``sha256(public_bytes)`` so a person can compare two lines by eye.
"""

from __future__ import annotations

import base64
import hashlib
import os
import stat
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

DEFAULT_IDENTITY_PATH = Path("~/.janus/identity/ed25519.pem")
SEED_BYTES = 32
PUBLIC_KEY_BYTES = 32
FINGERPRINT_HEX_LENGTH = 16


class Identity:
    """An Ed25519 key pair, addressed by the base64 of its raw public key."""

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key = private_key

    @classmethod
    def from_seed(cls, seed: bytes) -> "Identity":
        if len(seed) != SEED_BYTES:
            raise ValueError(f"seed must be {SEED_BYTES} bytes, got {len(seed)}")
        return cls(Ed25519PrivateKey.from_private_bytes(bytes(seed)))

    @classmethod
    def load_or_create(cls, path: str | Path | None = None) -> "Identity":
        target = Path(path).expanduser() if path else DEFAULT_IDENTITY_PATH.expanduser()
        if os.path.lexists(target):
            info = target.lstat()
            if stat.S_ISLNK(info.st_mode):
                # ``lstat`` first: a symlink is refused before ``stat``/``read``
                # can follow it into another account's key file (F1).
                if not target.exists():
                    raise ValueError(
                        f"{target} is a broken symlink; refusing to create an identity there"
                    )
                raise ValueError(
                    f"{target} is a symlink; refusing to load an identity through it"
                )
            _reject_loose_permissions(target, info)
            data = target.read_bytes()
            key = serialization.load_pem_private_key(data, password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError(f"{target} does not hold an Ed25519 private key")
            return cls(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # ``mkdir`` is masked by the process umask (0002 leaves 0o775), so set the
        # key directory explicitly: a private key must not be listable by others.
        os.chmod(target.parent, 0o700)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            view = memoryview(pem)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
        finally:
            os.close(descriptor)
        return cls(key)

    @property
    def seed(self) -> bytes:
        return self._private_key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )

    @property
    def public_key(self) -> Ed25519PublicKey:
        return self._private_key.public_key()

    def public_key_bytes(self) -> bytes:
        return self.public_key.public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )

    def public_key_b64(self) -> str:
        return base64.b64encode(self.public_key_bytes()).decode("ascii")

    def fingerprint(self) -> str:
        return hashlib.sha256(self.public_key_bytes()).hexdigest()[:FINGERPRINT_HEX_LENGTH]

    def sign(self, data: bytes) -> bytes:
        return self._private_key.sign(data)


def _reject_loose_permissions(target: Path, info: os.stat_result) -> None:
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise ValueError(
            f"{target} has mode {mode:03o}; an identity key must not be readable "
            "or writable by group or others (expected 0600)"
        )
