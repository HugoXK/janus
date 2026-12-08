"""``janus metrics``: the in-process snapshot gets a shell read path (#670).

The counters, latency samples and SLO arithmetic already have read paths inside
the process. These tests pin the CLI shape: one snapshot line per key, a stable
JSON object, an empty snapshot that is not an error, and a read that does not
clear what it read.
"""

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from janus import metrics
from janus.cli import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _clean_metrics() -> None:
    metrics.reset()
    yield
    metrics.reset()


def _invoke(*args: str):
    return runner.invoke(app, ["metrics", *args])


def _plain(text: str) -> str:
    """Drop ANSI styling and hard-wrap whitespace from a terminal capture.

    CI forces colour, so Rich splits a highlighted ``--nope`` into ``-`` and
    ``-nope`` with reset codes between them, and a narrow terminal can wrap the
    panel content. Neither changes what the operator sees; both break a literal
    substring assertion (#670).
    """

    return re.sub(r"\s+", "", re.sub(r"\x1b\[[0-9;]*m", "", text))


def test_text_reads_the_snapshot_one_key_per_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(metrics.METRICS_ENV, "1")
    metrics.increment(metrics.ERRORS, stage="demo", kind="boom")
    metrics.observe_latency(4.5, stage="demo")
    result = _invoke()
    assert result.exit_code == 0, result.output
    snapshot = metrics.snapshot()
    lines = result.stdout.splitlines()
    assert [line.rsplit(" ", 1)[0] for line in lines] == list(snapshot)
    assert [float(line.rsplit(" ", 1)[1]) for line in lines] == list(snapshot.values())


def test_json_is_a_stable_sorted_object(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(metrics.METRICS_ENV, "1")
    metrics.increment(metrics.ERRORS, stage="demo", kind="boom")
    first = _invoke("--json")
    second = _invoke("--json")
    assert first.exit_code == second.exit_code == 0
    assert first.stdout == second.stdout
    assert first.stdout.endswith("\n") and not first.stdout.endswith("\n\n")
    assert json.loads(first.stdout) == metrics.snapshot()


def test_an_empty_snapshot_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(metrics.METRICS_ENV, raising=False)
    text = _invoke()
    assert text.exit_code == 0
    assert text.stdout == ""
    assert text.stderr == ""
    as_json = _invoke("--json")
    assert as_json.exit_code == 0
    assert as_json.stdout == "{}\n"
    assert as_json.stderr == ""


def test_reading_does_not_reset_the_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(metrics.METRICS_ENV, "1")
    metrics.increment(metrics.ERRORS, stage="demo", kind="boom")
    assert _invoke().stdout == _invoke().stdout
    assert metrics.snapshot()


def test_unknown_option_and_extra_argument_are_rejected() -> None:
    unknown = _invoke("--nope")
    assert unknown.exit_code == 2
    assert "--nope" in _plain(unknown.output)
    extra = _invoke("extra")
    assert extra.exit_code == 2
    assert "extra" in _plain(extra.output)
