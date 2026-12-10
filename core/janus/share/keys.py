"""Ed25519 identities for signed share bundles (#22).

The private key lives in one file with mode ``0600``. ``load_or_create`` refuses
a key another account can read and never rewrites an existing one: losing the
seed would silently change the fingerprint every receiver has pinned, so a bad
file is an error, not a rotation.

The key's directory must be exactly ``0700`` and owned by the calling account;
it is created that way when missing and **refused, never chmod'ed**, when it
already exists with any other mode. That is an API change: a relative path such
as ``ed25519.pem`` in a ``0755`` working directory now raises. Public keys are raw 32 bytes, base64-encoded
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
    def load(cls, path: str | Path) -> "Identity":
        """Load an existing identity and never create one.

        ``load_or_create`` is the right call for a first run; an approval path
        must not mint a new signing key just because a filename was mistyped.
        """

        target = Path(path).expanduser()
        if not os.path.lexists(target):
            raise ValueError(
                f"{target} does not exist; refusing to create an identity for a signature"
            )
        _require_private_directory(target.parent)
        info = target.lstat()
        if stat.S_ISLNK(info.st_mode):
            if not target.exists():
                raise ValueError(
                    f"{target} is a broken symlink; refusing to load an identity through it"
                )
            raise ValueError(
                f"{target} is a symlink; refusing to load an identity through it"
            )
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(
                f"{target} is not a regular file; refusing to load an identity from it"
            )
        _reject_loose_permissions(target, info)
        data = _read_key_bytes(target, info)
        key = serialization.load_pem_private_key(data, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError(f"{target} does not hold an Ed25519 private key")
        return cls(key)

    @classmethod
    def load_or_create(cls, path: str | Path | None = None) -> "Identity":
        target = Path(path).expanduser() if path else DEFAULT_IDENTITY_PATH.expanduser()
        if os.path.lexists(target):
            return cls.load(target)
        # ``mkdir`` is masked by the process umask, which can only clear bits, so
        # 0o700 is the ceiling: a freshly created directory is private already.
        # A directory that already exists is checked, never narrowed — it may be
        # a caller-supplied path whose mode is not ours to change.
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            # ``parents=True`` on a path whose parent is a regular file raises
            # FileExistsError; callers get this module's ValueError, not an
            # errno from ``mkdir``.
            raise ValueError(
                f"{target.parent} cannot be used as an identity directory: {exc}"
            ) from exc
        _require_private_directory(target.parent)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        try:
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError as exc:
            raise ValueError(
                f"{target} cannot be created as an identity key: {exc}"
            ) from exc
        try:
            view = memoryview(pem)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
        except OSError as exc:
            raise ValueError(f"{target} cannot be written: {exc}") from exc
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


def _read_key_bytes(target: Path, info: os.stat_result) -> bytes:
    """Read the key through one descriptor, refusing a substitution race.

    ``O_NOFOLLOW`` keeps a symlink planted after the ``lstat`` from being
    followed, and ``fstat`` proves the descriptor still names the inode that was
    checked — otherwise a swapped file would hand back someone else's key (F1).
    """

    try:
        descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        # ``O_NOFOLLOW`` turns a symlink planted after the lstat into ELOOP; a
        # mode that changed mid-flight can give EACCES. Both are refusals this
        # module promises as ValueError, not errno escapes.
        raise ValueError(f"{target} cannot be opened as an identity key: {exc}") from exc
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(
                f"{target} is not a regular file; refusing to load an identity from it"
            )
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError(
                f"{target} changed while it was being opened; refusing to load "
                "an identity from it"
            )
        _reject_loose_permissions(target, opened)
        chunks: list[bytes] = []
        try:
            while chunk := os.read(descriptor, 65536):
                chunks.append(chunk)
        except OSError as exc:
            raise ValueError(f"{target} cannot be read: {exc}") from exc
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _require_private_directory(directory: Path) -> None:
    """The key's directory must be a real directory only its owner can enter.

    A group-writable or world-writable parent lets another account replace the
    key file before this process reads it; requiring 0o700 keeps the check where
    the substitution happens. The directory is never chmod'ed: it can be a
    caller-supplied path, and narrowing it would be a side effect on a path this
    function does not own.
    """

    try:
        info = directory.lstat()
    except FileNotFoundError:
        raise ValueError(
            f"{directory} does not exist; cannot hold an identity key"
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(
            f"{directory} is a symlink; refusing to use it as an identity directory"
        )
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{directory} is not a directory; cannot hold an identity key")
    if info.st_uid != os.geteuid():
        raise ValueError(
            f"{directory} is owned by uid {info.st_uid}, not {os.geteuid()}; "
            "refusing to load an identity from another account's directory"
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o700:
        # Exact, not a 0o077 bitmask: 0o500 has no group/other bits yet an
        # unreadable directory is not a usable key directory, and the create
        # path would then fail with a raw EACCES instead of a named refusal.
        raise ValueError(
            f"{directory} has mode 0{mode:03o}; an identity directory must be "
            "exactly 0700"
        )


def _reject_loose_permissions(target: Path, info: os.stat_result) -> None:
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise ValueError(
            f"{target} has mode {mode:03o}; an identity key must not be readable "
            "or writable by group or others (expected 0600)"
        )
