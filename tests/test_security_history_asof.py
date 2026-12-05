"""`janus security history --as-of`: which row did this symbol have then (#521).

The window is half-open like `universe members`: a row starting exactly at the
cut is in, one ending exactly at it is out. Two different empties stay
distinguishable: a symbol never seen is an error, a symbol with no row valid at
the cut is a successful empty view.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from janus.cli import app
from janus.memory.security_master import Security, SecurityMaster
from janus.memory.store import JanusStore

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter
    splits ``--as-of`` into three styled spans, so a raw substring test fails on
    output that is correct."""

    return _ANSI.sub("", text)

runner = CliRunner()
T = datetime(2026, 1, 10, tzinfo=timezone.utc)


def _seed(db: Path) -> None:
    """Three rows around the cut plus the two boundary rows."""

    graph = SecurityMaster(JanusStore(str(db)))
    graph.add_security(
        Security(
            id="early",
            entity_id="EARLY",
            symbol="XYZ",
            valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
            valid_to=T,  # ending exactly at the cut: out
        )
    )
    graph.add_security(
        Security(
            id="over",
            entity_id="OVER",
            symbol="XYZ",
            valid_from=datetime(2026, 1, 5, tzinfo=timezone.utc),
            valid_to=datetime(2026, 1, 15, tzinfo=timezone.utc),
        )
    )
    graph.add_security(
        Security(
            id="starts",
            entity_id="STARTS",
            symbol="XYZ",
            valid_from=T,  # starting exactly at the cut: in
        )
    )
    graph.add_security(
        Security(
            id="late",
            entity_id="LATE",
            symbol="XYZ",
            valid_from=datetime(2026, 1, 20, tzinfo=timezone.utc),
        )
    )


def _invoke(db: Path, *extra: str):
    return runner.invoke(
        app, ["security", "history", "XYZ", "--db", str(db), *extra]
    )


def test_the_window_is_half_open_at_both_edges(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    graph = SecurityMaster(JanusStore(str(db)))
    rows = graph.history("XYZ", as_of=T)

    # `early` ends at the cut -> out; `starts` begins at it -> in.
    assert [row.id for row in rows] == ["over", "starts"]


def test_the_text_view_names_the_cut_and_json_stays_a_bare_array(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    text = _invoke(db, "--as-of", T.isoformat())
    assert text.exit_code == 0, text.output
    lines = text.stdout.strip().splitlines()
    assert lines[-1] == "as_of=2026-01-10T00:00:00Z"
    assert any("over" in line for line in lines[:-1])
    assert any("starts" in line for line in lines[:-1])
    assert not any("early" in line for line in lines[:-1])

    payload = _invoke(db, "--as-of", T.isoformat(), "--json")
    assert payload.exit_code == 0, payload.output
    rows = json.loads(payload.stdout)
    assert isinstance(rows, list)
    assert [row["id"] for row in rows] == ["over", "starts"]
    # The array is the same row shape the unbounded view already emitted.
    expected = [
        row.to_dict()
        for row in SecurityMaster(JanusStore(str(db))).history("XYZ", as_of=T)
    ]
    assert rows == expected


def test_a_symbol_with_no_row_at_the_cut_is_a_successful_empty(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    result = _invoke(db, "--as-of", "2025-12-01T00:00:00Z")

    assert result.exit_code == 0, result.output
    assert (
        "no security rows valid at 2025-12-01T00:00:00Z for XYZ"
        in result.stdout
    )

    as_json = _invoke(db, "--as-of", "2025-12-01T00:00:00Z", "--json")
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.stdout) == []
    assert "no security rows valid at 2025-12-01T00:00:00Z for XYZ" in _plain(as_json.stderr)


def test_an_unknown_symbol_is_still_an_error(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    result = runner.invoke(
        app, ["security", "history", "NOPE", "--db", str(db), "--json"]
    )

    assert result.exit_code == 1
    assert "security not found: NOPE" in _plain(result.stderr)


def test_without_the_flag_the_rows_are_todays_and_only_the_echo_is_new(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    result = _invoke(db)

    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert lines[-1].startswith("as_of=")
    body = lines[:-1]
    assert len(body) == 4
    assert [line.split()[0] for line in body] == ["early", "over", "starts", "late"]


def test_the_history_is_deterministic_and_rejects_naive_stamps(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(db)

    first = _invoke(db, "--as-of", T.isoformat(), "--json")
    second = _invoke(db, "--as-of", T.isoformat(), "--json")
    assert first.stdout == second.stdout

    naive = _invoke(db, "--as-of", "2026-01-10T00:00:00")
    assert naive.exit_code == 2
    assert "--as-of" in _plain(naive.stderr), repr(naive.stderr)
