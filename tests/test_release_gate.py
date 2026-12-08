"""The release tag gate (#689).

``release.yml`` used to publish a tag without reading the ``tests-ok`` check
that the same tag push starts. These tests pin the three refusals (missing,
unfinished, failed), the success path, and the workflow shape that calls the
gate before the publish chain.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.release_gate import CHECK_NAME, main, refusal

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40


def _run(status: str, conclusion: str | None = None) -> dict:
    return {
        "name": CHECK_NAME,
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-12-08T00:00:00Z",
        "completed_at": "2026-12-08T00:01:00Z" if status == "completed" else None,
    }


def test_a_missing_run_is_refused_by_name() -> None:
    reason = refusal([{"name": "lint", "status": "completed", "conclusion": "success"}])
    assert reason is not None
    assert CHECK_NAME in reason
    assert "no check run" in reason


def test_a_queued_run_is_refused_with_its_state() -> None:
    reason = refusal([_run("queued")])
    assert reason is not None
    assert CHECK_NAME in reason
    assert "queued" in reason


def test_a_failed_run_is_refused_with_its_conclusion() -> None:
    reason = refusal([_run("completed", "failure")])
    assert reason is not None
    assert CHECK_NAME in reason
    assert "failure" in reason


def test_a_green_run_passes() -> None:
    assert refusal([_run("completed", "success")]) is None


def _main(monkeypatch: pytest.MonkeyPatch, runs: list[dict]) -> int:
    monkeypatch.setenv("GH_TOKEN", "token")
    return main(
        ["--repo", "HugoXK/janus", "--head", HEAD],
        fetch=lambda repo, head, token: runs,
    )


def test_main_fails_and_names_the_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(monkeypatch, [_run("completed", "failure")]) == 1
    assert CHECK_NAME in capsys.readouterr().err


def test_main_passes_on_green(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _main(monkeypatch, [_run("completed", "success")]) == 0


def test_main_refuses_a_short_head(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setenv("GH_TOKEN", "token")
    assert main(["--repo", "HugoXK/janus", "--head", "deadbeef"]) == 2
    assert "40-character" in capsys.readouterr().err


def test_the_workflow_calls_the_gate_before_release() -> None:
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    gate = text.index("  gate:")
    release = text.index("  release:")
    step = text.index("scripts/release_gate.py")
    assert gate < step < release
    assert "checks: read" in text
    assert "actions: write" not in text
