"""#844: ``scripts/pytest-tree.sh`` runs a probe against another tree's ``core``.

``pyproject.toml``'s ``pythonpath`` puts this repository's ``core/`` ahead of
``PYTHONPATH``, so the wrapper clears it and prints the resolved ``janus``.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WRAPPER = REPO / "scripts" / "pytest-tree.sh"


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    return env


def _run(argv: list[str], cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, env=_env(), capture_output=True, text=True, timeout=180)


def _resolved(stdout: str, key: str) -> Path:
    for line in stdout.splitlines():
        for sep in (":", "="):
            prefix = f"{key}{sep}"
            if line.startswith(prefix):
                return Path(line[len(prefix) :].strip()).resolve()
    raise AssertionError(f"missing {key} line in:\n{stdout}")


def _syspath(stdout: str) -> list[Path]:
    for line in stdout.splitlines():
        if line.startswith("SYSPATH="):
            entries = ast.literal_eval(line[len("SYSPATH=") :])
            return [Path(p).resolve() for p in entries if p]
    raise AssertionError(f"missing SYSPATH line in:\n{stdout}")


def _fake_tree(tmp_path: Path) -> Path:
    fake = tmp_path / "fake-tree"
    pkg = fake / "core" / "janus"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('MARKER = "fake-tree-844"\n', encoding="utf-8")
    return fake


def _probe(parent: Path) -> Path:
    """A probe test that prints the imported janus file and the fake marker."""
    parent.mkdir(parents=True, exist_ok=True)
    probe = parent / "test_probe_844.py"
    probe.write_text(
        "import sys\n\n"
        "import janus\n\n"
        "def test_probe():\n"
        "    print('SYSPATH=' + repr(sys.path))\n"
        "    print('JANUS_FILE=' + janus.__file__)\n"
        "    print('JANUS_MARKER=' + getattr(janus, 'MARKER', 'none'))\n",
        encoding="utf-8",
    )
    return probe


def test_ac1_a_tree_without_janus_is_refused_before_pytest_runs(tmp_path) -> None:
    not_janus = tmp_path / "not-janus"
    not_janus.mkdir()
    sentinel = tmp_path / "pytest-ran"
    probe = tmp_path / "test_sentinel_844.py"
    probe.write_text(
        "from pathlib import Path\n\n"
        "def test_ran():\n"
        f"    Path({str(sentinel)!r}).write_text('ran')\n",
        encoding="utf-8",
    )

    result = _run([str(WRAPPER), str(not_janus), str(probe), "-q"])

    assert result.returncode == 2, result.stderr
    assert result.stderr.strip() == f"tree_not_janus: {not_janus}"
    assert "resolved:" not in result.stdout
    assert not sentinel.exists(), "wrapper started pytest for a non-janus tree"


def test_ac2_wrapper_imports_the_fake_tree_while_plain_pytest_imports_this_one(
    tmp_path,
) -> None:
    fake = _fake_tree(tmp_path)
    # The probe must sit inside this repository so the plain run picks up
    # pyproject.toml's pythonpath = ["core", "."]; that is the false clean.
    probe_dir = REPO / "tests" / f"_pytest_tree_probe_{uuid.uuid4().hex[:8]}"
    try:
        probe = _probe(probe_dir)

        wrapped = _run([str(WRAPPER), str(fake), str(probe), "-q", "-s"])
        assert wrapped.returncode == 0, wrapped.stdout + wrapped.stderr
        fake_init = (fake / "core" / "janus" / "__init__.py").resolve()
        assert _resolved(wrapped.stdout, "resolved") == fake_init
        assert _resolved(wrapped.stdout, "JANUS_FILE") == fake_init
        assert "JANUS_MARKER=fake-tree-844" in wrapped.stdout
        wrapped_path = _syspath(wrapped.stdout)
        fake_core = (fake / "core").resolve()
        repo_core = (REPO / "core").resolve()
        # An editable-install .pth may still append this tree's core last; it
        # must never outrank the tree under test, which pythonpath would do.
        assert wrapped_path.index(fake_core) < (
            wrapped_path.index(repo_core) if repo_core in wrapped_path else len(wrapped_path)
        ), wrapped_path

        plain = _run([sys.executable, "-m", "pytest", str(probe), "-q", "-s"])
        assert plain.returncode == 0, plain.stdout + plain.stderr
        repo_init = (REPO / "core" / "janus" / "__init__.py").resolve()
        assert _resolved(plain.stdout, "JANUS_FILE") == repo_init
        assert "JANUS_MARKER=none" in plain.stdout
        assert repo_core in _syspath(plain.stdout)
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


def test_ac3_repo_tree_matches_bare_pytest_and_stays_untouched(tmp_path) -> None:
    args = ["tests/test_store_backend.py", "-q"]
    wrapped = _run([str(WRAPPER), str(REPO), *args])
    bare = _run([sys.executable, "-m", "pytest", *args])

    assert wrapped.returncode == bare.returncode, wrapped.stdout + wrapped.stderr
    expected = (REPO / "core" / "janus" / "__init__.py").resolve()
    assert _resolved(wrapped.stdout, "resolved") == expected

    # Nothing written into the tree under test: no cache, no bytecode.
    fake = _fake_tree(tmp_path)
    before = sorted(p.relative_to(fake) for p in fake.rglob("*"))
    probe = _probe(tmp_path / "outside-repo")
    ran = _run([str(WRAPPER), str(fake), str(probe), "-q", "-s"])
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert _resolved(ran.stdout, "JANUS_FILE") == (
        fake / "core" / "janus" / "__init__.py"
    ).resolve()
    after = sorted(p.relative_to(fake) for p in fake.rglob("*"))
    assert after == before, f"tree under test was written: {set(after) - set(before)}"
    assert list(tmp_path.rglob(".pytest_cache")) == []


def test_ac5_contributing_documents_the_wrapper() -> None:
    text = (REPO / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "pytest-tree.sh" in text
