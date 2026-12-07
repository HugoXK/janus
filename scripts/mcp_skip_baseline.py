#!/usr/bin/env python3
"""Refuse a new skip in the mcp-gated suite (#559 item 6).

`pytest.importorskip("mcp")` lets a file pass without running when the extra is
absent. The `mcp` CI job runs every gated file and passes its log here, so a
skip count above the documented baseline is a failing diff, not a silent pass.

Usage: ``scripts/mcp_skip_baseline.py mcp.log --baseline 5``.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SKIP_RE = re.compile(r"(\d+)\s+skipped")


def skipped_count(text: str) -> int | None:
    matches = SKIP_RE.findall(text)
    return int(matches[-1]) if matches else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--baseline", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        text = args.log.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"mcp skips: cannot read {args.log}: {exc}", file=sys.stderr)
        return 1
    count = skipped_count(text)
    if count is None:
        print(
            f"mcp skips: no 'N skipped' summary in {args.log}; "
            "the suite did not run to completion",
            file=sys.stderr,
        )
        return 1
    if count > args.baseline:
        print(
            f"mcp skips grew: {count} > documented baseline {args.baseline}; "
            "a new skip must be fixed, not baselined",
            file=sys.stderr,
        )
        return 1
    print(f"mcp skips: {count} (documented baseline {args.baseline})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
