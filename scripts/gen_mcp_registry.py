#!/usr/bin/env python
"""Generate the MCP tool table in ``docs/MCP.md`` from the declared registry.

Adding a tool is one new file under ``core/janus/mcp/tools/`` plus
``python scripts/gen_mcp_registry.py --write``. The checked-in table is a mirror,
not a source: ``--check`` exits non-zero when it drifts (#299).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from janus.mcp.registry import ToolRegistry, ToolSpec, load_registry

BEGIN = "<!-- BEGIN GENERATED: mcp-tools -->"
END = "<!-- END GENERATED: mcp-tools -->"
DEFAULT_DOCS = Path(__file__).resolve().parents[1] / "docs" / "MCP.md"


def _as_of_cell(tool: ToolSpec) -> str:
    """The declared temporal contract; a deliberate ``none`` carries its reason (#511)."""

    if tool.as_of == "none":
        return f"none: {tool.as_of_note}"
    return tool.as_of


def render(registry: ToolRegistry) -> str:
    """Render the block, banner first, so a hand edit is obvious in review."""

    lines = [
        BEGIN,
        "<!-- Generated from core/janus/mcp/tools/ by scripts/gen_mcp_registry.py;",
        "     do not edit this table by hand. Add a tool file, then run --write. -->",
        "",
        "| Tool | as_of | Purpose |",
        "| --- | --- | --- |",
    ]
    lines.extend(
        f"| `{tool.name}` | {_as_of_cell(tool)} | {tool.description} |"
        for tool in registry.tools
    )
    lines.append(END)
    return "\n".join(lines)


def replace_block(text: str, block: str) -> str:
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise ValueError(
            f"docs must contain exactly one {BEGIN} and one {END} marker pair"
        )
    start = text.index(BEGIN)
    end = text.index(END) + len(END)
    return text[:start] + block + text[end:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite the table")
    parser.add_argument(
        "--check", action="store_true", help="exit non-zero when the table drifts"
    )
    parser.add_argument("--docs", type=Path, default=DEFAULT_DOCS)
    args = parser.parse_args(argv)
    if args.write == args.check:
        parser.error("pass exactly one of --write or --check")
    text = args.docs.read_text(encoding="utf-8")
    try:
        updated = replace_block(text, render(load_registry()))
    except ValueError as exc:
        print(f"{args.docs}: {exc}", file=sys.stderr)
        return 2
    if args.write:
        args.docs.write_text(updated, encoding="utf-8")
        return 0
    if updated == text:
        return 0
    print(
        f"{args.docs}: generated MCP tool table is stale; "
        "run `python scripts/gen_mcp_registry.py --write`",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
