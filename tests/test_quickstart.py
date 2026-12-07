from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs" / "quickstart.md"
GOLDEN = (ROOT / "tests" / "golden" / "demo.txt").read_text(encoding="utf-8")
DEMO_AS_OF = GOLDEN.splitlines()[2].split(":", 1)[1].strip()

BLOCK = re.compile(r"^```bash[ \t]*\n(.*?)^```[ \t]*$", re.DOTALL | re.MULTILINE)


class QuickstartError(AssertionError):
    """A fenced quickstart block did not run."""


def _blocks(page: Path) -> list[str]:
    blocks = [
        block.strip("\n")
        for block in BLOCK.findall(page.read_text(encoding="utf-8"))
        if block.strip()
    ]
    assert blocks, f"{page.name} has no fenced bash block"
    return blocks


def _environment(workdir: Path) -> dict[str, str]:
    """A scratch JANUS_HOME, and `janus` even when the console script is absent."""

    home = workdir / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items() if key != "JANUS_HOME"}
    env["JANUS_HOME"] = str(home)
    if shutil.which("janus") is None:
        bin_dir = workdir / "bin"
        bin_dir.mkdir(exist_ok=True)
        shim = bin_dir / "janus"
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -m janus "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["PYTHONPATH"] = os.pathsep.join(
            [str(ROOT / "core"), env.get("PYTHONPATH", "")]
        ).rstrip(os.pathsep)
    return env


def _run(page: Path, workdir: Path) -> list[str]:
    """Run the page's fenced blocks in order, all in one scratch directory."""

    env = _environment(workdir)
    outputs: list[str] = []
    for block in _blocks(page):
        first = block.splitlines()[0]
        completed = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", block],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if completed.returncode != 0:
            raise QuickstartError(
                f"block starting with {first!r} exited "
                f"{completed.returncode}\nstdout:\n{completed.stdout}"
                f"\nstderr:\n{completed.stderr}"
            )
        outputs.append(completed.stdout)
    return outputs


def test_quickstart(tmp_path: Path) -> None:
    outputs = _run(PAGE, tmp_path)

    demo = next(output for output in outputs if output.startswith("Janus demo"))
    assert demo.splitlines()[:3] == GOLDEN.splitlines()[:3]
    # The commands ran in the scratch home, not in the caller's ~/.janus.
    assert (tmp_path / "home" / "janus.db").exists()


def test_quickstart_numbers_carry_as_of_visible(tmp_path: Path) -> None:
    outputs = _run(PAGE, tmp_path)

    demo_lines = next(
        output for output in outputs if output.startswith("Janus demo")
    ).splitlines()
    cut = next(
        index for index, line in enumerate(demo_lines) if line.startswith("as_of:")
    )
    assert DEMO_AS_OF in demo_lines[cut]
    for index, line in enumerate(demo_lines):
        if index != cut and re.search(r"\d", line):
            assert index > cut, f"a number is printed before the cut: {line!r}"

    query = next(output for output in outputs if "observation(s)" in output)
    assert f"as of {DEMO_AS_OF}" in query

    brief = json.loads(next(output for output in outputs if output.lstrip().startswith("{")))
    assert brief["as_of"] == DEMO_AS_OF


def test_quickstart_broken_command_fails(tmp_path: Path) -> None:
    scratch = tmp_path / "quickstart.md"
    scratch.write_text(
        PAGE.read_text(encoding="utf-8").replace(
            "janus demo", "janus not-a-command", 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(QuickstartError, match="janus not-a-command"):
        _run(scratch, tmp_path)
