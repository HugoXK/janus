"""Every MCP tool declares its temporal contract (#511).

The registry used to carry ``name``, ``scope``, ``description`` and ``order`` and
said nothing about time, so a read tool could ship without ``as_of`` and every
gate stayed green. These tests make the declaration mandatory and compare it with
the wrapper it names, so the hole fails a build instead of a review.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from janus.mcp import registry as registry_module
from janus.mcp.registry import AS_OF_VALUES, RegistryError, ToolSpec, load_registry

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "core" / "janus" / "mcp" / "server.py"


def _payload(
    name: str = "janus_alpha",
    *,
    as_of: str | None = None,
    note: str | None = None,
) -> bytes:
    lines = [f'name = "{name}"', 'scope = "read"']
    if as_of is not None:
        lines.append(f'as_of = "{as_of}"')
    if note is not None:
        lines.append(f'as_of_note = "{note}"')
    lines.extend(['description = "x"', "order = 0", ""])
    return "\n".join(lines).encode("utf-8")


def _wrapper_parameters() -> dict[str, tuple[str, ...]]:
    """Parameter names of the ``janus_*`` wrappers defined in ``server.py``."""

    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    found: dict[str, tuple[str, ...]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("janus_"):
            positional = node.args.posonlyargs + node.args.args
            found[node.name] = tuple(
                argument.arg for argument in (*positional, *node.args.kwonlyargs)
            )
    return found


def assert_contract_matches_wrappers(
    specs: tuple[ToolSpec, ...] | list[ToolSpec],
    wrappers: dict[str, tuple[str, ...]],
) -> None:
    """A read tool that declares a cut must be able to receive one."""

    problems = []
    for spec in specs:
        if spec.scope != "read" or spec.as_of == "none":
            continue
        parameters = wrappers.get(spec.name)
        if parameters is None:
            problems.append(f"{spec.name}: declared as_of={spec.as_of!r} but no wrapper exists")
        elif "as_of" not in parameters:
            problems.append(
                f"{spec.name}: declared as_of={spec.as_of!r} but the wrapper takes no as_of"
            )
    if problems:
        raise AssertionError("; ".join(problems))


def test_every_tool_states_a_known_temporal_contract() -> None:
    registry = load_registry()
    assert len(registry.tools) == 38
    for tool in registry.tools:
        assert tool.as_of in AS_OF_VALUES, tool.name
        if tool.as_of == "none":
            assert tool.as_of_note.strip(), f"{tool.name}: as_of = 'none' needs a note"
        else:
            assert not tool.as_of_note, f"{tool.name}: only 'none' explains itself"


@pytest.mark.parametrize("value", ["required", "optional", "none"])
def test_parse_accepts_each_temporal_value(value: str) -> None:
    spec = registry_module._parse(
        "janus_alpha.toml", _payload(as_of=value, note="why not" if value == "none" else None)
    )
    assert spec.as_of == value
    assert spec.as_of_note == ("why not" if value == "none" else "")


def test_parse_refuses_a_missing_temporal_field() -> None:
    with pytest.raises(RegistryError) as caught:
        registry_module._parse("janus_alpha.toml", _payload())
    assert "janus_alpha.toml" in str(caught.value)
    assert "as_of" in str(caught.value)


def test_parse_refuses_an_unknown_temporal_value() -> None:
    with pytest.raises(RegistryError) as caught:
        registry_module._parse("janus_alpha.toml", _payload(as_of="sometimes"))
    message = str(caught.value)
    assert "janus_alpha.toml" in message
    assert "sometimes" in message


@pytest.mark.parametrize("note", [None, "", "   "])
def test_parse_refuses_none_without_a_note(note: str | None) -> None:
    with pytest.raises(RegistryError) as caught:
        registry_module._parse("janus_alpha.toml", _payload(as_of="none", note=note))
    message = str(caught.value)
    assert "janus_alpha.toml" in message
    assert "as_of_note" in message


def test_every_read_wrapper_can_receive_the_cut_it_declares() -> None:
    assert_contract_matches_wrappers(load_registry().tools, _wrapper_parameters())


def test_the_contract_check_names_a_planted_mismatch() -> None:
    planted = ToolSpec(
        name="janus_fixture",
        scope="read",
        description="x",
        order=99,
        as_of="required",
        as_of_note="",
    )
    with pytest.raises(AssertionError) as caught:
        assert_contract_matches_wrappers([planted], {"janus_fixture": ("limit",)})
    message = str(caught.value)
    assert "janus_fixture" in message
    assert "as_of" in message


def test_parse_refuses_a_note_where_no_excuse_is_needed() -> None:
    """A note is only read for ``none``; silently ignoring one would mislead."""

    with pytest.raises(RegistryError) as caught:
        registry_module._parse(
            "janus_alpha.toml", _payload(as_of="required", note="because")
        )
    message = str(caught.value)
    assert "janus_alpha.toml" in message
    assert "as_of_note" in message
