from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "secret_canary.sh"


def _fake_gitleaks(tmp_path: Path, exit_code: int) -> Path:
    binary = tmp_path / "gitleaks"
    binary.write_text(f"#!/usr/bin/env bash\necho 'fake gitleaks'\nexit {exit_code}\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return tmp_path


def _run(tmp_path: Path, mode: str, exit_code: int) -> subprocess.CompletedProcess:
    bin_dir = _fake_gitleaks(tmp_path, exit_code)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    return subprocess.run(
        ["bash", str(SCRIPT), mode], capture_output=True, text=True, env=env
    )


def test_planted_canary_red_requires_the_scanner_to_flag_it(tmp_path: Path) -> None:
    flagged = _run(tmp_path, "red", 2)
    assert flagged.returncode == 0, flagged.stdout + flagged.stderr
    assert "secret canary red: ok" in flagged.stdout


def test_planted_canary_red_fails_when_the_scanner_is_blind(tmp_path: Path) -> None:
    blind = _run(tmp_path, "red", 0)
    assert blind.returncode == 1
    assert "NOT detected" in blind.stdout


def test_clean_tree_must_stay_green(tmp_path: Path) -> None:
    green = _run(tmp_path, "green", 0)
    assert green.returncode == 0, green.stdout + green.stderr
    assert "secret canary green: ok" in green.stdout


def test_clean_tree_fails_when_the_assertion_is_inverted(tmp_path: Path) -> None:
    inverted = _run(tmp_path, "green", 2)
    assert inverted.returncode == 1
    assert "inverted" in inverted.stdout


def test_unknown_mode_is_a_usage_error(tmp_path: Path) -> None:
    usage = _run(tmp_path, "purple", 0)
    assert usage.returncode == 2


def test_planted_canary_red_rejects_an_unexpected_exit_code(tmp_path: Path) -> None:
    # A crash (rc=1, rc=126) is not detection. Only the configured exit code 2
    # means "leaks found", so any other non-zero fails the canary.
    crashed = _run(tmp_path, "red", 1)
    assert crashed.returncode == 1
    assert "expected 2" in crashed.stdout
