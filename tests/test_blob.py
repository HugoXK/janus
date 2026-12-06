from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.blob import (
    BLOB_GC_GRACE,
    BlobReferencedError,
    EncryptedBlobStore,
    LocalBlobStore,
    _is_blob_path,
)
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()


def _observation(obs_id: str, raw_hash: str) -> Observation:
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=ObservationKind.news,
        source="rss",
        published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        value={"title": obs_id},
        raw_hash=raw_hash,
    )


def _touch(path: Path, at: datetime) -> None:
    epoch = at.timestamp()
    os.utime(path, (epoch, epoch))


def test_identical_payloads_share_one_blob(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    first = store.put(b"same")
    second = store.put(b"same")
    assert first == second
    assert store.metrics() == {"blobs": 1, "bytes": 4}
    assert store.verify(first) is True


def test_canonical_json_is_order_independent(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    first = store.put_json({"b": 2, "a": 1})
    second = store.put_json({"a": 1, "b": 2})
    assert first == second
    assert store.get_json(first) == {"a": 1, "b": 2}


def test_put_repairs_a_truncated_blob_at_the_final_path(tmp_path) -> None:
    root = tmp_path / "blobs"
    store = LocalBlobStore(root)
    digest = store.put(b"original payload")
    store.path(digest).write_bytes(b"orig")

    assert store.verify(digest) is False
    assert store.put(b"original payload") == digest
    assert store.verify(digest) is True
    assert store.get(digest) == b"original payload"
    assert not list(root.glob("*/*.tmp"))


def test_put_leaves_no_temporary_file(tmp_path) -> None:
    root = tmp_path / "blobs"
    store = LocalBlobStore(root)
    store.put(b"one")
    store.put(b"two")

    assert not list(root.glob("*/*.tmp"))
    assert sorted(path.name for path in root.glob("*/*")) == store.iter_digests()


def test_gc_keeps_referenced_blobs(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    shared = store.put(b"shared")
    orphan = store.put(b"orphan")
    janus.insert_observation(_observation("one", shared))
    janus.insert_observation(_observation("two", shared))

    result = store.gc(janus, grace=timedelta(0))

    assert result.scanned == 2
    assert result.kept == 1
    assert result.deleted == 1
    assert result.bytes_freed == len(b"orphan")
    assert result.would_delete == 1
    assert result.dry_run is False
    assert store.path(shared).exists()
    assert not store.path(orphan).exists()

    janus.connection.execute("DELETE FROM observation WHERE id = 'one'")
    janus.connection.commit()
    assert store.gc(janus, grace=timedelta(0)).kept == 1
    assert store.path(shared).exists()


def test_gc_dry_run_reports_without_deleting(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    orphan = store.put(b"orphan")

    result = store.gc(janus, dry_run=True, grace=timedelta(0))

    assert result.dry_run is True
    assert result.deleted == 0
    assert result.bytes_freed == 0
    assert result.would_delete == 1
    assert result.would_free == len(b"orphan")
    assert store.path(orphan).exists()


def test_gc_skips_a_blob_written_inside_the_grace_window(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    digest = store.put(b"about to be referenced")
    written = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    _touch(store.path(digest), written)

    pending = store.gc(janus, now=written)
    assert pending.skipped == 1
    assert pending.deleted == 0
    assert pending.would_delete == 0
    assert store.path(digest).exists()

    settled = store.gc(janus, now=written + BLOB_GC_GRACE)
    assert settled.skipped == 0
    assert settled.deleted == 1
    assert not store.path(digest).exists()


def test_gc_keeps_an_old_referenced_blob(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    shared = store.put(b"shared")
    janus.insert_observation(_observation("one", shared))
    long_ago = datetime(2020, 1, 1, tzinfo=timezone.utc)
    _touch(store.path(shared), long_ago)

    result = store.gc(janus, now=long_ago + timedelta(days=1))

    assert result.kept == 1
    assert result.deleted == 0
    assert store.path(shared).exists()


def test_gc_rejects_a_naive_clock_and_negative_grace(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")

    with pytest.raises(ValueError, match="timezone-aware"):
        store.gc(janus, now=datetime(2026, 1, 1, 12, 0))
    with pytest.raises(ValueError, match="not be negative"):
        store.gc(janus, grace=timedelta(seconds=-1))


def test_iter_digests_ignores_stray_and_misplaced_files(tmp_path) -> None:
    root = tmp_path / "blobs"
    store = LocalBlobStore(root)
    digest = store.put(b"real")
    stray = root / "zz" / ("z" * 64)
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"stray")
    misplaced = root / "ff" / digest
    misplaced.parent.mkdir(parents=True)
    misplaced.write_bytes(b"misplaced")
    short = root / digest[:2] / "not-a-digest"
    short.write_bytes(b"short")

    assert store.iter_digests() == [digest]
    assert store.metrics() == {"blobs": 1, "bytes": 4}

    result = store.gc(JanusStore(":memory:"), grace=timedelta(0))
    assert result.scanned == 1
    assert result.deleted == 1
    assert stray.exists()
    assert misplaced.exists()
    assert short.exists()


def test_gc_tolerates_a_file_that_vanishes_mid_scan(tmp_path, monkeypatch) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    store.put(b"gone")
    monkeypatch.setattr(LocalBlobStore, "iter_digests", lambda self: ["a" * 64])

    result = store.gc(JanusStore(":memory:"), grace=timedelta(0))

    assert result.scanned == 0
    assert result.vanished == 1
    assert result.deleted == 0


def test_metrics_tolerates_a_file_that_vanishes_mid_scan(tmp_path, monkeypatch) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    monkeypatch.setattr(LocalBlobStore, "iter_digests", lambda self: ["a" * 64])

    assert store.metrics() == {"blobs": 0, "bytes": 0}


def test_referenced_digests_ignores_empty_raw_hash(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    janus.insert_observation(_observation("manual", ""))

    assert store.referenced_digests(janus) == set()


def test_delete_refuses_a_referenced_blob(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    digest = store.put(b"in use")
    janus.insert_observation(_observation("one", digest))

    with pytest.raises(BlobReferencedError) as excinfo:
        store.delete(digest, janus)

    assert excinfo.value.references == 1
    assert digest[:12] in str(excinfo.value)
    assert store.path(digest).exists()


def test_delete_returns_bytes_and_missing_is_none(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    digest = store.put(b"gone")
    assert store.delete(digest, janus) == 4
    assert store.delete(digest, janus) is None


def test_cli_dry_run_and_real_run_are_distinguishable(tmp_path) -> None:
    root = tmp_path / "blobs"
    db = tmp_path / "janus.db"
    store = LocalBlobStore(root)
    janus = JanusStore(str(db))
    orphan = store.put(b"orphan")
    _touch(store.path(orphan), datetime(2020, 1, 1, tzinfo=timezone.utc))
    janus.close()

    dry = runner.invoke(
        app, ["blob", "gc", "--root", str(root), "--db", str(db), "--dry-run", "--json"]
    )
    assert dry.exit_code == 0, dry.output
    dry_payload = json.loads(dry.output)
    assert dry_payload["dry_run"] is True
    assert dry_payload["deleted"] == 0
    assert dry_payload["would_delete"] == 1
    assert store.path(orphan).exists()

    real = runner.invoke(app, ["blob", "gc", "--root", str(root), "--db", str(db), "--json"])
    assert real.exit_code == 0, real.output
    real_payload = json.loads(real.output)
    assert real_payload["dry_run"] is False
    assert real_payload["deleted"] == 1
    assert real_payload["would_delete"] == 1
    assert not store.path(orphan).exists()


def test_rejects_non_hex_digest(tmp_path) -> None:
    """A digest is an address, not a path (#610).

    ``../outside.txt`` used to climb out of the blob root and ``get()``
    returned the file; the wrong-length and uppercase cases pin the exact
    shape the entry check must accept.
    """

    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    sealed = EncryptedBlobStore(
        tmp_path / "sealed", JanusStore(":memory:", master_key=b"m" * 32).sealer
    )
    outside = tmp_path / "outside.txt"
    outside.write_text("not a blob", encoding="utf-8")
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))

    bad = [
        f"../{outside.name}",
        "",
        "a" * 63,
        "a" * 65,
        "G" * 64,
        "A" * 64,
    ]
    for digest in bad:
        calls = (
            lambda d=digest: store.path(d),
            lambda d=digest: store.get(d),
            lambda d=digest: store.verify(d),
            lambda d=digest: store.delete(d, janus),
        )
        for call in calls:
            with pytest.raises(ValueError) as excinfo:
                call()
            message = str(excinfo.value)
            assert "digest" in message
            assert "^[0-9a-f]{64}$" in message

    # The same guard backs EncryptedBlobStore.path(): its get()/verify() read
    # through the same root, so an unguarded sibling would keep the traversal.
    for digest in bad:
        for call in (
            lambda d=digest: sealed.path(d),
            lambda d=digest: sealed.get(d),
            lambda d=digest: sealed.verify(d),
        ):
            with pytest.raises(ValueError):
                call()

    after = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))
    assert after == before
    assert outside.read_text(encoding="utf-8") == "not a blob"


def _root_with_a_newline_suffixed_name(tmp_path: Path) -> tuple[Path, str]:
    """One valid blob plus a file whose name is its digest plus a newline."""

    root = tmp_path / "blobs"
    store = LocalBlobStore(root)
    digest = store.put(b"real payload")
    (root / digest[:2] / (digest + "\n")).write_bytes(b"stray")
    return root, digest


def test_iter_digests_skips_a_newline_suffixed_name(tmp_path) -> None:
    root, digest = _root_with_a_newline_suffixed_name(tmp_path)

    assert LocalBlobStore(root).iter_digests() == [digest]


def test_metrics_and_gc_ignore_a_newline_suffixed_name(tmp_path) -> None:
    root, digest = _root_with_a_newline_suffixed_name(tmp_path)
    store = LocalBlobStore(root)
    size = store.path(digest).stat().st_size

    assert store.metrics() == {"blobs": 1, "bytes": size}
    result = store.gc(JanusStore(":memory:"), dry_run=True, grace=timedelta(0))
    assert result.scanned == 1


def test_both_scanners_accept_the_same_names(tmp_path) -> None:
    names = ["a" * 64, "a" * 64 + "\n", "A" * 64, "g" * 64, "a" * 63, "a" * 65]
    root = tmp_path / "blobs"
    store = EncryptedBlobStore(
        root, JanusStore(":memory:", master_key=b"m" * 32).sealer
    )
    for name in names:
        path = root / name[:2] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stray")

    listed = {digest for digest, _path in store._iter_blobs()}
    accepted = [name for name in names if _is_blob_path(root / name[:2] / name)]

    assert accepted == ["a" * 64]
    assert listed == {"a" * 64}
    for name in names:
        assert _is_blob_path(root / name[:2] / name) == (name in listed)


def test_every_listed_digest_is_addressable(tmp_path) -> None:
    root, _digest = _root_with_a_newline_suffixed_name(tmp_path)

    store = LocalBlobStore(root)

    assert all(store.path(digest) for digest in store.iter_digests())
