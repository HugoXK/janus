"""Append-only JSONL audit log for the share gate (#22).

One compact, key-sorted line per event, opened with ``O_APPEND`` and fsynced per
write: a crash loses nothing that was already acknowledged. The same file is the
replay store — the ``accepted`` lines carry the bundle nonce, so :func:`accept`
can refuse a verbatim replay without a second database.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from ..memory.models import utcnow

__all__ = ["AuditLog"]


class AuditLog:
    """Append-only event log: ``{at, event, request_id, actor, detail}``."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        try:
            os.write(descriptor, (line + "\n").encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return record

    def events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        text = self.path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def accepted_nonces(self) -> set[str]:
        return {
            record["detail"]
            for record in self.events()
            if record["event"] == "accepted" and isinstance(record.get("detail"), str)
        }
