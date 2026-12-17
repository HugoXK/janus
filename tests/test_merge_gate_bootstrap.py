"""The merge gate must never execute the PR head's copy of merge_gate.py (#879).

The gate runs the base checkout's script with the workflow token, including
`actions: write`. A PR-controlled fallback would let a head supply the script
that decides its own verdict. These tests read the workflow as text, run each
`run: |` block with bash in a scratch directory, and fail if a `pr` fallback
or `pr` checkout comes back.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "merge-gate.yml"
BASE = "base/.github/scripts/merge_gate.py"


def _run_blocks() -> list[str]:
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        match = re.match(r"^(\s*)run: \|\s*$", lines[i])
        if match is None:
            i += 1
            continue
        key_indent = len(match.group(1))
        body: list[str] = []
        i += 1
        while i < len(lines):
            line = lines[i]
            if line.strip() and len(line) - len(line.lstrip()) <= key_indent:
                break
            body.append(line)
            i += 1
        content = [line for line in body if line.strip()]
        pad = min(len(line) - len(line.lstrip()) for line in content)
        blocks.append("\n".join(line[pad:] for line in body) + "\n")
    return blocks


def _run(block: str, tmp_path: Path, *, with_base: bool) -> subprocess.CompletedProcess[str]:
    base = tmp_path / "base" / ".github" / "scripts"
    head = tmp_path / "pr" / ".github" / "scripts"
    base.mkdir(parents=True, exist_ok=True)
    head.mkdir(parents=True, exist_ok=True)
    if with_base:
        (base / "merge_gate.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "Path('base-marker').write_text(' '.join(sys.argv[1:]))\n",
            encoding="utf-8",
        )
    (head / "merge_gate.py").write_text(
        "from pathlib import Path\nPath('pr-marker').write_text('ran')\n",
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", "-c", block],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_workflow_has_no_pr_checkout_or_pr_fallback() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "path: pr" not in text, "the head checkout must not come back"
    assert 'dir="pr"' not in text, "the pr fallback must not come back"
    assert "pr/.github/scripts/merge_gate.py" not in text
    assert text.count(f"python3 {BASE}") == 2, "both gate steps run the base copy"
    assert f"python3 {BASE} --rerun-from-comment" in text
    # Triggers and permissions are deliberately unchanged (#879 non-goals).
    assert "pull_request:" in text and "issue_comment:" in text
    assert "actions: write" in text


def test_missing_base_refuses_and_never_runs_the_head_copy(tmp_path: Path) -> None:
    blocks = _run_blocks()
    assert len(blocks) == 2, f"expected two gate run blocks, found {len(blocks)}"
    for block in blocks:
        result = _run(block, tmp_path, with_base=False)
        assert result.returncode != 0, "a missing base script must fail closed"
        assert "refusing to run a head copy" in result.stderr
        assert not (tmp_path / "pr-marker").exists(), "the head copy was executed"
        assert not (tmp_path / "base-marker").exists()


def test_present_base_runs_with_the_expected_arguments(tmp_path: Path) -> None:
    blocks = _run_blocks()
    assert len(blocks) == 2

    pr_result = _run(blocks[0], tmp_path, with_base=True)
    assert pr_result.returncode == 0, pr_result.stderr
    assert (tmp_path / "base-marker").read_text(encoding="utf-8") == ""
    assert not (tmp_path / "pr-marker").exists()
    (tmp_path / "base-marker").unlink()

    comment_result = _run(blocks[1], tmp_path, with_base=True)
    assert comment_result.returncode == 0, comment_result.stderr
    assert (tmp_path / "base-marker").read_text(encoding="utf-8").split() == [
        "--rerun-from-comment"
    ]
    assert not (tmp_path / "pr-marker").exists()
