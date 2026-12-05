"""Append-only JSONL audit log for the share gate (#22).

One compact, key-sorted line per event, opened with ``O_APPEND`` and fsynced per
write: a crash loses nothing that was already acknowledged. The same file is the
replay store — the ``accepted`` lines carry the bundle nonce, so :func:`accept`
can refuse a verbatim replay without a second database.

Because the log *is* the replay store, "read the accepted nonces, then append"
has to be one critical section: :meth:`AuditLog.exclusive` takes an exclusive
``flock`` on ``<log>.lock`` so two processes cannot both see a nonce as absent
and both record it. ``exclusive`` is a plain, non-reentrant lock: every
outermost call opens its own descriptor, which is also why two threads are
serialised. Every public transition takes it — :meth:`AuditLog.append` always
locks — and the one nested caller (``accept()``) holds the section across the
replay check and calls :meth:`AuditLog.append_locked`, which documents that the
caller owns ``exclusive``. There is no in-process counter saying "already
locked", because a counter is copied by ``fork`` into a child that does not
hold the lock.

The directory holding the log is created ``0700`` and the log itself ``0600``:
the log names every subject a share was about, so it is not group-readable.
``O_NOFOLLOW`` is used for both the log and its lock file, so a symlink planted
in a shared directory cannot redirect an append into another file.
"""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from ..memory.models import utcnow

__all__ = ["AuditLog", "split_nul_splice"]

_RECORD_FIELDS = ("at", "event", "request_id", "actor")


def _is_record(value: Any) -> bool:
    """The shape :meth:`AuditLog.append` writes, one predicate for both readers."""

    return isinstance(value, dict) and all(
        isinstance(value.get(field), str) for field in _RECORD_FIELDS
    )


def split_nul_splice(line: bytes) -> list[bytes] | None:
    """Return the record parts of a NUL-spliced line, or ``None``.

    The writer never emits a raw NUL (``json.dumps`` escapes control
    characters), so a NUL inside a physical line is foreign. The ``2bd9f2c0``
    splice joined two records with one; :func:`split_nul_splice` recognises
    that shape only when every part is non-empty and parses as an audit
    record, which is the condition the documented recovery relies on.
    """

    if b"\x00" not in line:
        return None
    parts = line.split(b"\x00")
    if any(not part.strip() for part in parts):
        return None
    for part in parts:
        try:
            value = json.loads(part)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not _is_record(value):
            return None
    return parts


def _line_offset(lines: list[bytes], index: int) -> int:
    """Byte offset of line ``index`` in the original file."""

    return sum(len(line) + 1 for line in lines[:index])


def _splice_error(path: Path, line_number: int, offset: int, line: bytes) -> ValueError:
    parts = split_nul_splice(line)
    at = line.index(b"\x00")
    if parts is not None:
        detail = f"is {len(parts)} records joined by a NUL at +{at} — the 2bd9f2c0 splice"
    else:
        detail = f"contains a NUL at +{at}; the writer never emits one"
    return ValueError(
        f"audit log {path} line {line_number} (byte {offset}) {detail}; refusing to truncate"
    )


def _record_error(path: Path, line_number: int, offset: int, value: Any) -> ValueError:
    return ValueError(
        f"audit log {path} line {line_number} (byte {offset}) parses as JSON "
        f"{type(value).__name__} but is not an audit record"
    )


def _fsync_dir(directory: Path) -> None:
    """Make a newly created name durable (a file fsync does not cover the entry)."""

    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class AuditLog:
    """Append-only event log: ``{at, event, request_id, actor, detail}``."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _parent(self) -> Path:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return parent

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold an exclusive lock across a read-then-append replay check.

        The lock lives in ``<log>.lock`` rather than on the log itself: the log
        is opened ``O_APPEND`` per write, and locking a fresh descriptor each
        time is only sound if it names the same file, which a sidecar does.
        """

        self._parent()
        lock_path = self.path.with_name(self.path.name + ".lock")
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def append(
        self,
        event: str,
        *,
        request_id: str,
        actor: str,
        detail: Any = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """Append one record, taking the exclusive lock for this write.

        The lock also covers the tail repair: two processes appending onto a
        torn tail must not both truncate it.
        """

        with self.exclusive():
            return self.append_locked(
                event, request_id=request_id, actor=actor, detail=detail, at=at
            )

    def append_locked(
        self,
        event: str,
        *,
        request_id: str,
        actor: str,
        detail: Any = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """Append one record; the caller must already hold :meth:`exclusive`.

        This is the explicit in-lock path used by ``accept()``, which has to
        read the replay store and write its ``accepted`` line in one critical
        section. Calling this without ``exclusive()`` is a programming error:
        the write would skip the lock instead of blocking on it.
        """

        moment = at if at is not None else utcnow()
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("audit timestamps must be timezone-aware")
        record: dict[str, Any] = {
            "at": moment.astimezone(utcnow().tzinfo).isoformat(),
            "event": event,
            "request_id": request_id,
            "actor": actor,
            "detail": detail,
        }
        line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self._parent()
        created = not self.path.exists()
        descriptor = os.open(
            self.path,
            os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            # A crash can leave a torn or half-valid final line. Appending to it
            # would merge two records into one unparseable line, and a replay
            # check would then never see that nonce again: repair the tail back
            # to the last complete record before this write, under the caller's
            # lock when there is one.
            self._repair_tail(descriptor)
            os.write(descriptor, (line + "\n").encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if created:
            _fsync_dir(self.path.parent)
        return record

    def _repair_tail(self, descriptor: int) -> None:
        """Make the log end on a record boundary before this append.

        Three shapes, and only the tail is ever touched:

        * complete records plus a torn trailing fragment — truncate to the end
          of the last complete record;
        * complete records whose last one lost its newline — keep it and write
          the missing separator (never ``ftruncate`` past the end: that would
          leave a hole and merge two records into one unparseable line);
        * nothing parseable at all — refuse, because the log is the replay
          store and an unreadable non-empty log may be hiding an ``accepted``
          record whose nonce a caller would otherwise be free to replay.

        A bad line that is followed by a valid one is real corruption, not a
        torn tail, and is left for :meth:`events` to raise on.
        """

        size = os.fstat(descriptor).st_size
        if size == 0:
            return
        lines = os.pread(descriptor, size, 0).split(b"\n")
        terminated = bool(lines) and lines[-1] == b""
        if terminated:
            lines.pop()
        keep = len(lines)
        while keep > 0:
            candidate = lines[keep - 1]
            if b"\x00" in candidate:
                raise _splice_error(
                    self.path, keep, _line_offset(lines, keep - 1), candidate
                )
            if candidate.strip() == b"":
                keep -= 1
                continue
            try:
                value = json.loads(candidate)
            except (json.JSONDecodeError, UnicodeDecodeError):
                keep -= 1
                continue
            if not _is_record(value):
                raise _record_error(
                    self.path, keep, _line_offset(lines, keep - 1), value
                )
            break
        if keep == 0:
            raise ValueError(
                f"audit log {self.path} has no parseable record; if its only "
                "record was torn during the first append it cannot be repaired "
                f"— remove {self.path} by hand to start a new replay store "
                "(this discards replay memory; treat any bundle that was "
                "mid-append as unverified)"
            )
        offset = len(b"\n".join(lines[:keep]))
        if keep == len(lines) and not terminated:
            os.write(descriptor, b"\n")
            return
        end = offset + 1
        if end != size:
            os.ftruncate(descriptor, end)

    def events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        raw = self.path.read_bytes()
        text = raw.decode("utf-8")
        lines = text.splitlines()
        offsets: list[int] = []
        cursor = 0
        for line in lines:
            offsets.append(cursor)
            cursor += len(line.encode("utf-8")) + 1
        positions = [index for index, line in enumerate(lines) if line.strip()]
        records: list[dict[str, Any]] = []
        for position, index in enumerate(positions):
            line = lines[index]
            if "\x00" in line:
                raise _splice_error(
                    self.path, index + 1, offsets[index], line.encode("utf-8")
                )
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                # A crash mid-``os.write`` can leave one torn line at the end.
                # Skipping only a trailing partial line keeps every complete
                # record while a future accept still parses the log; a torn
                # line anywhere else is real corruption and is raised.
                if position == len(positions) - 1:
                    continue
                raise
            if not _is_record(value):
                raise _record_error(self.path, index + 1, offsets[index], value)
            records.append(value)
        return records

    def accepted_nonces(self) -> set[str]:
        return {
            record["detail"]
            for record in self.events()
            if record["event"] == "accepted" and isinstance(record.get("detail"), str)
        }
