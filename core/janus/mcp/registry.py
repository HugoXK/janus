"""The declared MCP tool registry (#299).

One tool is one TOML file under ``janus/mcp/tools/``; this module is the only
reader. ``auth.TOOL_SCOPES``, ``server.TOOLS`` and the table in ``docs/MCP.md``
are all derived from it, so adding a tool is one new file plus one generator
run — never a five-list hand edit that collides at the same append point.

Files are read through :mod:`importlib.resources`, so the source tree and an
installed wheel behave the same.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
import tomllib

SCOPES = frozenset({"read", "write", "admin"})
# Every tool states its temporal contract: whether a cut is mandatory, optional,
# or absent with a reason. A read tool that cannot honour ``as_of`` used to be
# invisible here, which is how the ``as_of`` rule was enforced by memory (#511).
AS_OF_VALUES = frozenset({"required", "optional", "none"})
FIELDS = ("name", "scope", "as_of", "description", "order")


class RegistryError(ValueError):
    """A registry file is unreadable, incomplete, or contradicts another file."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    scope: str
    description: str
    order: int
    as_of: str
    as_of_note: str = ""


@dataclass(frozen=True)
class ToolRegistry:
    tools: tuple[ToolSpec, ...]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools)

    @property
    def scopes(self) -> dict[str, str]:
        return {tool.name: tool.scope for tool in self.tools}


def _parse(filename: str, payload: bytes) -> ToolSpec:
    try:
        data = tomllib.loads(payload.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise RegistryError(f"{filename}: not valid TOML ({exc})") from exc
    missing = [field for field in FIELDS if field not in data]
    if missing:
        raise RegistryError(f"{filename}: missing field(s) {', '.join(missing)}")
    name = str(data["name"])
    scope = str(data["scope"])
    description = str(data["description"]).strip()
    if name != filename.removesuffix(".toml"):
        raise RegistryError(f"{filename}: name {name!r} must match the file name")
    if scope not in SCOPES:
        raise RegistryError(f"{filename}: scope must be one of {sorted(SCOPES)}, got {scope!r}")
    as_of = str(data["as_of"])
    if as_of not in AS_OF_VALUES:
        raise RegistryError(
            f"{filename}: as_of must be one of {sorted(AS_OF_VALUES)}, got {as_of!r}"
        )
    note = data.get("as_of_note", "")
    if not isinstance(note, str):
        raise RegistryError(f"{filename}: as_of_note must be a string")
    note = note.strip()
    if as_of == "none" and not note:
        raise RegistryError(
            f'{filename}: as_of = "none" requires a non-empty as_of_note saying why'
        )
    if as_of != "none" and note:
        raise RegistryError(
            f'{filename}: as_of_note is only read when as_of = "none", got as_of = {as_of!r}'
        )
    if not description:
        raise RegistryError(f"{filename}: description must not be empty")
    if not isinstance(data["order"], int):
        raise RegistryError(f"{filename}: order must be an integer")
    return ToolSpec(
        name=name,
        scope=scope,
        description=description,
        order=int(data["order"]),
        as_of=as_of,
        as_of_note=note,
    )


def _read_tools() -> tuple[ToolSpec, ...]:
    root = resources.files("janus.mcp").joinpath("tools")
    if not root.is_dir():
        raise RegistryError("janus/mcp/tools is missing from the installed package")
    specs = [
        _parse(entry.name, entry.read_bytes())
        for entry in sorted(root.iterdir(), key=lambda item: item.name)
        if entry.name.endswith(".toml")
    ]
    if not specs:
        raise RegistryError("janus/mcp/tools declares no tool")
    names = [spec.name for spec in specs]
    if len(set(names)) != len(names):
        duplicates = sorted({name for name in names if names.count(name) > 1})
        raise RegistryError(f"duplicate tool names: {duplicates}")
    # Order values may repeat: two branches that each append a tool will pick the
    # same next number, and a collision there must not become a hand-merge.
    return tuple(sorted(specs, key=lambda spec: (spec.order, spec.name)))


@lru_cache(maxsize=1)
def load_registry() -> ToolRegistry:
    """Read and validate every tool file once per process."""

    return ToolRegistry(tools=_read_tools())


def diff_tool_sets(expected: set[str], actual: set[str], *, kind: str = "tool") -> str:
    """Name what is missing or extra so a contributor knows what to add."""

    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if not missing and not extra:
        return ""
    parts = []
    if missing:
        parts.append(f"missing {kind}(s): {', '.join(missing)}")
    if extra:
        parts.append(f"extra {kind}(s): {', '.join(extra)}")
    return "; ".join(parts)
