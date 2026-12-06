"""The three case studies must actually run, offline, and print the same bytes (#61, AC3).

Each script is executed as a subprocess with the interpreter running the suite —
the same way a reader runs ``uv run python examples/case_study_*.py`` — and the
test asserts exit code 0, the case's fingerprint line, and byte-identical stdout
on a second run. A script that starts depending on the clock, the network or an
environment variable fails here, not in a reader's hands.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples"

#: The lines that carry data, not the sentences that cannot change. Entity and
#: forecast ids are uuid4, so the brief body itself is not byte-stable; the brief
#: case therefore prints whether the after-``as_of`` row reached the artifact,
#: a boolean computed from the written JSON rather than a sentence about it.
#:
#: ``lines`` moved 166 -> 173 with #495: the six served observations and the
#: calibration sub-document each carry one ``provenance`` line now. The count is
#: still a constant, which is what this assertion is for.
CASES = {
    "case_study_brief.py": (
        "Janus case study: brief",
        "as_of=2026-01-05T00:00:00+00:00",
        "entity=ACME observations=6 theses=1 forecasts=1",
        "brief-ACME.json lines=173",
        "post_as_of_row_present=false",
    ),
    "case_study_forecast.py": (
        "Janus case study: forecast and settlement",
        "as_of=2026-01-05T00:00:00+00:00",
        "settled=true score=1.0 settled_rows=1",
    ),
    "case_study_calibration.py": (
        "Janus case study: calibration",
        "as_of=2026-01-05T00:00:00+00:00",
        "settled=6 up_calls=4",
        "brier=0.1175 ece=0.3333",
    ),
}


def run(name: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(EXAMPLES / name)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_each_case_runs_offline_and_names_its_fingerprint() -> None:
    for name, fingerprints in CASES.items():
        result = run(name)
        assert result.returncode == 0, f"{name}: {result.stderr or result.stdout}"
        for fingerprint in fingerprints:
            assert fingerprint in result.stdout, f"{name} is missing {fingerprint!r}"


def test_each_case_is_byte_identical_on_a_second_run() -> None:
    for name in CASES:
        first = run(name)
        second = run(name)
        assert first.returncode == 0, first.stderr
        assert first.stdout == second.stdout, f"{name} is not deterministic"


def test_the_cases_do_not_read_the_environment() -> None:
    """A case that needs an API key would fail with an empty environment."""

    for name in CASES:
        result = subprocess.run(
            [sys.executable, str(EXAMPLES / name)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env={},
        )
        assert result.returncode == 0, f"{name} needs the environment: {result.stderr}"


def test_examples_doc_names_the_sample_and_the_limits() -> None:
    doc = (REPO_ROOT / "docs" / "EXAMPLES.md").read_text(encoding="utf-8")
    for name in ("case_study_brief.py", "case_study_forecast.py", "case_study_calibration.py"):
        assert name in doc, name
    assert "not investment advice" in doc
    assert "synthetic" in doc.lower()
