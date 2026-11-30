from __future__ import annotations

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from janus.cli import app

AS_OF = "2026-03-03T00:00:00+00:00"


def _text(result) -> str:
    """Whatever the runner captured, stdout and stderr alike."""

    captured = result.output
    stderr = getattr(result, "stderr", None)
    return captured + (stderr or "")


def _assert_no_store(path) -> None:
    for suffix in ("", "-journal", "-wal"):
        assert not path.with_name(path.name + suffix).exists(), (
            f"the store was opened before validation: {path.name}{suffix} exists"
        )


@pytest.mark.parametrize(
    "args",
    [
        ["show", "ACME", "--as-of", AS_OF],
        ["revision", "ACME", "--as-of", AS_OF, "--metric", "eps", "--period", "2026Q1"],
        [
            "surprise",
            "ACME",
            "--as-of",
            AS_OF,
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--actual",
            "1.45",
        ],
    ],
)
def test_consensus_mode_fails_fast_before_opening_the_store(tmp_path, args) -> None:
    db = tmp_path / "never-created.sqlite"
    result = CliRunner().invoke(
        app, ["consensus", *args, "--mode", "bogus", "--db", str(db)]
    )

    assert result.exit_code == 2, _text(result)
    output = _text(result)
    assert "mode must be 'published' or 'observed'" in output
    _assert_no_store(db)


@pytest.mark.parametrize(
    "args",
    [
        ["show", "ACME"],
        ["revision", "ACME", "--metric", "eps", "--period", "2026Q1"],
        [
            "surprise",
            "ACME",
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--actual",
            "1.45",
        ],
    ],
)
def test_consensus_bad_as_of_fails_fast_before_opening_the_store(tmp_path, args) -> None:
    # This path was already correct; the test pins it so a refactor that moves
    # the store open into the call cannot regress it.
    db = tmp_path / "never-created.sqlite"
    result = CliRunner().invoke(
        app, ["consensus", *args, "--as-of", "not-a-timestamp", "--db", str(db)]
    )

    assert result.exit_code == 2, _text(result)
    _assert_no_store(db)


def test_consensus_import_missing_snapshot_is_a_named_error(tmp_path) -> None:
    missing = tmp_path / "absent.json"
    result = CliRunner().invoke(
        app, ["consensus", "import", str(missing), "--db", str(tmp_path / "db.sqlite")]
    )

    output = _text(result)
    assert result.exit_code == 1, output
    assert "error [consensus]: cannot read" in output
    assert "Traceback" not in output


def _fake_revision(**overrides):
    base = dict(
        direction="up",
        previous=1.2,
        current=1.25,
        change=0.05,
        change_pct=1.2999999999999998,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_revision_renders_pct_with_six_significant_digits(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("janus.cli.revision", lambda *a, **k: _fake_revision())
    result = CliRunner().invoke(
        app,
        [
            "consensus",
            "revision",
            "ACME",
            "--as-of",
            AS_OF,
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--db",
            str(tmp_path / "db.sqlite"),
        ],
    )

    assert result.exit_code == 0, _text(result)
    assert (
        "up previous=1.2 current=1.25 change=+0.05 change_pct=1.3" in _text(result)
    ), _text(result)


def test_revision_keeps_a_dash_for_a_missing_pct(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "janus.cli.revision", lambda *a, **k: _fake_revision(change_pct=None)
    )
    result = CliRunner().invoke(
        app,
        [
            "consensus",
            "revision",
            "ACME",
            "--as-of",
            AS_OF,
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--db",
            str(tmp_path / "db.sqlite"),
        ],
    )

    assert result.exit_code == 0, _text(result)
    assert "change_pct=-" in _text(result)


def test_surprise_renders_pct_with_six_significant_digits(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "janus.cli.surprise",
        lambda *a, **k: SimpleNamespace(
            direction="beat",
            actual=1.45,
            estimate=1.3,
            surprise=0.15,
            surprise_pct=1.2999999999999998,
        ),
    )
    result = CliRunner().invoke(
        app,
        [
            "consensus",
            "surprise",
            "ACME",
            "--as-of",
            AS_OF,
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--actual",
            "1.45",
            "--db",
            str(tmp_path / "db.sqlite"),
        ],
    )

    assert result.exit_code == 0, _text(result)
    assert (
        "beat actual=1.45 estimate=1.3 surprise=+0.15 surprise_pct=1.3"
        in _text(result)
    ), _text(result)


def test_internal_value_error_is_not_reported_as_a_usage_error(
    tmp_path, monkeypatch
) -> None:
    def boom(*args, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr("janus.cli.revision", boom)
    result = CliRunner().invoke(
        app,
        [
            "consensus",
            "revision",
            "ACME",
            "--as-of",
            AS_OF,
            "--metric",
            "eps",
            "--period",
            "2026Q1",
            "--db",
            str(tmp_path / "db.sqlite"),
        ],
    )

    output = _text(result)
    assert result.exit_code != 2, output
    assert "Invalid value" not in output
