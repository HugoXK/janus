"""The commit-identity allowlist in `.github/workflows/ci.yml` (#550).

The gate reads a population that `--no-merges` defines, so the merger identity
only reaches it if a squash or rebase merge lands one. These tests execute the
workflow's own shell against a throwaway repository: the allowlist is run, not
re-implemented, so a line that reads right and matches nothing fails here.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
STEP_NAME = "Commits must be authored and committed by HugoXK"

HUMAN = ("HugoXK", "ke.xu@zju.edu.cn")
MERGER = ("Day Dreamer", "87640074+HugoXK@users.noreply.github.com")
GITHUB = ("GitHub", "noreply@github.com")
STRANGER = ("Mallory", "mallory@example.com")


def _identity_gate_script() -> str:
    """The `run:` block of the identity step, dedented and ready for `bash`.

    No YAML parser is imported: the workflow is read as text so this test keeps
    running in the same interpreter as the rest of the suite.
    """

    lines = WORKFLOW.read_text().splitlines()
    start = lines.index(f"      - name: {STEP_NAME}")
    run_at = next(
        index for index in range(start, len(lines)) if lines[index].strip() == "run: |"
    )
    body: list[str] = []
    for line in lines[run_at + 1 :]:
        if line.strip() and not line.startswith("          "):
            break
        body.append(line[10:])
    script = "\n".join(body) + "\n"
    # The templated base and its fallback belong to Actions; the test supplies
    # the base commit directly.
    script = script.replace(
        'base="${{ github.event.pull_request.base.sha }}"', 'base="$BASE_SHA"'
    ).replace('if [ -z "$base" ]; then base="origin/main"; fi\n', "")
    assert "BASE_SHA" in script and "github.event" not in script
    return script


def _git(repo: Path, *args: str, author=None, committer=None) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": (author or HUMAN)[0],
        "GIT_AUTHOR_EMAIL": (author or HUMAN)[1],
        "GIT_COMMITTER_NAME": (committer or author or HUMAN)[0],
        "GIT_COMMITTER_EMAIL": (committer or author or HUMAN)[1],
    }
    result = subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    return repo


def _run_gate(
    repo: Path, base: str, script: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        cwd=repo,
        env={**os.environ, "BASE_SHA": base},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_human_identity_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "a human commit")
    result = _run_gate(repo, base, _identity_gate_script())
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_merger_identity_is_named_and_passes(tmp_path: Path) -> None:
    """The class the ruling asked for: a squash merge's author|committer pair."""

    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    _git(
        repo,
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "squash-merged commit",
        author=MERGER,
        committer=GITHUB,
    )
    result = _run_gate(repo, base, _identity_gate_script())
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_merger_author_alone_is_not_enough(tmp_path: Path) -> None:
    """The allowlist matches the pair, so the committer is checked too."""

    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    _git(
        repo,
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "merger author, stranger committer",
        author=MERGER,
        committer=STRANGER,
    )
    result = _run_gate(repo, base, _identity_gate_script())
    assert result.returncode == 1
    assert "Day Dreamer" in result.stdout
    assert "mallory@example.com" in result.stdout


def test_an_unknown_identity_still_fails(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "not allowed", author=STRANGER)
    result = _run_gate(repo, base, _identity_gate_script())
    assert result.returncode == 1
    assert "Mallory" in result.stdout


def test_real_merge_commits_stay_out_of_the_population(tmp_path: Path) -> None:
    """`--no-merges` stays: a merge commit is never compared against the list."""

    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "side")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "main moves")
    _git(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "merge side",
        "side",
        author=STRANGER,
        committer=STRANGER,
    )
    result = _run_gate(repo, base, _identity_gate_script())
    assert result.returncode == 0, result.stdout + result.stderr
