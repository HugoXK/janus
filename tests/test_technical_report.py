"""The technical report's numbers must come from the script (#63, AC3).

``scripts/reproduce_report.py --check`` regenerates the JSON and compares it with
the block in ``docs/TECHNICAL-REPORT.md``. Editing one digit in that block, or
changing a baseline without regenerating, turns the first test below red —
reproduce by hand with ``uv run python scripts/reproduce_report.py --check``.

The card names ``tests/test_report.py``; that file already tests the review
report (``build_research_report``), so this gate lives beside it as
``tests/test_technical_report.py`` rather than overwriting unrelated coverage.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "reproduce_report.py"
REPORT = REPO_ROOT / "docs" / "TECHNICAL-REPORT.md"
BEGIN = "<!-- BEGIN GENERATED: report-numbers -->"
END = "<!-- END GENERATED: report-numbers -->"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("reproduce_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def generated_block() -> dict[str, object]:
    text = REPORT.read_text(encoding="utf-8")
    start = text.index(BEGIN) + len(BEGIN)
    stop = text.index(END)
    body = text[start:stop].strip()
    assert body.startswith("```json"), body[:40]
    return json.loads(body.removeprefix("```json").removesuffix("```").strip())


def test_the_report_block_matches_a_fresh_run() -> None:
    result = run_script("--check")
    assert result.returncode == 0, result.stderr or result.stdout


def test_the_report_and_the_script_have_the_same_shape() -> None:
    generated = run_script()
    assert generated.returncode == 0, generated.stderr
    from_script = json.loads(generated.stdout)
    from_report = generated_block()

    assert set(from_report) == set(from_script)
    assert set(from_report["beliefbench"]) == set(from_script["beliefbench"])
    assert set(from_report["calibration"]) == set(from_script["calibration"])
    assert from_report["beliefbench"]["pack_id"] == from_script["beliefbench"]["pack_id"]
    assert set(from_report["beliefbench"]["baselines"]) == set(
        from_script["beliefbench"]["baselines"]
    )


def test_the_script_is_deterministic() -> None:
    first = run_script()
    second = run_script()
    assert first.returncode == 0, first.stderr
    assert first.stdout == second.stdout


def test_a_hand_edited_number_fails_the_check(tmp_path: Path) -> None:
    module = load_script()
    block = generated_block()
    calibration = block["calibration"]
    assert isinstance(calibration, dict)
    original = float(calibration["brier"])
    calibration["brier"] = round(original + 0.01, 6)
    replacement = "```json\n" + json.dumps(block, indent=2, sort_keys=True) + "\n```"
    text = REPORT.read_text(encoding="utf-8")
    start = text.index(BEGIN) + len(BEGIN)
    stop = text.index(END)
    tampered = text[:start] + replacement + text[stop:]
    assert tampered != text, "the derived tamper must differ from the committed block"
    report = tmp_path / "TECHNICAL-REPORT.md"
    report.write_text(tampered, encoding="utf-8")

    module.REPORT = report
    assert module.main(["--check"]) == 1


def test_bad_input_on_the_default_path_is_a_named_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load_script()
    missing = tmp_path / "absent.json"
    monkeypatch.setattr(module, "PACK", missing)
    assert module.main([]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "could not read the pack" in captured.err
    assert "Traceback" not in captured.err


def test_the_report_states_its_limits() -> None:
    text = REPORT.read_text(encoding="utf-8")
    assert "## Limitations" in text
    assert "not investment advice" in text
    assert "Synthetic and committed samples only" in text
    assert "No transaction costs" in text
