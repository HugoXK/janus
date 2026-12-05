"""`janus model list --as-of`: which artifacts already existed at the cut (#522).

The cut turns the list into a true prefix of the full list, so a rerun can name
the models it could have used without a human comparing timestamps. The cut is
an input, not a payload field: JSON stays a bare array.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter
    splits ``--as-of`` into three styled spans, so a raw substring test fails on
    output that is correct."""

    return _ANSI.sub("", text)

runner = CliRunner()
T = datetime(2026, 2, 1, tzinfo=timezone.utc)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    return tmp_path


def _write(root: Path, artifact_id: str, created_at: str) -> Path:
    """A readable artifact in the shape `save()` writes, at a fixed instant."""

    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "artifact_id": artifact_id,
        "version": "logit-v1",
        "created_at": created_at,
        "features": {"trend": 0.4},
        "features_hash": "f" * 64,
        "data_snapshot": None,
        "code_version": "abc1234",
        "card": {"name": "logistic-direction", "version": "logit-v1"},
        "params": {},
    }
    path = root / f"{artifact_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _models(home: Path) -> Path:
    return home / "models"


def _seed(home: Path) -> None:
    root = _models(home)
    _write(root, "a-before", "2026-01-31T00:00:00+00:00")
    _write(root, "b-exact", "2026-02-01T00:00:00+00:00")
    _write(root, "c-after", "2026-02-02T00:00:00+00:00")


def test_the_cut_is_a_prefix_and_the_boundary_is_inclusive(home: Path) -> None:
    _seed(home)

    result = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [item["artifact_id"] for item in payload] == ["a-before", "b-exact"]


def test_an_offset_stamp_is_compared_by_instant_not_by_text(home: Path) -> None:
    # 19:00-05:00 is the same instant as T, but sorts before "2026-02-01..." as
    # text. The cut must include it (comparison is parsed); its position in the
    # full string-sorted list is a pre-existing storage detail, not this card.
    _write(_models(home), "offset", "2026-01-31T19:00:00-05:00")

    result = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )

    assert result.exit_code == 0, result.output
    assert [item["artifact_id"] for item in json.loads(result.stdout)] == ["offset"]


def test_the_cut_view_is_deterministic(home: Path) -> None:
    _seed(home)

    first = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )
    second = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )

    assert first.exit_code == 0, first.output
    assert first.stdout == second.stdout


def test_a_corrupt_artifact_is_reported_only_if_it_already_existed(home: Path) -> None:
    _seed(home)
    before = _models(home) / "broken-before.json"
    before.write_text("{not json", encoding="utf-8")
    os.utime(before, (T.timestamp() - 3600, T.timestamp() - 3600))
    after = _models(home) / "broken-after.json"
    after.write_text("{not json", encoding="utf-8")
    os.utime(after, (T.timestamp() + 3600, T.timestamp() + 3600))

    result = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )

    # A file written after the cut is not part of that view, so naming it would
    # make the view look larger than it was; one already on disk still fails it.
    assert result.exit_code == 1
    assert f"artifact corrupt: {before}" in result.stderr
    assert f"artifact corrupt: {after}" not in result.stderr
    payload = json.loads(result.stdout)
    assert [item["artifact_id"] for item in payload] == ["a-before", "b-exact"]


def test_a_corrupt_artifact_written_after_the_cut_does_not_fail_the_view(
    home: Path,
) -> None:
    _seed(home)
    after = _models(home) / "broken-after.json"
    after.write_text("{not json", encoding="utf-8")
    os.utime(after, (T.timestamp() + 3600, T.timestamp() + 3600))

    result = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )

    assert result.exit_code == 0, result.output
    assert result.stderr.strip() == ""


def test_an_unorderable_created_at_is_corrupt_not_filtered_out(home: Path) -> None:
    _seed(home)
    root = _models(home)
    missing = _write(root, "e-missing", "2026-01-01T00:00:00+00:00")
    missing_payload = json.loads(missing.read_text(encoding="utf-8"))
    del missing_payload["created_at"]
    missing.write_text(json.dumps(missing_payload), encoding="utf-8")
    broken = _write(root, "f-unparsable", "not-a-time")
    # Both files were on disk before the cut, so the cut cannot hide them: an
    # unusable stamp is corrupt, not "outside the window" (#522 AC4).
    for path in (missing, broken):
        os.utime(path, (T.timestamp() - 3600, T.timestamp() - 3600))

    result = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )

    assert result.exit_code == 1
    assert f"artifact corrupt: {missing}" in result.stderr
    assert f"artifact corrupt: {broken}" in result.stderr


def test_the_text_view_names_the_cut_and_json_stays_a_bare_array(home: Path) -> None:
    _seed(home)

    text = runner.invoke(app, ["model", "list", "--as-of", T.isoformat()])
    assert text.exit_code == 0, text.output
    lines = text.stdout.strip().splitlines()
    assert lines[-1] == "as_of=2026-02-01T00:00:00Z"
    assert len(lines) == 3  # two artifacts plus the echo

    payload = runner.invoke(
        app, ["model", "list", "--as-of", T.isoformat(), "--json"]
    )
    assert payload.exit_code == 0, payload.output
    assert isinstance(json.loads(payload.stdout), list)


def test_without_the_flag_the_list_is_todays_and_the_echo_is_the_read_clock(
    home: Path,
) -> None:
    _seed(home)

    result = runner.invoke(app, ["model", "list", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [item["artifact_id"] for item in payload] == [
        "a-before",
        "b-exact",
        "c-after",
    ]

    text = runner.invoke(app, ["model", "list"])
    assert text.exit_code == 0, text.output
    assert text.stdout.strip().splitlines()[-1].startswith("as_of=")


def test_a_calendar_impossible_stamp_is_a_usage_error(home: Path) -> None:
    _seed(home)

    result = runner.invoke(
        app, ["model", "list", "--as-of", "2026-02-30T00:00:00Z", "--json"]
    )

    assert result.exit_code == 2
    assert "--as-of" in _plain(result.stderr), repr(result.stderr)
