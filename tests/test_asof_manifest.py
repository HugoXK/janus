"""#525: the `--as-of` rule in `docs/CLI.md` gets an executor.

The manifest is data, the checker is a pure function, and these tests feed the
checker both the real Typer tree and synthetic Click commands. A check that
only ever runs against today's tree proves it is not red *today*; AC5 asks for
proof that it goes red at all.
"""

from __future__ import annotations

from pathlib import Path

import click
import typer.main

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


def _group(*commands: click.Command) -> click.Group:
    group = click.Group("root")
    for command in commands:
        group.add_command(command)
    return group


def _command(name: str, *, with_as_of: bool) -> click.Command:
    params = [click.Option([AS_OF_OPTION])] if with_as_of else []
    return click.Command(name, params=params)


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


def test_a_short_or_placeholder_reason_is_reported() -> None:
    tree = {"cut": _command("cut", with_as_of=False)}
    for reason in ("too short", "n/a but padded to be long enough to pass"):
        problems = check(tree, {"cut": {"time_free": reason}})
        assert problems, reason


def test_a_group_is_walked_to_its_leaves_and_paths_are_space_joined() -> None:
    tree = command_tree(_group(_command("one", with_as_of=False), click.Command("two")))
    assert set(tree) == {"one", "two"}


def test_the_check_is_cheap() -> None:
    """AC6: no store, no network, no fixtures — just the tree and a file."""

    import time

    started = time.monotonic()
    check_app(app)
    assert time.monotonic() - started < 2.0


def test_the_docs_name_the_manifest() -> None:
    """The rule and its executor must be findable from the same page."""

    docs = Path("docs/CLI.md").read_text(encoding="utf-8")
    assert "asof-manifest.json" in docs
