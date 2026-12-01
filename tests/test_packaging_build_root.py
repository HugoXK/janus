"""`uv build` must not ship local-only symlinks that sit at the build root.

The build root is the directory ``uv build`` runs in.  A lane worktree carries
two absolute symlinks next to the checkout (``PLAYBOOK.local.md``,
``TEAMS.local.md``) that point outside the project.  The sdist writer copies
them into the tarball verbatim and the tarball validator then refuses the
archive:

    cause: unsafe symbolic-link target "/…/PLAYBOOK.md": is absolute

so the local six-line gate goes red on exactly the machines that carry the
links, and green everywhere else.  The exit code and that sentence are the
contract; the byte offset in the message depends on the files walked before the
link, so it is not asserted here.

These tests build in a **copy** of the project, never in the checkout, so the
repository is not mutated and the result does not depend on the links a
particular developer happens to have.  They are the acceptance check for the
fix (#293): red before it, green after it.  Two shapes must both work, because
a fix that enumerates files through git behaves differently in each:

* a plain checkout/worktree (``.git`` at the build root), and
* a project nested inside another git repository, where ``git ls-files`` at the
  build root sees the *outer* repository.

The third test is the no-regression guard: today that nested build is already
green, and it must stay green.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BUILD_TIMEOUT = 900

LOCAL_LINK_NAMES = ("PLAYBOOK.local.md", "TEAMS.local.md")

pytestmark = [
    pytest.mark.skipif(
        shutil.which("uv") is None, reason="uv is not on PATH; this check drives uv build"
    ),
    pytest.mark.skipif(
        os.name != "posix", reason="symlink targets outside the tree are a POSIX checkout concern"
    ),
]


def _copy_project(dest: Path) -> None:
    """Copy the tracked tree into *dest*: no .git, no .venv, no build output."""
    dest.mkdir(parents=True, exist_ok=True)
    git = shutil.which("git")
    if git is not None and (REPO / ".git").exists():
        archive = subprocess.run(
            [git, "-C", str(REPO), "archive", "--format=tar", "HEAD"],
            capture_output=True,
            check=False,
        )
        if archive.returncode == 0:
            subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
            return
    shutil.copytree(
        REPO,
        dest,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".git", ".venv", "dist", "build", "__pycache__"),
    )


def _add_local_links(root: Path, outside: Path) -> None:
    """Point local-only names at files that live outside the build root.

    The targets are created under *outside* (the test's ``tmp_path``), never a
    host path: the property under test is only "the target is outside the tree",
    and a literal host path would leak the machine's layout into a public repo.
    """
    outside.mkdir(parents=True, exist_ok=True)
    for name in LOCAL_LINK_NAMES:
        target = outside / name.replace(".local.md", ".md")
        target.write_text("team-local file kept outside the build root\n", encoding="utf-8")
        link = root / name
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(target, link)


def _make_checkout(root: Path) -> None:
    """The project copy plus a ``.git`` directory, like a lane worktree."""
    _copy_project(root)
    subprocess.run(["git", "init", "-q", str(root)], check=True)


def _make_nested_inside_repo(root: Path) -> None:
    """The project copy as a subdirectory of an unrelated git repository."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root.parent)], check=True)
    _copy_project(root)


def _uv_build(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["uv", "build"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=BUILD_TIMEOUT,
    )


def _assert_build_ships_no_unsafe_symlink(result: subprocess.CompletedProcess[str], root: Path) -> None:
    assert "unsafe symbolic-link" not in result.stderr, (
        "sdist validator refused a symlink copied out of the build root "
        f"(rc={result.returncode}):\n{result.stderr.strip()[-800:]}"
    )
    assert result.returncode == 0, (
        f"uv build failed at a build root that carries only local-only symlinks "
        f"(rc={result.returncode}):\n{result.stderr.strip()[-800:]}"
    )

    tarballs = sorted((root / "dist").glob("*.tar.gz"))
    assert len(tarballs) == 1, f"expected exactly one sdist, found {tarballs}"

    with tarfile.open(tarballs[0]) as archive:
        members = archive.getmembers()

    unsafe = [
        (member.name, member.linkname)
        for member in members
        if member.issym() and (os.path.isabs(member.linkname) or member.linkname.startswith(".."))
    ]
    assert not unsafe, f"sdist still ships symlinks escaping the tree: {unsafe}"

    names = [member.name for member in members]
    assert any(name.endswith("pyproject.toml") for name in names), "sdist lost pyproject.toml"
    assert any(name.endswith("core/janus/cli.py") for name in names), (
        f"sdist lost the package (only {len(names)} members): the fix must not switch to an "
        "enumeration that sees no files at this build root"
    )


def test_plain_checkout_with_local_symlinks_builds(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    _make_checkout(root)
    _add_local_links(root, tmp_path / "outside")

    _assert_build_ships_no_unsafe_symlink(_uv_build(root), root)


def test_nested_checkout_with_local_symlinks_builds(tmp_path: Path) -> None:
    root = tmp_path / "outer" / "project"
    _make_nested_inside_repo(root)
    _add_local_links(root, tmp_path / "outside")

    _assert_build_ships_no_unsafe_symlink(_uv_build(root), root)


def test_nested_checkout_without_local_symlinks_still_builds(tmp_path: Path) -> None:
    """No-regression guard: this is green today and must stay green."""
    root = tmp_path / "outer" / "project"
    _make_nested_inside_repo(root)

    _assert_build_ships_no_unsafe_symlink(_uv_build(root), root)
