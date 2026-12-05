"""`janus audit verify --as-of`: a verdict about a prefix, not about now (#523).

An auditor asks "was the chain good as of that day", because the rows appended
after it may be exactly the disputed ones. The report must also name the
prefix's head, not the global one, or the count and the head disagree.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from typer.testing import CliRunner

from janus.cli import app
from janus.memory.audit import AuditChain
from janus.memory.store import JanusStore

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter
    splits ``--as-of`` into three styled spans, so a raw substring test fails on
    output that is correct."""

    return _ANSI.sub("", text)

runner = CliRunner()
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _chain(db: Path, minutes: int = 3) -> None:
    store = JanusStore(str(db))
    chain = AuditChain(store)
    for minute in range(minutes):
        chain.append(
            "override",
            f"p-{minute}",
            {"reason": "manual", "minute": minute},
            recorded_at=T0 + timedelta(minutes=minute),
        )
    store.close()


def _invoke(db: Path, *extra: str):
    return runner.invoke(app, ["audit", "verify", "--db", str(db), *extra])


def _drop_guard(db: Path) -> None:
    store = JanusStore(str(db))
    store.connection.execute("DROP TRIGGER audit_entry_no_update")
    store.connection.execute("DROP TRIGGER audit_entry_no_delete")
    store.connection.commit()
    store.close()


def _tamper(db: Path, seq: int) -> None:
    store = JanusStore(str(db))
    store.connection.execute(
        "UPDATE audit_entry SET payload = ? WHERE seq = ?",
        ('{"reason":"tampered"}', seq),
    )
    store.connection.commit()
    store.close()


def test_the_prefix_after_a_later_tamper_still_verifies(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    _drop_guard(db)
    _tamper(db, 3)  # entry three was recorded after the cut

    cut = _invoke(db, "--as-of", (T0 + timedelta(minutes=1)).isoformat(), "--json")
    assert cut.exit_code == 0, cut.output

    now = _invoke(db, "--json")
    assert now.exit_code == 1
    assert "audit chain INVALID" in _plain(now.stderr)


def test_a_tamper_before_the_cut_still_fails(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    _drop_guard(db)
    _tamper(db, 1)

    result = _invoke(db, "--as-of", (T0 + timedelta(minutes=1)).isoformat())

    assert result.exit_code == 1
    assert "audit chain INVALID" in _plain(result.stderr)


def test_the_reported_head_and_count_are_the_prefix_s(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db, minutes=4)
    store = JanusStore(str(db))
    prefix = AuditChain(store).entries(as_of=T0 + timedelta(minutes=1))
    store.close()

    result = _invoke(db, "--as-of", (T0 + timedelta(minutes=1)).isoformat(), "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "ok"
    assert payload["count"] == len(prefix) == 2
    assert payload["head_seq"] == prefix[-1].seq
    assert payload["head_hash"] == prefix[-1].entry_hash
    # The global head has two more entries; the prefix head is not it.
    assert payload["head_seq"] != 4


def test_the_stronger_modes_are_refused_with_a_reason(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    cut = (T0 + timedelta(minutes=1)).isoformat()

    complete = _invoke(db, "--as-of", cut, "--require-complete")
    assert complete.exit_code == 2
    assert "--as-of" in _plain(complete.stderr), repr(complete.stderr)
    assert "--require-complete" in _plain(complete.stderr), repr(complete.stderr)

    checkpoint = _invoke(
        db, "--as-of", cut, "--checkpoint", str(tmp_path / "checkpoint.json")
    )
    assert checkpoint.exit_code == 2
    assert "--as-of" in _plain(checkpoint.stderr), repr(checkpoint.stderr)
    assert "--checkpoint" in _plain(checkpoint.stderr), repr(checkpoint.stderr)


def test_the_text_view_names_the_cut_and_the_default_is_unchanged(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    _chain(db)

    result = _invoke(db, "--as-of", (T0 + timedelta(minutes=1)).isoformat())
    assert result.exit_code == 0, result.output
    assert "audit chain OK: 2 entries as of 2026-01-01T00:01:00Z, head " in result.stdout

    default = _invoke(db)
    assert default.exit_code == 0, default.output
    assert default.stdout.strip() == (
        "audit chain OK: 3 entries, "
        f"head {AuditChain(JanusStore(str(db))).head().head_hash[:12]}"
    )


def test_the_prefix_view_is_deterministic_and_rejects_naive_stamps(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    cut = (T0 + timedelta(minutes=1)).isoformat()

    first = _invoke(db, "--as-of", cut, "--json")
    second = _invoke(db, "--as-of", cut, "--json")
    assert first.exit_code == 0, first.output
    assert first.stdout == second.stdout

    naive = _invoke(db, "--as-of", "2026-01-01T00:01:00")
    assert naive.exit_code == 2
    assert "--as-of" in _plain(naive.stderr), repr(naive.stderr)
