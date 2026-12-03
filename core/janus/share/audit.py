"""Append-only JSONL audit log for the share gate (#22).

One compact, key-sorted line per event, opened with ``O_APPEND`` and fsynced per
write: a crash loses nothing that was already acknowledged. The same file is the
replay store — the ``accepted`` lines carry the bundle nonce, so :func:`accept`
can refuse a verbatim replay without a second database.

Because the log *is* the replay store, "read the accepted nonces, then append"
has to be one critical section: :meth:`AuditLog.exclusive` takes an exclusive
``flock`` on ``<log>.lock`` so two processes (or two threads, which ``flock``
also serialises because every call opens its own descriptor) cannot both see a
nonce as absent and both record it.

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

__all__ = ["AuditLog"]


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
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            os.write(descriptor, (line + "\n").encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if created:
            _fsync_dir(self.path.parent)
        return record

    def events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        text = self.path.read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if line.strip()]
        records: list[dict[str, Any]] = []
        for index, line in enumerate(lines):
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                # A crash mid-``os.write`` can leave one torn line at the end.
                # Skipping only a trailing partial line keeps every complete
                # record while a future accept still parses the log; a torn
                # line anywhere else is real corruption and is raised.
                if index == len(lines) - 1:
                    continue
                raise
        return records

    def accepted_nonces(self) -> set[str]:
        return {
            record["detail"]
            for record in self.events()
            if record["event"] == "accepted" and isinstance(record.get("detail"), str)
        }
