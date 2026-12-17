"""Guard: the docs site builds, links resolve, and the builder stays optional (#579).

`docs/` was 37 pages that nothing compiled. A page could link to a page that was
never written, and the first reader to find out would be a stranger following a
quickstart. This suite makes three things true at once: the site builder is an
extra (so `uv sync` stays light for library users), the nav covers every page
(so `--strict` is not quietly passing over an orphan), and a broken internal
link turns red here rather than in someone's browser.

The last test runs a real `mkdocs build --strict` over a scratch copy with an
injected dead link: it proves the gate, it does not assume it.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS = REPO_ROOT / "docs"
MKDOCS_YML = REPO_ROOT / "mkdocs.yml"

# The entry points a reader reaches before the docs site. They sit outside
# `docs/`, so the docs link gate never saw them (#683). This tuple is the set
# that must exist — the pages walked are discovered by glob, so a seventh root
# file is checked without editing this list (#813).
ROOT_MARKDOWN = (
    "README.md",
    "README.zh.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "AGENTS.md",
)

# `[text](target)` and `[text](target "title")`, target without whitespace.
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
# `<a href="target">`, single- or double-quoted: the language switch and the
# license badge are the relative shapes that ship today (#813).
HREF = re.compile(r"<a\b[^>]*?\bhref\s*=\s*([\"'])([^\"']+)\1", re.IGNORECASE)
# A nav entry: `- "Title": path/to/page.md`, quoted or bare.
NAV_ENTRY = re.compile(r"^\s+-\s+(?:\"[^\"]+\"|'[^']+'|[^:]+):\s+(\S+\.md)\s*$")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
CODE_FENCE = re.compile(r"^(```|~~~)")


def _pages() -> list[Path]:
    return sorted(DOCS.rglob("*.md"))


def _slug(text: str) -> str:
    """GitHub-ish slug: lowercase, punctuation dropped, spaces to hyphens."""

    lowered = text.strip().lower()
    kept = "".join(char for char in lowered if char.isalnum() or char in " -_")
    return kept.replace(" ", "-")


def _anchors(page: Path) -> set[str]:
    anchors: set[str] = set()
    in_fence = False
    for line in page.read_text(encoding="utf-8", errors="replace").splitlines():
        if CODE_FENCE.match(line.lstrip()):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING.match(line.strip())
        if match:
            anchors.add(_slug(match.group(2)))
    return anchors


def _link_targets(text: str) -> list[tuple[int, str]]:
    """Every link target in the text, with the offset it starts at.

    Markdown `[text](target)` is the common shape. A relative `<a href>` is the
    one the language switch and the license badge use, and it has to travel
    through the same resolver or a rename ships a dead link with a green gate
    (#813).
    """

    targets = [(match.start(), match.group(1)) for match in LINK.finditer(text)]
    targets += [(match.start(), match.group(2)) for match in HREF.finditer(text)]
    return sorted(targets)


def _link_problems(pages: list[Path], root: Path) -> list[str]:
    """Internal links that would not land on the built site, as readable strings.

    A directory is not a page: mkdocs leaves a `dir/` link as-is (an INFO line under
    `--strict`, not a warning) and only the page that lands at `dir/index.html` makes
    it work. So a directory target is accepted only when the directory actually
    renders such a landing page (`index.md` or `README.md`, which mkdocs renames);
    otherwise it is reported, because the built site would 404 (#579 review).

    ``root`` is both the tree the pages live under and the base for the reported
    path, so the same resolution rules serve ``docs/`` and the root-level entry
    points (#683) instead of a second checker. Each report is
    ``file:line -> target (reason)``, so an unresolved link is where the reader
    can see it (#683 AC1).

    A `#fragment` with no path resolves inside the page it appears on, so its
    anchor is looked up in that page instead of being skipped (#813).
    """

    broken: list[str] = []
    for page in pages:
        text = page.read_text(encoding="utf-8", errors="replace")
        for offset, target in _link_targets(text):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            # `file:line target`, so a 658-line README says where to look (#683 AC1).
            # The index comes from the match offset in the text already read.
            line = text.count("\n", 0, offset) + 1
            prefix = f"{page.relative_to(root)}:{line}"
            if target.startswith("#"):
                anchor = target[1:]
                if anchor and _slug(anchor) not in _anchors(page):
                    broken.append(f"{prefix} -> {target} (no such anchor)")
                continue
            path_part, _, anchor = target.partition("#")
            resolved = (page.parent / path_part).resolve() if path_part else page
            if not resolved.exists():
                broken.append(f"{prefix} -> {target} (no such file)")
                continue
            if resolved.is_dir():
                landing = next(
                    (
                        resolved / name
                        for name in ("index.md", "README.md")
                        if (resolved / name).is_file()
                    ),
                    None,
                )
                if landing is None:
                    broken.append(
                        f"{prefix} -> {target} "
                        "(directory with no index.md/README.md landing page)"
                    )
                    continue
                resolved = landing
            if anchor and resolved.suffix == ".md":
                if _slug(anchor) not in _anchors(resolved):
                    broken.append(f"{prefix} -> {target} (no such anchor)")
    return broken


def _root_pages(root: Path = REPO_ROOT) -> list[Path]:
    """The root entry points, discovered by glob rather than hand-listed.

    A missing entry point is a failure, not a smaller walk: dropping
    `README.md` must not leave the remaining files silently green, and a new
    root `*.md` must be checked without editing this module (#813).
    """

    missing = [name for name in ROOT_MARKDOWN if not (root / name).is_file()]
    if missing:
        raise AssertionError(f"root entry point(s) missing: {missing}")
    return sorted(root.glob("*.md"))


def test_relative_links_resolve() -> None:
    """Every internal link and `#anchor` points at something that exists."""

    broken = _link_problems(_pages(), DOCS)
    assert not broken, "broken internal links:\n" + "\n".join(broken)


def test_root_markdown_links_resolve() -> None:
    """The six root entry points use the same resolver as `docs/` (#683)."""

    broken = _link_problems(_root_pages(), REPO_ROOT)
    assert not broken, "broken root-level links:\n" + "\n".join(broken)


def test_a_dead_root_link_is_broken(tmp_path: Path) -> None:
    """The predicate, proven in both directions rather than trusted."""

    readme = tmp_path / "README.md"
    readme.write_text("[ok](docs/index.md)\n[dead](docs/does-not-exist.md)\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "index.md").write_text("# Docs\n", encoding="utf-8")

    assert _link_problems([readme], tmp_path) == [
        "README.md:2 -> docs/does-not-exist.md (no such file)"
    ]


def test_a_directory_link_without_a_landing_page_is_broken(tmp_path: Path) -> None:
    """The predicate this suite exists to defend, proven in both directions."""

    docs = tmp_path / "docs"
    (docs / "guides").mkdir(parents=True)
    (docs / "guides" / "README.md").write_text("# Guides\n", encoding="utf-8")
    (docs / "PAGE.md").write_text(
        "[directory](guides/)\n[readme](guides/README.md)\n", encoding="utf-8"
    )

    assert _link_problems([docs / "PAGE.md"], docs) == []

    (docs / "guides" / "README.md").unlink()
    problems = _link_problems([docs / "PAGE.md"], docs)
    # Both halves fail once the landing page is gone: the directory link has no
    # rendered index, and the explicit README.md link has no such file.
    assert any("no index.md/README.md landing page" in problem for problem in problems)
    assert any("no such file" in problem for problem in problems)


def test_a_dead_relative_html_href_is_broken(tmp_path: Path) -> None:
    """A relative `<a href>` is a link too: the language switch breaks silently (#813)."""

    readme = tmp_path / "README.md"
    readme.write_text(
        '<a href="docs/index.md">ok</a>\n<a href="docs/does-not-exist.md">dead</a>\n',
        encoding="utf-8",
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "index.md").write_text("# Docs\n", encoding="utf-8")

    assert _link_problems([readme], tmp_path) == [
        "README.md:2 -> docs/does-not-exist.md (no such file)"
    ]


def test_an_in_file_fragment_that_does_not_exist_is_broken(tmp_path: Path) -> None:
    """A table of contents points into its own file, so that fragment is a target (#813)."""

    page = tmp_path / "README.md"
    page.write_text(
        "# Table of contents\n\n- [ok](#table-of-contents)\n- [dead](#no-such-heading)\n",
        encoding="utf-8",
    )

    assert _link_problems([page], tmp_path) == [
        "README.md:4 -> #no-such-heading (no such anchor)"
    ]


def test_the_root_entry_point_set_fails_closed_and_grows(tmp_path: Path) -> None:
    """A missing entry point fails; an extra root page is discovered, not ignored (#813)."""

    for name in ROOT_MARKDOWN:
        (tmp_path / name).write_text(f"# {name}\n", encoding="utf-8")
    (tmp_path / "ANNOUNCEMENT.md").write_text("# New\n", encoding="utf-8")

    discovered = {page.name for page in _root_pages(tmp_path)}
    assert discovered == set(ROOT_MARKDOWN) | {"ANNOUNCEMENT.md"}

    (tmp_path / "README.md").unlink()
    with pytest.raises(AssertionError, match="README.md"):
        _root_pages(tmp_path)


LANDING_REQUIRED = (
    "uv run janus demo",
    "not investment advice",
    "does not execute orders",
    "no return promise",
    "2026-01-15T00:00:00+00:00",
)


def _first_nav_entry(mkdocs_yml: Path) -> str | None:
    """The first page listed in the nav, which is the site's home page."""

    for line in mkdocs_yml.read_text(encoding="utf-8").splitlines():
        match = NAV_ENTRY.match(line)
        if match:
            return match.group(1).strip()
    return None


def _landing_problems(docs: Path, mkdocs_yml: Path) -> list[str]:
    """What stops the built site's root from rendering the landing page (#874)."""

    problems: list[str] = []
    landing = docs / "index.md"
    if not landing.is_file():
        return ["docs/index.md is missing (the built site has no root index.html)"]
    text = landing.read_text(encoding="utf-8", errors="replace")
    for phrase in LANDING_REQUIRED:
        if phrase not in text:
            problems.append(f"docs/index.md is missing required text: {phrase!r}")
    first = _first_nav_entry(mkdocs_yml)
    if first != "index.md":
        problems.append(
            f"mkdocs.yml nav does not start with index.md (first entry: {first!r})"
        )
    return problems


def test_site_has_a_root_landing_page(tmp_path: Path) -> None:
    """#874: the root renders, is the first nav entry, and states what it is."""

    assert _landing_problems(DOCS, MKDOCS_YML) == []

    # Removing the page must turn the check red, on a copy so the tree stays intact.
    shutil.copytree(DOCS, tmp_path / "docs")
    shutil.copy2(MKDOCS_YML, tmp_path / "mkdocs.yml")
    (tmp_path / "docs" / "index.md").unlink()

    problems = _landing_problems(tmp_path / "docs", tmp_path / "mkdocs.yml")
    assert any("docs/index.md" in problem for problem in problems), problems


def test_every_page_is_in_the_nav() -> None:
    """An orphan page is invisible in the site; `--strict` alone does not say so."""

    listed = set()
    for line in MKDOCS_YML.read_text(encoding="utf-8").splitlines():
        match = NAV_ENTRY.match(line)
        if match:
            listed.add(match.group(1).strip())
    pages = {str(page.relative_to(DOCS)) for page in _pages()}
    assert not pages - listed, f"pages missing from mkdocs.yml nav: {sorted(pages - listed)}"
    assert not listed - pages, f"nav entries with no page: {sorted(listed - pages)}"


def test_the_site_builder_is_an_extra_and_nothing_more() -> None:
    """AC3: `uv sync` without extras must not install mkdocs."""

    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = " ".join(data["project"]["dependencies"])
    assert "mkdocs" not in dependencies, "mkdocs leaked into the runtime dependencies"
    docs_extra = " ".join(data["project"]["optional-dependencies"]["docs"])
    assert "mkdocs>=" in docs_extra
    assert "mkdocs-material" in docs_extra


@pytest.mark.skipif(
    importlib.util.find_spec("mkdocs") is None, reason="mkdocs lives in the docs extra"
)
def test_strict_build_emits_site_index(tmp_path: Path) -> None:
    """#874: the root landing page renders as `site/index.html` under --strict."""

    shutil.copytree(DOCS, tmp_path / "docs")
    shutil.copy2(MKDOCS_YML, tmp_path / "mkdocs.yml")

    result = subprocess.run(
        [sys.executable, "-m", "mkdocs", "build", "--strict"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"strict build failed:\n{result.stdout}\n{result.stderr}"
    )
    assert (tmp_path / "site" / "index.html").is_file()


@pytest.mark.skipif(
    importlib.util.find_spec("mkdocs") is None, reason="mkdocs lives in the docs extra"
)
def test_a_broken_link_fails_the_strict_build(tmp_path: Path) -> None:
    """AC4: the gate is proven here, not trusted. A dead link must turn it red."""

    # Copy the real tree, subdirectories included: a flat copy would turn every
    # `adr/…` / `backlog/…` link into a warning and make the injected link moot.
    shutil.copytree(DOCS, tmp_path / "docs")
    shutil.copy2(MKDOCS_YML, tmp_path / "mkdocs.yml")
    victim = tmp_path / "docs" / "ARCHITECTURE.md"
    victim.write_text(
        victim.read_text(encoding="utf-8") + "\n[gone](../docs/missing-page.md)\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, "-m", "mkdocs", "build", "--strict"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, f"strict build passed with a dead link:\n{result.stdout}"
    assert "missing-page.md" in result.stdout + result.stderr
