"""The `--as-of` manifest, and the check that keeps it honest (#525).

``docs/CLI.md`` states the rule: every command that selects a point-in-time
view takes ``--as-of``, and the two documented exceptions are the only ones.
A rule with no executor is a wish, so this module turns it into data
(``docs/asof-manifest.json``) and a pure function that compares that data with
the real Click tree.

The checker is deliberately independent of Typer: it takes any object that
looks like a Click group (``.commands``) or command (``.params``), so the same
code can be exercised with synthetic commands in tests as well as with the
live ``app``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MANIFEST_PATH = Path("docs/asof-manifest.json")
AS_OF_OPTION = "--as-of"
MIN_REASON = 20
PLACEHOLDERS = ("todo", "fixme", "n/a")


def _subcommands(cmd: Any) -> dict[str, Any]:
    """Children of a group, by name; empty for a leaf.

    ``isinstance(cmd, click.Group)`` is not usable here: Typer may vendor its
    own Click, so the live tree's group class is not the one imported by the
    checker. Duck typing on ``commands`` avoids depending on which module the
    class came from — which is exactly what a manifest check should not care
    about.
    """

    commands = getattr(cmd, "commands", None)
    return commands if isinstance(commands, dict) else {}


class UnparseableCommand(Exception):
    """A node the checker cannot read as a Click command object."""

    def __init__(self, path: str) -> None:
        super().__init__(f"{path!r}: cannot be parsed as a command object (no 'params')")
        self.path = path


def _params(cmd: Any, path: str) -> tuple[Any, ...]:
    """The node's declared parameters, or a named failure.

    An object without ``params`` is not a command we understand, and treating it
    as "declares no options" would silently pass a `time_free` entry for
    something the checker never inspected — the opposite of what this gate is
    for (AC8). The same applies to ``params`` that cannot be iterated, or whose
    members are not Click parameters: a node is only readable if every part of
    it is.
    """

    params = getattr(cmd, "params", None)
    if params is None or isinstance(params, (str, bytes)):
        raise UnparseableCommand(path)
    try:
        values = tuple(params)
    except TypeError as exc:
        raise UnparseableCommand(path) from exc
    for param in values:
        if not hasattr(param, "opts"):
            raise UnparseableCommand(path)
    return values


def _option_names(cmd: Any, path: str = "") -> set[str]:
    names: set[str] = set()
    for param in _params(cmd, path):
        names.update(getattr(param, "opts", ()) or ())
    return names


def _records_its_own_invocation(cmd: Any) -> bool:
    """A group whose callback runs as a command is also a command.

    ``features`` and ``calibration`` are groups *and* commands: Typer's
    ``invoke_without_command`` callback is what ``docs/CLI.md`` invokes as
    ``janus features --json``. A walk that stops at the first node with children
    would lose them, so every non-root invocable group gets an entry under its
    own path — whether or not its callback declares an option. The entry is the
    path a user can actually type, which is the one thing the docs promise.
    """

    return bool(getattr(cmd, "invoke_without_command", False))


def command_tree(root: Any) -> dict[str, Any]:
    """Every command path in ``root``, space-joined, mapped to the command.

    Leaves are commands; a group whose callback runs without a subcommand is
    also a command and is recorded in addition to its children.
    """

    tree: dict[str, Any] = {}

    def walk(cmd: Any, prefix: tuple[str, ...]) -> None:
        path = " ".join(prefix)
        children = _subcommands(cmd)
        if children:
            if prefix and _records_its_own_invocation(cmd):
                tree[path] = cmd
            for name, child in children.items():
                walk(child, prefix + (name,))
            return
        tree[path] = cmd

    walk(root, ())
    return tree


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, dict[str, str]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object keyed by command path")
    return data


def _entry_problems(path: str, entry: Any) -> list[str]:
    if not isinstance(entry, dict):
        return [f"{path!r}: entry must be an object"]
    kinds = [key for key in ("as_of", "time_free") if key in entry]
    if len(kinds) != 1:
        return [f"{path!r}: exactly one of 'as_of' or 'time_free' is required"]
    if "as_of" in entry:
        if entry["as_of"] != AS_OF_OPTION:
            return [f"{path!r}: 'as_of' must be {AS_OF_OPTION!r}, not {entry['as_of']!r}"]
        return []
    reason = entry["time_free"]
    if not isinstance(reason, str):
        return [f"{path!r}: 'time_free' reason must be a string"]
    stripped = reason.strip()
    if len(stripped) < MIN_REASON:
        return [f"{path!r}: 'time_free' reason is shorter than {MIN_REASON} characters"]
    lowered = stripped.lower()
    for word in PLACEHOLDERS:
        if word in lowered:
            return [f"{path!r}: 'time_free' reason contains the placeholder {word!r}"]
    return []


def check(tree: dict[str, Any], manifest: dict[str, dict[str, str]]) -> list[str]:
    """Every disagreement between the command tree and the manifest.

    Both directions matter: a command missing from the manifest is a new
    command that skipped the rule, and a manifest path with no command is a
    rename or a deletion that the manifest still believes in.
    """

    problems: list[str] = []
    for path in sorted(set(tree) - set(manifest)):
        problems.append(f"{path!r}: command exists but has no manifest entry")
    for path in sorted(set(manifest) - set(tree)):
        problems.append(f"{path!r}: manifest entry has no command (renamed or removed?)")

    for path in sorted(set(tree) & set(manifest)):
        entry = manifest[path]
        problems.extend(_entry_problems(path, entry))
        if not isinstance(entry, dict):
            continue
        try:
            options = _option_names(tree[path], path)
        except UnparseableCommand as exc:
            problems.append(str(exc))
            continue
        if "as_of" in entry and AS_OF_OPTION not in options:
            problems.append(
                f"{path!r}: manifest says 'as_of' but the command has no {AS_OF_OPTION} option"
            )
        if "time_free" in entry and AS_OF_OPTION in options:
            problems.append(
                f"{path!r}: manifest says 'time_free' but the command does take {AS_OF_OPTION}"
            )
    return problems


def check_app(app: Any, path: Path = MANIFEST_PATH) -> list[str]:
    """The check against a live Typer app and the checked-in manifest."""

    import typer.main

    return check(command_tree(typer.main.get_command(app)), load_manifest(path))
