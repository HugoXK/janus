from __future__ import annotations

import base64
import errno
import os
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from janus.share.keys import PUBLIC_KEY_BYTES, Identity

# RFC 8032 section 7.1, TEST 1: empty message.
RFC8032_SEED_1 = bytes.fromhex(
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
)
RFC8032_PUBLIC_1 = bytes.fromhex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
)
RFC8032_SIGNATURE_1 = bytes.fromhex(
    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555f"
    "b8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
)

# RFC 8032 section 7.1, TEST 3: public key derivation for the "af82" message.
RFC8032_SEED_3 = bytes.fromhex(
    "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7"
)
RFC8032_PUBLIC_3 = bytes.fromhex(
    "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025"
)


def test_rfc8032_test_1_vector() -> None:
    identity = Identity.from_seed(RFC8032_SEED_1)
    assert identity.public_key_bytes() == RFC8032_PUBLIC_1
    assert identity.sign(b"") == RFC8032_SIGNATURE_1
    Ed25519PublicKey.from_public_bytes(RFC8032_PUBLIC_1).verify(
        identity.sign(b""), b""
    )


def test_rfc8032_test_3_public_key_derivation() -> None:
    identity = Identity.from_seed(RFC8032_SEED_3)
    assert identity.public_key_bytes() == RFC8032_PUBLIC_3
    Ed25519PublicKey.from_public_bytes(RFC8032_PUBLIC_3).verify(
        identity.sign(bytes.fromhex("af82")), bytes.fromhex("af82")
    )


def test_seed_must_be_32_bytes() -> None:
    with pytest.raises(ValueError, match="seed must be 32 bytes, got 31"):
        Identity.from_seed(b"\x00" * 31)



def test_public_key_b64_and_fingerprint_are_stable() -> None:
    identity = Identity.from_seed(RFC8032_SEED_1)
    encoded = identity.public_key_b64()
    assert base64.b64decode(encoded) == RFC8032_PUBLIC_1
    assert len(base64.b64decode(encoded)) == PUBLIC_KEY_BYTES
    assert identity.fingerprint() == "21fe31dfa154a261"
    assert identity.fingerprint() == identity.fingerprint()


def test_load_or_create_writes_a_0600_file_and_reloads_it(tmp_path) -> None:
    target = tmp_path / "identity" / "ed25519.pem"
    created = Identity.load_or_create(target)
    assert target.exists()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    loaded = Identity.load_or_create(target)
    assert loaded.public_key_b64() == created.public_key_b64()
    assert loaded.fingerprint() == created.fingerprint()
    assert loaded.seed == created.seed


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_load_rejects_a_group_or_world_readable_key(tmp_path, mode: int) -> None:
    target = tmp_path / "ed25519.pem"
    Identity.load_or_create(target)
    os.chmod(target, mode)
    with pytest.raises(ValueError, match="must not be readable or writable by group or others"):
        Identity.load_or_create(target)


def test_load_rejects_a_non_ed25519_pem(tmp_path) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    target = tmp_path / "rsa.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    target.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    os.chmod(target, 0o600)
    with pytest.raises(ValueError, match="does not hold an Ed25519 private key"):
        Identity.load_or_create(target)


def test_load_refuses_a_broken_symlink_instead_of_a_bare_errno(tmp_path) -> None:
    target = tmp_path / "identity.pem"
    target.symlink_to(tmp_path / "missing.pem")
    with pytest.raises(ValueError, match="broken symlink"):
        Identity.load_or_create(target)
    assert not (tmp_path / "missing.pem").exists()


def test_load_or_create_keeps_the_key_directory_private(tmp_path) -> None:
    """F1: another local account must not be able to list the key directory."""

    target = tmp_path / "identity" / "ed25519.pem"
    Identity.load_or_create(target)
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


def test_load_refuses_a_symlink_to_an_existing_key(tmp_path) -> None:
    """F1: lstat first; a symlink must never be followed into a key file."""

    real = tmp_path / "real.pem"
    Identity.load_or_create(real)
    link = tmp_path / "identity.pem"
    link.symlink_to(real)

    with pytest.raises(
        ValueError, match="is a symlink; refusing to load an identity through it"
    ):
        Identity.load_or_create(link)


def test_a_loose_key_directory_is_refused_not_narrowed(tmp_path) -> None:
    """F1: a group-writable parent lets another account swap the key file."""

    directory = tmp_path / "shared"
    directory.mkdir()
    os.chmod(directory, 0o775)
    with pytest.raises(ValueError, match="0775"):
        Identity.load_or_create(directory / "ed25519.pem")

    assert stat.S_IMODE(directory.stat().st_mode) == 0o775
    assert not (directory / "ed25519.pem").exists()


def test_a_private_key_directory_is_used_as_is(tmp_path) -> None:
    directory = tmp_path / "identity"
    directory.mkdir()
    os.chmod(directory, 0o700)
    Identity.load_or_create(directory / "ed25519.pem")
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_load_refuses_a_symlinked_key_directory(tmp_path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    os.chmod(real, 0o700)
    link = tmp_path / "identity"
    link.symlink_to(real, target_is_directory=True)

    with pytest.raises(
        ValueError, match="is a symlink; refusing to use it as an identity directory"
    ):
        Identity.load_or_create(link / "ed25519.pem")


def test_a_parent_with_mode_0500_is_refused_before_creating(tmp_path) -> None:
    """JR3 R2: a 0o077 bitmask lets 0o500 through, then ``os.open`` escapes."""

    directory = tmp_path / "locked"
    directory.mkdir()
    os.chmod(directory, 0o500)
    try:
        with pytest.raises(ValueError, match="exactly 0700"):
            Identity.load_or_create(directory / "ed25519.pem")
        assert not (directory / "ed25519.pem").exists()
    finally:
        os.chmod(directory, 0o700)


def test_a_symlink_planted_after_the_lstat_is_a_value_error(tmp_path, monkeypatch):
    """JR3 R2: ``O_NOFOLLOW`` raises ELOOP; that refusal must be a ValueError."""

    directory = tmp_path / "identity"
    directory.mkdir()
    os.chmod(directory, 0o700)
    target = directory / "ed25519.pem"
    Identity.load_or_create(target)

    real_open = os.open

    def racing_open(path, flags, *args, **kwargs):
        if Path(path) == target and flags & getattr(os, "O_NOFOLLOW", 0):
            raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(ValueError, match="cannot be opened as an identity key"):
        Identity.load_or_create(target)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo is not available")
def test_load_refuses_a_non_regular_key_file(tmp_path) -> None:
    directory = tmp_path / "identity"
    directory.mkdir()
    os.chmod(directory, 0o700)
    target = directory / "ed25519.pem"
    os.mkfifo(target)

    with pytest.raises(ValueError, match="not a regular file"):
        Identity.load_or_create(target)


def test_a_parent_that_is_a_regular_file_is_a_value_error(tmp_path) -> None:
    """AC4: an unusable parent is this module's ValueError, not an OSError."""

    blocker = tmp_path / "identity"
    blocker.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot be used as an identity directory"):
        Identity.load_or_create(blocker / "ed25519.pem")


def test_create_reports_a_write_failure_as_value_error(tmp_path, monkeypatch) -> None:
    """JR3 R3: the create path's ``OSError`` wrappers are load-bearing."""

    def private_dir(name: str) -> Path:
        directory = tmp_path / name
        directory.mkdir()
        os.chmod(directory, 0o700)
        return directory

    write_target = private_dir("write-failure") / "ed25519.pem"

    def no_space(descriptor: int, data: object) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "write", no_space)
    with pytest.raises(ValueError) as write_excinfo:
        Identity.load_or_create(write_target)
    monkeypatch.undo()
    assert "cannot be written" in str(write_excinfo.value)
    assert str(write_target) in str(write_excinfo.value)

    open_target = private_dir("open-failure") / "ed25519.pem"
    real_open = os.open

    def refusing_open(path, flags, *args, **kwargs):
        if Path(path) == open_target and flags & os.O_CREAT:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", refusing_open)
    with pytest.raises(ValueError) as open_excinfo:
        Identity.load_or_create(open_target)
    monkeypatch.undo()
    assert "cannot be created as an identity key" in str(open_excinfo.value)
    assert str(open_target) in str(open_excinfo.value)


def test_load_refuses_an_existing_key_in_a_loose_directory(tmp_path) -> None:
    """AC5: a key left by an older slice in a 0o775 directory is not trusted."""

    directory = tmp_path / "legacy"
    directory.mkdir()
    os.chmod(directory, 0o700)
    target = directory / "ed25519.pem"
    Identity.load_or_create(target)
    before = target.read_bytes()

    os.chmod(directory, 0o775)
    with pytest.raises(ValueError) as excinfo:
        Identity.load_or_create(target)

    message = str(excinfo.value)
    assert str(directory) in message
    assert "0775" in message
    assert "exactly 0700" in message
    assert stat.S_IMODE(directory.stat().st_mode) == 0o775
    assert target.read_bytes() == before
    # Scope: this asserts the tmp_path directory set up above, not the whole
    # filesystem; the loader is free to write elsewhere, it just must not here.
    assert sorted(entry.name for entry in directory.iterdir()) == ["ed25519.pem"]


def test_load_refuses_a_substituted_key_in_a_loose_directory(tmp_path) -> None:
    """AC5: a key swapped in through a group-writable directory is not accepted."""

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    directory = tmp_path / "legacy"
    directory.mkdir()
    os.chmod(directory, 0o700)
    target = directory / "ed25519.pem"
    Identity.load_or_create(target)

    attacker = Identity.from_seed(RFC8032_SEED_3)
    attacker_pem = Ed25519PrivateKey.from_private_bytes(attacker.seed).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    target.write_bytes(attacker_pem)
    os.chmod(target, 0o600)
    os.chmod(directory, 0o775)
    substitute = target.read_bytes()

    with pytest.raises(ValueError) as excinfo:
        Identity.load_or_create(target)

    message = str(excinfo.value)
    assert str(directory) in message
    assert "0775" in message
    assert "exactly 0700" in message
    # The refusal must not have read, rewritten or removed the substitute, and
    # the caller gets no Identity back at all (the raise above is the return).
    assert target.read_bytes() == substitute
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o775
