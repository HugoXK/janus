"""Guard: every script and make target the docs name actually exists (#442).

A reviewer reads the checklist last, at the moment a verdict has to be checked.
When that line names a file nobody ever created, the class goes unnoticed for
days because every other reference resolves. This test makes the class a red
suite instead of a `No such file or directory` in someone's terminal.
"""

from __future__ import annotations

import re
from pathlib import Path

from janus.contracts import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS = REPO_ROOT / "docs"

# An inline code span: one backtick, no backtick inside, on one line.
SPAN = re.compile(r"`([^`\n]+)`")
SCRIPT_REF = re.compile(r"(?<![\w./-])(scripts/[A-Za-z0-9_.-]+)")
MAKE_REF = re.compile(r"\bmake\s+([a-z][a-z0-9-]*)\b")

# A placeholder is not a path: `scripts/<name>` and `scripts/…` are prose.
PLACEHOLDER_MARKERS = ("<", ">", "…", "...")


def _has_placeholder(span: str) -> bool:
    return any(marker in span for marker in PLACEHOLDER_MARKERS)


def _script_reference(span: str) -> str | None:
    """The ``scripts/`` path in a span, or ``None`` when the span is prose.

    ``scripts/some file.sh`` is illustrative prose, not a reference: the reader
    fills in a name, so a span that starts with a path and continues with
    another path fragment is skipped. The same shape with an argument
    (``scripts/run.sh 3``) is a real command and stays checked.
    """

    match = SCRIPT_REF.search(span)
    if match is None:
        return None
    if _has_placeholder(match.group(1)):
        return None
    rest = span[match.end() :].strip()
    if rest and rest.split()[0].endswith((".sh", ".py")):
        return None
    return match.group(1)


def _makefile_targets(makefile: Path) -> set[str]:
    return {
        match.group(1)
        for match in re.finditer(
            r"^([A-Za-z][A-Za-z0-9_-]*):", makefile.read_text(encoding="utf-8"), re.MULTILINE
        )
    }


def scan_docs(docs: Path, repo_root: Path) -> list[str]:
    """Return one message per dangling ``scripts/`` path or ``make`` target."""

    targets = _makefile_targets(repo_root / "Makefile")
    problems: list[str] = []
    for page in sorted(docs.rglob("*.md")):
        relative = page.relative_to(repo_root)
        for lineno, line in enumerate(page.read_text(encoding="utf-8").splitlines(), start=1):
            for span in SPAN.findall(line):
                script = _script_reference(span)
                if script is not None and not (repo_root / script).is_file():
                    problems.append(f"{relative}:{lineno} names {script}, which does not exist")
                for target in MAKE_REF.findall(span):
                    if target not in targets:
                        problems.append(
                            f"{relative}:{lineno} names make {target}, which is not a Makefile target"
                        )
    return problems


def test_every_script_and_target_the_docs_name_exists() -> None:
    problems = scan_docs(DOCS, REPO_ROOT)

    assert not problems, "dangling doc references:\n" + "\n".join(problems)


def test_scanner_flags_a_missing_script(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text("merge-pr:\n\techo hi\n", encoding="utf-8")
    page = tmp_path / "docs" / "PAGE.md"
    page.parent.mkdir()
    page.write_text("Run `scripts/definitely-missing.sh <repo> <pr>` first.\n", encoding="utf-8")

    problems = scan_docs(tmp_path / "docs", tmp_path)

    assert problems == ["docs/PAGE.md:1 names scripts/definitely-missing.sh, which does not exist"]


def test_scanner_flags_a_missing_target(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text("merge-pr:\n\techo hi\n", encoding="utf-8")
    page = tmp_path / "docs" / "PAGE.md"
    page.parent.mkdir()
    page.write_text("Run `make definitely-missing` first.\n", encoding="utf-8")

    problems = scan_docs(tmp_path / "docs", tmp_path)

    assert problems == [
        "docs/PAGE.md:1 names make definitely-missing, which is not a Makefile target"
    ]


def test_scanner_ignores_placeholders(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text("merge-pr:\n\techo hi\n", encoding="utf-8")
    page = tmp_path / "docs" / "PAGE.md"
    page.parent.mkdir()
    page.write_text(
        "Write `scripts/<name>`, or `scripts/…`, or `scripts/some file.sh`.\n",
        encoding="utf-8",
    )

    assert scan_docs(tmp_path / "docs", tmp_path) == []


SCHEMA_VERSION_LINE = re.compile(r"SCHEMA_VERSION = (\d+)")


def test_release_matrix_names_the_live_schema_version() -> None:
    """The compatibility matrix must state the version `contracts.py` enforces."""

    found = SCHEMA_VERSION_LINE.findall((DOCS / "RELEASE.md").read_text(encoding="utf-8"))

    assert len(found) == 1, (
        f"docs/RELEASE.md must name the schema version exactly once, found {found!r}"
    )
    assert found[0] == str(SCHEMA_VERSION), (
        "docs/RELEASE.md says SCHEMA_VERSION = "
        f"{found[0]}, but core/janus/contracts.py defines {SCHEMA_VERSION}"
    )
