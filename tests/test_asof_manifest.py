"""#525: the `--as-of` rule in `docs/CLI.md` gets an executor.

The manifest is data, the checker is a pure function, and these tests feed the
checker both the real Typer tree and synthetic Click commands. A check that
only ever runs against today's tree proves it is not red *today*; AC5 asks for
proof that it goes red at all.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import typer
import typer.main
from typer.core import TyperGroup
from typer.main import get_command

from janus.cli import app
from janus.dx.asof_manifest import (
    AS_OF_OPTION,
    MANIFEST_PATH,
    check,
    check_app,
    command_tree,
    load_manifest,
)


def test_the_manifest_matches_the_real_command_tree() -> None:
    """AC2 + AC3: no missing entry, no stale entry, no stale option claim."""

    assert check_app(app) == []


def test_the_manifest_is_not_empty_and_covers_both_kinds() -> None:
    """A manifest that lists nothing would satisfy nothing."""

    manifest = load_manifest(MANIFEST_PATH)
    assert len(manifest) > 100
    assert any("as_of" in entry for entry in manifest.values())
    assert any("time_free" in entry for entry in manifest.values())


def test_every_as_of_entry_points_at_a_real_option() -> None:
    """AC3, checked once more from the tree's side rather than the manifest's."""

    tree = command_tree(typer.main.get_command(app))
    manifest = load_manifest(MANIFEST_PATH)
    for path, entry in manifest.items():
        if "as_of" in entry:
            params = getattr(tree[path], "params", ())
            assert AS_OF_OPTION in {opt for param in params for opt in getattr(param, "opts", ())}


def _command(name: str, *, with_as_of: bool) -> object:
    """A real Typer command object, built through the public Typer API.

    Deliberately not ``click.Command(...)``: ``click`` is not a declared
    dependency of this package (Typer inlines its own copy), so importing it
    here fails on a clean CI install with ModuleNotFoundError.
    """

    sub = typer.Typer()
    if with_as_of:

        @sub.command(name)
        def with_cut(as_of: str = typer.Option("", AS_OF_OPTION)) -> None:
            """A synthetic command that honours the cut."""

    else:

        @sub.command(name)
        def without_cut() -> None:
            """A synthetic command that takes no cut."""

    return get_command(sub)


def _group(*commands: object) -> TyperGroup:
    return TyperGroup(name="root", commands=list(commands))  # type: ignore[arg-type]


def test_a_missing_entry_is_reported() -> None:
    tree = {"cut": _command("cut", with_as_of=True)}
    assert check(tree, {}) == ["'cut': command exists but has no manifest entry"]


def test_a_stale_entry_is_reported() -> None:
    tree = {"cut": _command("cut", with_as_of=True)}
    manifest = {
        "cut": {"as_of": AS_OF_OPTION},
        "gone": {"time_free": "a reason that is long enough to pass the length check"},
    }
    problems = check(tree, manifest)
    assert any("'gone'" in problem and "no command" in problem for problem in problems)


def test_claiming_as_of_without_the_option_is_reported() -> None:
    tree = {"cut": _command("cut", with_as_of=False)}
    manifest = {"cut": {"as_of": AS_OF_OPTION}}
    problems = check(tree, manifest)
    assert any("no " + AS_OF_OPTION in problem for problem in problems)


def test_claiming_time_free_while_taking_the_option_is_reported() -> None:
    tree = {"cut": _command("cut", with_as_of=True)}
    manifest = {"cut": {"time_free": "a reason that is long enough to pass the length check"}}
    problems = check(tree, manifest)
    assert any("does take " + AS_OF_OPTION in problem for problem in problems)


@pytest.mark.parametrize(
    "reason",
    [
        "too short",
        "n/a but padded to be long enough to pass",
        "TODO: explain why this command has no cut",
        "FIXME write a real reason for this command",
    ],
)
def test_a_short_or_placeholder_reason_is_reported(reason: str) -> None:
    tree = {"cut": _command("cut", with_as_of=False)}
    assert check(tree, {"cut": {"time_free": reason}}), reason


def test_a_group_is_walked_to_its_leaves_and_paths_are_space_joined() -> None:
    tree = command_tree(_group(_command("one", with_as_of=False), _command("two", with_as_of=False)))
    assert set(tree) == {"one", "two"}


def _group_with_invocable_callback(*, with_as_of: bool) -> object:
    """A nested group whose callback runs without a subcommand, like `features`."""

    inner = typer.Typer()
    if with_as_of:

        @inner.callback(invoke_without_command=True)
        def group(as_of: str = typer.Option("", AS_OF_OPTION)) -> None:
            """A synthetic group that is also a command."""

    else:

        @inner.callback(invoke_without_command=True)
        def group() -> None:  # noqa: F811 - the two branches are exclusive
            """A synthetic group that is also a command but declares nothing."""

    @inner.command("leaf")
    def leaf() -> None:
        """A synthetic subcommand."""

    outer = typer.Typer()
    outer.add_typer(inner, name="grp")
    return get_command(outer)


def test_a_group_that_also_runs_as_a_command_is_recorded() -> None:
    """F2: `janus features --json` is a command, not just a container."""

    tree = command_tree(_group_with_invocable_callback(with_as_of=True))
    assert set(tree) == {"grp", "grp leaf"}

    problems = check(tree, {"grp": {"time_free": "a reason that is long enough to pass"}})
    assert any("grp" in problem and "does take " + AS_OF_OPTION in problem for problem in problems)


def test_a_group_without_options_of_its_own_is_still_a_command() -> None:
    """F2: the callback runs, so `janus grp` is a command path even with no options."""

    tree = command_tree(_group_with_invocable_callback(with_as_of=False))
    assert set(tree) == {"grp", "grp leaf"}


def test_a_group_claiming_as_of_without_the_option_is_reported() -> None:
    """Deleting `--as-of` from `features`/`calibration` must redden the check."""

    tree = command_tree(_group_with_invocable_callback(with_as_of=False))
    problems = check(tree, {"grp": {"as_of": AS_OF_OPTION}})
    assert any("grp" in problem and "no " + AS_OF_OPTION in problem for problem in problems)


class _Node:
    def __init__(self, params: object) -> None:
        self.params = params


@pytest.mark.parametrize(
    "node",
    [object(), _Node(None), _Node(42), _Node("abc"), _Node([object()])],
)
def test_an_unreadable_node_is_a_named_failure(node: object) -> None:
    """F3/AC8: something the checker cannot inspect must fail by name."""

    problems = check({"weird": node}, {"weird": {"time_free": "a reason that is long enough"}})
    assert problems == ["'weird': cannot be parsed as a command object (no 'params')"]


def test_the_check_is_cheap() -> None:
    """AC6: no store, no network, no fixtures — just the tree and a file."""

    import time

    started = time.monotonic()
    check_app(app)
    assert time.monotonic() - started < 2.0


def test_the_generator_reproduces_the_checked_in_manifest() -> None:
    """The reasons are generated from the tree, so the file cannot drift."""

    from scripts.gen_asof_manifest import build

    assert build() == load_manifest(MANIFEST_PATH)


def test_every_time_free_group_has_a_specific_reason() -> None:
    """F1: no time_free entry falls through to the generic default clause."""

    from scripts.gen_asof_manifest import WHY

    manifest = load_manifest(MANIFEST_PATH)
    missing = sorted(
        {
            path.split(" ")[0]
            for path, entry in manifest.items()
            if "time_free" in entry and path.split(" ")[0] not in WHY
        }
    )
    assert missing == []


def test_the_docs_name_the_manifest() -> None:
    """The rule and its executor must be findable from the same page."""

    docs = Path("docs/CLI.md").read_text(encoding="utf-8")
    assert "asof-manifest.json" in docs


SIX_GROUPS = ("thesis", "forecast", "review", "persona", "features", "beliefbench")

# The fence right after this phrase is the page's only machine-readable
# exception list; anchoring on the phrase rather than on the line break keeps
# the check independent of how the sentence wraps.
_EXCEPTION_ANCHOR = "reason in the manifest:\n\n```"


def _documented_exceptions() -> list[str]:
    """The command paths in the page's fenced exception block, in order."""

    docs = Path("docs/CLI.md").read_text(encoding="utf-8")
    marker = "## `--as-of`, and what \"now\" means"
    section = docs.split(marker, 1)[1].split("\n## ", 1)[0]
    if _EXCEPTION_ANCHOR not in section:
        return []
    block = section.split(_EXCEPTION_ANCHOR, 1)[1].split("```", 1)[0]
    return [line.strip() for line in block.splitlines() if line.strip()]


def _six_group_exceptions() -> set[str]:
    """The manifest's `time_free` commands inside the six documented groups."""

    return {
        path
        for path, entry in load_manifest(MANIFEST_PATH).items()
        if "time_free" in entry and path.split(" ")[0] in SIX_GROUPS
    }


def test_the_docs_exception_list_matches_the_manifest() -> None:
    """#551: the page's exception list is checked against the manifest both ways.

    The page used to claim a single exception while the manifest had eight in the
    same six groups. A doc sentence that drifts is the same failure `#525` fixed
    for the rule itself, one layer up.
    """

    documented = _documented_exceptions()
    assert documented, "docs/CLI.md has no exception block under `--as-of`"
    assert set(documented) == _six_group_exceptions()


def test_every_documented_exception_names_a_command_the_manifest_knows() -> None:
    """A typo'd command in the page would otherwise pass the set comparison by
    making the comparison smaller on both sides."""

    manifest = load_manifest(MANIFEST_PATH)
    unknown = [path for path in _documented_exceptions() if path not in manifest]
    assert unknown == []
