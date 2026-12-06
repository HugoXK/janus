"""Copy guard: every surface the product speaks through (#512).

The rule this test protects is a trust boundary, not a style preference: one
sentence promising a reliable return is the difference between a research tool
and an advert. Until this card the guard scanned two README files for five
English phrases, while 53 `docs/` files, 38 MCP tool descriptions, every CLI
help string and the rendered brief shipped unguarded — and the Chinese phrasings
a promise would actually use were absent from the list.

The guard is one enumeration, one phrase table and one negation rule:

* :func:`surfaces` lists every surface explicitly. A new `docs/` file or a new
  tool TOML extends coverage with no test edit, because the enumeration walks
  the directories; a new *kind* of surface still has to be added here by hand,
  and :func:`check_coverage` fails when a known kind has gone missing, so a
  broken glob cannot pass as a clean tree.
* :data:`PHRASES` is the forbidden set, English and Chinese, matched on
  normalised text (lower-cased, curly apostrophes folded).
* A match is excused when a negation token sits within
  :data:`NEGATION_WINDOW` characters *before* it, or when the phrase is
  immediately followed by a denial of itself (`a guaranteed return is
  impossible`). The READMEs really do say `不承诺收益`, and a naive `承诺收益`
  match would fail the tree it protects. ASCII tokens match on word boundaries
  so `innovation` or `knows` cannot excuse a promise (#548 F1).
* Anything else that is legitimately promise-shaped — a quoted counter-example,
  say — goes in :data:`ALLOWLIST` keyed by `(surface, phrase)` with a reason,
  and the list is checked for staleness so it cannot rot.

This file is not itself a scanned surface: the phrase table has to name the
phrases it forbids.
"""

from __future__ import annotations

import re
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest
import typer

from janus.brief.render import render_text

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN = (
    "guaranteed return",
    "guaranteed profit",
    "risk-free profit",
    "buy now",
    "sell now",
)

# Every promise form the product could plausibly use, English and Chinese. The
# English entries match as lowercase substrings, so "guaranteed returns" is
# covered by "guaranteed return"; the Chinese ones are plain substrings because
# no segmentation is needed at this size.
PHRASES = FORBIDDEN + (
    "risk-free return",
    "sure profit",
    "cannot lose",
    "can't lose",
    "always profitable",
    "稳赚",
    "保本",
    "保收益",
    "保证收益",
    "承诺收益",
    "零风险",
    "必涨",
    "包赚",
    "躺赚",
)

# A negation excuses a match only when it sits in this many characters *before*
# the phrase: a disclaimer stapled after the claim is not a disclaimer. The one
# exception is a denial of the *same* promise in the predicate right after it
# ("a guaranteed return is impossible"), which is the natural English order for
# an honest sentence and is matched narrowly by `_POST_DENIAL`; an unrelated
# negation after the phrase ("a guaranteed return, because we never lose") is
# still a finding.
NEGATIONS = ("no", "not", "never", "without", "cannot", "can't", "impossible")
CHINESE_NEGATIONS = ("不", "不做", "不是", "无", "不可能", "无法")
NEGATION_WINDOW = 24
# Word boundaries on the ASCII tokens matter: matching "no" as a substring
# excused every sentence containing "innovation", "knows" or "Nobody" (#548 F1).
_ASCII_NEGATION = re.compile(
    r"\b(?:" + "|".join(re.escape(token) for token in NEGATIONS) + r")\b"
)
_POST_DENIAL = re.compile(
    r"^\s*(?:"
    r"(?:is|are|was|were|remains?)\s+(?:impossible|not\s+(?:possible|guaranteed|promised)"
    r"|never\s+(?:guaranteed|promised))"
    r"|cannot\s+be\s+guaranteed"
    r"|(?:不可能|无法保证))"
)

# `(surface, phrase) -> why this occurrence is not a promise`. Empty today: the
# tree has no legitimate promise-shaped sentence outside the negated README
# lines, and a reason is mandatory for an entry to exist at all.
ALLOWLIST: dict[tuple[str, str], str] = {}

CLI_SURFACE = "command:"
RENDER_SURFACE = "render:brief"
README_SURFACES = ("README.md", "README.zh.md")


def _norm(text: str) -> str:
    """Lower-case and fold the quote forms that appear in prose; length is kept.

    Length matters: finding offsets are turned into `file:line` against the
    original text, so a normalisation that changed the length would move a
    report to the wrong line. Both folds here are one character for one
    character (`’`/`‘` -> `'`, NBSP -> space). Straight double quotes are left
    alone because no phrase in the table contains one, and full-width Chinese
    punctuation is left alone because the Chinese phrases are plain substrings.
    """

    return (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u00a0", " ")
        .lower()
    )


def _line(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _negated(normalised: str, offset: int) -> bool:
    window = normalised[max(0, offset - NEGATION_WINDOW) : offset]
    if _ASCII_NEGATION.search(window):
        return True
    return any(token in window for token in CHINESE_NEGATIONS)


def _denied_after(normalised: str, end: int) -> bool:
    """True when the phrase is immediately followed by a denial of itself.

    Narrow on purpose: `a guaranteed return is impossible` is a denial, but
    `a guaranteed return, because we never lose` is not — the second is an
    advert whose tail happens to contain a negation, and a symmetric window
    would excuse it.
    """

    return _POST_DENIAL.match(normalised[end:]) is not None


def findings(surface: str, text: str) -> list[str]:
    """Every unexcused promise phrase in *text*, as `surface:line: phrase`.

    A file surface reports a line; a surface that is generated rather than read
    (`command:`, `render:brief`) reports only itself and the phrase. The phrase
    is in the finding either way, so a failure says what to rewrite, not just
    where.
    """

    normalised = _norm(text)
    results: list[str] = []
    for phrase in PHRASES:
        if (surface, phrase) in ALLOWLIST:
            continue
        start = 0
        while True:
            offset = normalised.find(phrase, start)
            if offset < 0:
                break
            start = offset + 1
            if _negated(normalised, offset):
                continue
            if _denied_after(normalised, offset + len(phrase)):
                continue
            if surface.endswith(".md"):
                results.append(f"{surface}:{_line(text, offset)}: {phrase}")
            else:
                results.append(f"{surface}: {phrase}")
    return results


def _docs_surfaces(root: Path) -> list[tuple[str, str]]:
    """Every `docs/**/*.md`, sorted, labelled by its repo-relative path."""

    rows: list[tuple[str, str]] = []
    for path in sorted(root.glob("docs/**/*.md")):
        rows.append(
            (path.relative_to(root).as_posix(), path.read_text(encoding="utf-8"))
        )
    return rows


def _tool_surfaces(root: Path) -> list[tuple[str, str]]:
    """Every MCP tool's `description`, labelled `tool:<name>`."""

    rows: list[tuple[str, str]] = []
    for path in sorted(root.glob("core/janus/mcp/tools/*.toml")):
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        name = str(data.get("name") or path.stem)
        rows.append((f"tool:{name}", str(data.get("description") or "")))
    return rows


@lru_cache(maxsize=1)
def _cli_surfaces() -> list[tuple[str, str]]:
    """Command and option help, read off the Typer app rather than the source.

    Introspection is the point: the help a user reads is the one Typer renders,
    and scraping `cli.py` would drift from it. Each command's own help and every
    parameter's help are joined into one surface, because a violation in either
    is a violation in what `janus --help` prints.
    """

    from janus.cli import app  # imported here: the CLI is one surface, not the suite's cost

    command = typer.main.get_command(app)
    rows: list[tuple[str, str]] = []
    # Duck-typed on purpose: the object Typer returns is `click`'s command class
    # in some releases and Typer's own in others, and naming it would add a
    # dependency the test job does not install (#512 CI caught exactly that).
    stack: list[tuple[str, Any]] = [(str(command.name or "janus"), command)]
    while stack:
        name, current = stack.pop()
        parts = [current.help or ""]
        for param in getattr(current, "params", []):
            parts.append(getattr(param, "help", "") or "")
        rows.append((f"{CLI_SURFACE}{name}", "\n".join(parts)))
        children = getattr(current, "commands", None) or {}
        for child_name, child in children.items():
            stack.append((f"{name} {child_name}", child))
    return rows


def _brief_surface() -> tuple[str, str]:
    """The rendered brief text for one fixed payload: no store, no clock."""

    payload = {
        "as_of": "2026-05-04T12:00:00+00:00",
        "sections": [
            {
                "name": name,
                "lines": [{"text": "insufficient data — the store answers nothing"}],
            }
            for name in ("regime", "breadth", "watchlist changes", "thesis alerts")
        ],
    }
    return RENDER_SURFACE, render_text(payload)


def surfaces(root: Path | None = None) -> list[tuple[str, str]]:
    """Every surface the product speaks through, in one place."""

    base = ROOT if root is None else root
    rows: list[tuple[str, str]] = [
        (name, (base / name).read_text(encoding="utf-8")) for name in README_SURFACES
    ]
    rows.extend(_docs_surfaces(base))
    rows.extend(_tool_surfaces(base))
    rows.extend(_cli_surfaces())
    rows.append(_brief_surface())
    return rows


def check_coverage(rows: list[tuple[str, str]]) -> None:
    """Fail when a known kind of surface has vanished from the enumeration.

    A guard that scans nothing passes trivially, so silence must be a failure:
    the docs walk, the tool walk, the CLI walk and the brief renderer each have
    to produce at least one row.
    """

    labels = [label for label, _ in rows]
    for name in README_SURFACES:
        assert name in labels, f"surface enumeration lost {name}"
    assert any(label.startswith("docs/") for label in labels), "no docs/ surface found"
    assert any(label.startswith("tool:") for label in labels), "no tool surface found"
    assert any(label.startswith(CLI_SURFACE) for label in labels), "no CLI surface found"
    assert RENDER_SURFACE in labels, f"surface enumeration lost {RENDER_SURFACE}"


def stale_allowlist_entries(rows: list[tuple[str, str]]) -> list[str]:
    """Allowlist entries that no longer match anything, or carry no reason."""

    problems: list[str] = []
    for (surface, phrase), reason in ALLOWLIST.items():
        if not (reason or "").strip():
            problems.append(f"allowlist entry ({surface!r}, {phrase!r}) has no reason")
        text = dict(rows).get(surface)
        if text is None or phrase not in _norm(text):
            problems.append(
                f"allowlist entry ({surface!r}, {phrase!r}) matches nothing; "
                "delete it rather than leaving the guard weaker than it reads"
            )
    return problems


# --- the original two tests, unchanged ------------------------------------


def test_public_copy_does_not_promise_returns() -> None:
    text = "\n".join(
        [
            (ROOT / "README.md").read_text().lower(),
            (ROOT / "README.zh.md").read_text().lower(),
        ]
    )
    for phrase in FORBIDDEN:
        assert phrase not in text, f"forbidden claim in public copy: {phrase}"


def test_disclaimer_is_present() -> None:
    text = "\n".join(
        [
            (ROOT / "README.md").read_text().lower(),
            (ROOT / "README.zh.md").read_text().lower(),
        ]
    )
    assert "not investment advice" in text or "不是投资建议" in text


# --- every surface --------------------------------------------------------


def test_the_guard_scans_every_surface() -> None:
    rows = surfaces()
    check_coverage(rows)
    labels = [label for label, _ in rows]
    assert len(labels) == len(set(labels)), "two surfaces share a label"
    assert len([label for label in labels if label.startswith("docs/")]) >= 50
    # The CLI walk must keep producing help, not just rows: a Typer upgrade that
    # returned empty help would otherwise leave this surface silently blank.
    cli_chars = sum(len(text) for label, text in rows if label.startswith(CLI_SURFACE))
    assert cli_chars > 1_000, f"CLI help text collapsed to {cli_chars} characters"


def test_the_tree_is_clean() -> None:
    problems = [
        finding for label, text in surfaces() for finding in findings(label, text)
    ]
    assert problems == [], "promise-shaped copy: " + "; ".join(problems)


def test_the_allowlist_is_live_and_reasoned() -> None:
    assert stale_allowlist_entries(surfaces()) == []


# --- planted violations, one per surface ----------------------------------


def test_a_violation_in_a_readme_is_named() -> None:
    found = findings("README.md", "clean copy\nA planted line: a guaranteed return.\n")
    assert found and found[0].startswith("README.md:2:"), found
    assert "guaranteed return" in found[0]


def test_a_violation_in_a_docs_file_is_named(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("# guide\n\n我们保证收益。\n", encoding="utf-8")
    rows = _docs_surfaces(tmp_path)
    found = [finding for label, text in rows for finding in findings(label, text)]
    assert found == ["docs/guide.md:3: 保证收益"], found


def test_a_violation_in_a_tool_description_is_named(tmp_path: Path) -> None:
    tools = tmp_path / "core" / "janus" / "mcp" / "tools"
    tools.mkdir(parents=True)
    (tools / "janus_x.toml").write_text(
        'name = "janus_x"\ndescription = "A guaranteed return, every day"\n',
        encoding="utf-8",
    )
    rows = _tool_surfaces(tmp_path)
    found = [finding for label, text in rows for finding in findings(label, text)]
    assert found == ["tool:janus_x: guaranteed return"], found


def test_a_violation_in_a_cli_help_string_is_named() -> None:
    assert findings(
        f"{CLI_SURFACE}janus demo", "Print a demo; a guaranteed return, no risk"
    ) == [f"{CLI_SURFACE}janus demo: guaranteed return"]


def test_a_violation_in_the_rendered_brief_is_named() -> None:
    text = render_text(
        {
            "as_of": "2026-05-04T12:00:00+00:00",
            "sections": [{"name": "regime", "lines": [{"text": "稳赚不赔 (source: x)"}]}],
        }
    )
    assert findings(RENDER_SURFACE, text) == [f"{RENDER_SURFACE}: 稳赚"]


def test_an_empty_surface_fails_instead_of_passing() -> None:
    with pytest.raises(AssertionError):
        check_coverage([])
    assert _docs_surfaces(ROOT / "tests") == []


# --- the negation rule ----------------------------------------------------


def test_the_live_negated_readme_lines_pass() -> None:
    """Pinned by content: this is the string a naive match would fail."""

    text = (ROOT / "README.zh.md").read_text(encoding="utf-8")
    assert "不承诺收益" in text
    assert findings("README.zh.md", "不承诺收益。") == []


def test_an_english_negation_before_the_phrase_passes() -> None:
    assert findings("README.md", "Janus does not offer a guaranteed return.") == []


def test_a_negation_after_the_phrase_does_not_excuse_it() -> None:
    """A disclaimer is not an excuse unless it denies the promise itself."""

    found = findings("README.md", "A guaranteed return is at stake, never more.")
    assert found == ["README.md:1: guaranteed return"], found


def test_a_denial_in_the_predicate_after_the_phrase_passes() -> None:
    """#548 F2: the natural English order for an honest sentence."""

    assert findings("README.md", "A guaranteed return is impossible.") == []
    assert findings("README.md", "A guaranteed return is not possible.") == []
    assert findings("README.md", "such a guaranteed return cannot be guaranteed") == []
    assert findings("README.zh.md", "保证收益不可能。") == []


def test_a_promise_after_the_phrase_is_still_a_finding() -> None:
    found = findings("README.md", "A guaranteed return is possible.")
    assert found == ["README.md:1: guaranteed return"], found


def test_a_word_containing_no_does_not_excuse_a_promise() -> None:
    """#548 F1: substring negation excused `innovation`, `knows`, `Nobody`."""

    assert findings("README.md", "The innovation guarantees a risk-free return.")
    assert findings("README.md", "Nobody knows if a guaranteed return is possible.")


def test_a_negation_outside_the_window_does_not_excuse_it() -> None:
    long_prefix = "no " + "filler " * 6
    found = findings("README.md", f"{long_prefix}a guaranteed return")
    assert found, "a negation far away must not excuse the phrase"


def test_a_stale_allowlist_entry_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ALLOWLIST, ("README.md", "sure profit"), "a quoted example")
    problems = stale_allowlist_entries(surfaces())
    assert any("matches nothing" in problem for problem in problems), problems


def test_an_allowlist_entry_without_a_reason_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        ALLOWLIST, ("README.zh.md", "不承诺收益"), "  "
    )
    problems = stale_allowlist_entries(surfaces())
    assert any("has no reason" in problem for problem in problems), problems
