"""The quickstart is executable (#580).

`docs/quickstart.md` is the source of truth: its ```bash blocks are extracted
and run, in order, in a temporary ``JANUS_HOME``, so editing a command on the
page changes what CI runs. The demo header is pinned, and every printed number
must follow an ``as_of`` line in its own block. A network call, a stdin prompt,
or a non-zero exit each fail the run.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUICKSTART = ROOT / "docs" / "quickstart.md"
FENCE = re.compile(r"^```bash[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
AS_OF = re.compile(r"as[ _]of", re.IGNORECASE)
DIGIT = re.compile(r"\d")
GOLDEN_DEMO_HEADER = (
    "Janus demo\n"
    + "=" * 60
    + "\nas_of:                 2026-01-15T00:00:00+00:00\n"
    + "observations visible:  20 (future row excluded)\n"
)


class QuickstartError(AssertionError):
    """A fenced block could not be run, or answered with numbers but no cut."""


def bash_blocks(text: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    for fence in FENCE.findall(text):
        lines = [
            line.strip()
            for line in fence.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        if lines:
            blocks.append(lines)
    return blocks


def _argv(command: str) -> list[str]:
    """Resolve ``janus``/``python`` to this interpreter; other names as written."""

    argv = shlex.split(command, posix=True)
    if not argv:
        raise QuickstartError(f"empty command line: {command!r}")
    if argv[0] == "janus":
        return [sys.executable, "-m", "janus", *argv[1:]]
    if argv[0] in {"python", "python3"}:
        return [sys.executable, *argv[1:]]
    return argv


def run_blocks(
    blocks: list[list[str]], home: Path, *, cwd: Path = ROOT
) -> list[tuple[str, str]]:
    """Run every command; return ``(command, stdout)`` pairs or raise."""

    home.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "JANUS_HOME": str(home)}
    answered: list[tuple[str, str]] = []
    for block in blocks:
        for command in block:
            try:
                result = subprocess.run(
                    _argv(command),
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise QuickstartError(
                    f"quickstart block starting {command!r} could not run: {exc}"
                ) from exc
            if result.returncode != 0:
                raise QuickstartError(
                    f"quickstart block starting {command!r} exited "
                    f"{result.returncode}\n{result.stderr.strip()}"
                )
            answered.append((command, result.stdout))
    return answered


def numbers_without_a_cut(stdout: str) -> list[str]:
    """Lines that print a number before the block has named its ``as_of``."""

    named = False
    offenders: list[str] = []
    for line in stdout.splitlines():
        if AS_OF.search(line):
            named = True
        elif DIGIT.search(line) and not named:
            offenders.append(line)
    return offenders


def test_quickstart(tmp_path: Path) -> None:
    """Every fenced command runs, in order, in a temp ``JANUS_HOME``."""

    blocks = bash_blocks(QUICKSTART.read_text(encoding="utf-8"))
    assert blocks, "docs/quickstart.md has no ```bash blocks to run"

    answered = run_blocks(blocks, tmp_path / "home")

    assert [c for c, _ in answered] == [line for block in blocks for line in block]


def test_as_of_visible(tmp_path: Path) -> None:
    """The golden demo header holds, and no number appears without its cut."""

    answered = run_blocks(
        bash_blocks(QUICKSTART.read_text(encoding="utf-8")), tmp_path / "home"
    )

    demo = next(stdout for command, stdout in answered if command == "janus demo")
    assert demo.startswith(GOLDEN_DEMO_HEADER), demo[:200]
    for command, stdout in answered:
        assert numbers_without_a_cut(stdout) == [], command


def test_broken_command(tmp_path: Path) -> None:
    """A command edited on the page to a non-existent one makes the run fail."""

    page = QUICKSTART.read_text(encoding="utf-8")
    broken = page.replace("janus demo", "janus definitely-not-a-janus-command", 1)
    assert broken != page, "the scratch edit did not change the page"
    scratch = tmp_path / "quickstart.md"
    scratch.write_text(broken, encoding="utf-8")

    try:
        run_blocks(bash_blocks(scratch.read_text(encoding="utf-8")), tmp_path / "h")
    except QuickstartError as exc:
        assert "janus definitely-not-a-janus-command" in str(exc), str(exc)
    else:
        raise AssertionError("a non-existent command was reported as green")
