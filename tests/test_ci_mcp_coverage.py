"""A skipped mcp test is not green (#559 item 6).

`tests/test_mcp_*.py` gate their fixture on ``pytest.importorskip("mcp")``; the
default job has no extra, so they pass without running. The ``mcp`` job is the
only place they all execute (the v2-only files cannot run under ``mcp<2``). This
pins that every gated file is listed there, that the extra is installed, and that
version skips are asserted against a documented baseline.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
TESTS = ROOT / "tests"
GATED_MARKERS = ('importorskip("mcp")', "importorskip('mcp')")
TEST_FILE = re.compile(r"tests/test_[A-Za-z0-9_]+\.py")


def _load_baseline():
    spec = importlib.util.spec_from_file_location(
        "mcp_skip_baseline", ROOT / "scripts" / "mcp_skip_baseline.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_baseline = _load_baseline()


def gated_tests(tests_dir: Path = TESTS) -> set[str]:
    return {
        f"tests/{path.name}"
        for path in sorted(tests_dir.glob("test_mcp_*.py"))
        if any(marker in path.read_text(encoding="utf-8") for marker in GATED_MARKERS)
    }


def job_block(workflow: str, job: str) -> str:
    """One top-level job from ``ci.yml``, without its siblings."""

    match = re.compile(rf"^  {re.escape(job)}:\s*$", re.MULTILINE).search(workflow)
    assert match, f"ci.yml has no job named {job!r}"
    rest = workflow[match.end() :]
    sibling = re.compile(r"^  [A-Za-z0-9_-]+:\s*$", re.MULTILINE).search(rest)
    return rest[: sibling.start()] if sibling else rest


def missing_gated(block: str, gated: set[str] | None = None) -> set[str]:
    return (gated if gated is not None else gated_tests()) - set(
        TEST_FILE.findall(block)
    )


def test_every_gated_file_runs_in_the_mcp_job() -> None:
    """The v2-only files need the v2 SDK, so `mcp` is the job that must list all."""

    gated = gated_tests()
    assert gated, "no mcp-gated test files found; the marker moved"
    block = job_block(CI.read_text(encoding="utf-8"), "mcp")
    assert missing_gated(block, gated) == set()


def test_the_mcp_job_installs_the_extra() -> None:
    block = job_block(CI.read_text(encoding="utf-8"), "mcp")
    assert "--extra mcp" in block


def test_the_skip_baseline_is_asserted_in_ci() -> None:
    block = job_block(CI.read_text(encoding="utf-8"), "mcp")
    assert "scripts/mcp_skip_baseline.py" in block
    assert re.search(r"--baseline\s+\d+", block), block


def test_the_coverage_check_notices_a_dropped_file() -> None:
    """The negative control: removing a file from the job must fail the check."""

    gated = gated_tests()
    victim = sorted(gated)[0]
    block = job_block(CI.read_text(encoding="utf-8"), "mcp")
    assert victim in missing_gated(block.replace(victim, "tests/not_this_one.py"))


def _log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "pytest.log"
    path.write_text(text, encoding="utf-8")
    return path


def test_skip_baseline_passes_at_or_below_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = _log(tmp_path, "176 passed, 5 skipped in 27.95s\n")
    assert _baseline.main([str(log), "--baseline", "5"]) == 0
    assert "5 (documented baseline 5)" in capsys.readouterr().out


def test_skip_baseline_refuses_growth(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = _log(tmp_path, "170 passed, 11 skipped in 27.95s\n")
    assert _baseline.main([str(log), "--baseline", "5"]) == 1
    assert "mcp skips grew" in capsys.readouterr().err


def test_skip_baseline_refuses_a_run_without_a_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = _log(tmp_path, "collected 176 items\n...\nKeyboardInterrupt\n")
    assert _baseline.main([str(log), "--baseline", "5"]) == 1
    assert "did not run to completion" in capsys.readouterr().err


def test_skip_baseline_reads_a_clean_run_as_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A complete run with no skips is zero, not an incomplete run (#559)."""

    log = _log(tmp_path, "176 passed in 22.74s\n")
    assert _baseline.skipped_count(log.read_text(encoding="utf-8")) == 0
    assert _baseline.main([str(log), "--baseline", "5"]) == 0
    assert "0 (documented baseline 5)" in capsys.readouterr().out


def test_the_skip_surface_is_floored_at_t2() -> None:
    """Weakening the checker or this test must not merge as T1 (#409)."""

    scripts = str(ROOT / ".github" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    spec = importlib.util.spec_from_file_location(
        "merge_gate_for_floor", ROOT / ".github" / "scripts" / "merge_gate.py"
    )
    assert spec and spec.loader
    merge_gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(merge_gate)
    for path in ("scripts/mcp_skip_baseline.py", "tests/test_ci_mcp_coverage.py"):
        assert merge_gate.path_floor([path]) == (2, path)
