#!/usr/bin/env python3
"""Regenerate `docs/asof-manifest.json` from the live Click tree (#525).

The manifest is data a reviewer reads, so it is generated rather than typed:
each `time_free` reason starts with what the command's own help says it does,
and then states why that is not a point-in-time view. That way a reason cannot
drift away from the command it describes without the regenerated file showing
it — the failure mode that produced the wrong `security history` reason.

Usage: ``python scripts/gen_asof_manifest.py [--check]``. ``--check`` writes
nothing and exits 1 when the checked-in file differs from what the tree yields.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

import typer.main  # noqa: E402

from janus.cli import app  # noqa: E402
from janus.dx.asof_manifest import (  # noqa: E402
    AS_OF_OPTION,
    MANIFEST_PATH,
    _option_names,
    command_tree,
)

# Why a command that does not take `--as-of` is nevertheless time-free, per
# group. The reason's first half comes from the command's own help text.
WHY = {
    "version": "it prints the installed version and reads no store at all",
    "demo": "it runs on a fixture store it creates and discards",
    "metrics": "it prints this process's counters and reads no store",
    "ingest": "it fetches an explicit window from a source and writes it; it selects no stored view",
    "serve": "the request that reaches it carries its own as_of",
    "schema": "it validates static metadata, which has no rows to cut",
    "config": "it reads and writes configuration, not store rows",
    "blob": "content-addressed storage is addressed by hash, not by instant",
    "mcp": "the MCP approval queue and caller namespaces are present-state work, not a time-sliced view",
    "security": "it shows every security-master row rather than one point-in-time view",
    "universe": "membership is current state rather than a historical view",
    "actions": "the action queue is acted on at its present state",
    "spans": "span bookkeeping reads the ledger whole, not at one instant",
    "audit": "the audit ledger is chained and checked as a whole; a cut would break the chain",
    "agent": "a plan carries its own per-step cut; approving one signs metadata, not a store view",
    "share": "the share workflow is present-state and each signed bundle carries its own snapshot",
    "team": "the workspace layout and caller stores are current state, not a time series",
    "regime": "it prints a static model card or evaluates supplied prices and forecasts; evaluate and drift accept an explicit --as-of cut",

    "gate": "it reports current CI state, which has no store instant",
    "entity": "the entity registry is current state rather than a time series",
    "retention": "it enforces age policy against the store, not against a reader",
    "dead-letter": "the dead-letter queue is present-state work, not a time-sliced view",
    "db": "it maintains the database files themselves",
    "keys": "the keyring is administrative state, not a store view",
    "forecast": "it fits, predicts, or settles from explicit inputs rather than selecting one store view",
    "review": "review reads or records settled rows that carry their own stamps; there is no separate view to cut",
    "thesis": "it recomputes the thesis lifecycle chain as a whole rather than selecting a view",
    "calibration": "it administers the calibrator rather than selecting a view",
    "exec": "it simulates forward from an explicit start, not from a cut",
    "persona": "personas carry no as-of column, so no view exists to select",
    "transcript": "transcripts are append-only records addressed by id",
    "model": "the model registry is current registrations with no as-of column",
    "bundle": "bundles are content-addressed packs, not a time-sliced view",
    "archive": "archive maintenance moves or verifies rows and bytes as an administrative act",
    "consensus": "consensus snapshots are imported as published records rather than selected as a view",
    "fx": "it records or resolves a published rate at the caller's instant rather than selecting a view",
    "eval": "evaluation reads the dataset it is handed; the cut belongs to the caller",
    "options": "it computes from explicit inputs rather than from a store view",
    "sentiment": "it imports supplied rows or scores supplied text rather than selecting a stored view",
    "short-interest": "it validates and stores one offline snapshot rather than selecting a view",
    "factors": "it takes its window from explicit arguments",
    "events": "it resolves supplied identifiers against stored records rather than selecting a view",
    "sources": "the source registry is current state rather than a time series",
    "macro": "it computes from explicit inputs rather than from a store view",
    "hierarchical": "it walks a supplied tree rather than a stored view",
    "fundamentals": "it computes from supplied statements rather than a view",
    "features": "it computes features from supplied arguments, or lists the append-only promotion ledger of recorded decisions rather than selecting a point-in-time view",
    "risk": "risk cards are current attestations; it validates or verifies a card rather than selecting a view",
    "portfolio": "it operates on supplied holdings rather than on a view",
    "release": "it signs, packs, or verifies release artifacts and reads no market store",
    "casefile": "case files are sealed bundles assembled from given ids, not a store view",
    "retrieve": "it indexes a supplied corpus or cites a stored chunk; the only cut is the explicit --as-of on search",
    "calendar": "the calendar is a static schedule, not store rows",
    "license": "it reports package metadata rather than store rows",
    "asof": "its instant is the required `when` argument, so no default view is selected",
    "brief": "it renders one brief on demand for the instant the caller names",
    "snapshot": "it snapshots the store at the instant the caller names",
    "citation": "it resolves one citation by id rather than selecting a view",
    "conformal": "it evaluates a conformal interval at the caller's instant",
    "report": "it renders one report for the instant the caller names",
    "quality": "it scores data quality at the caller's instant",
    "liquidity": "it computes liquidity at the caller's instant",
    "provenance": "it walks the provenance chain of a given id rather than a view",
    "counterfactual": "it records or replays one counterfactual by id rather than selecting a view",
    "migrate": "it migrates the database files themselves",
    "beliefbench": "it runs a benchmark pack the caller names",
}

DEFAULT_WHY = "it is an administrative or current-state operation with no point-in-time view"


def _first_sentence(node) -> str:
    help_text = getattr(node, "help", None) or ""
    first = help_text.strip().splitlines()[0].strip() if help_text.strip() else ""
    first = first.rstrip(".")
    if len(first) > 110:
        first = first[:107].rstrip() + "…"
    return first


def build() -> dict[str, dict[str, str]]:
    tree = command_tree(typer.main.get_command(app))
    manifest: dict[str, dict[str, str]] = {}
    for path in sorted(tree):
        node = tree[path]
        if AS_OF_OPTION in _option_names(node, path):
            manifest[path] = {"as_of": AS_OF_OPTION}
            continue
        top = path.split(" ")[0]
        why = WHY.get(top, DEFAULT_WHY)
        said = _first_sentence(node)
        reason = f"{said} — {why}" if said else f"{path}: {why}"
        manifest[path] = {"time_free": reason}
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail instead of writing")
    args = parser.parse_args()
    rendered = json.dumps(build(), indent=2, sort_keys=True) + "\n"
    target = Path(MANIFEST_PATH)
    if args.check:
        if not target.exists() or target.read_text(encoding="utf-8") != rendered:
            print(f"{target} is stale; run scripts/gen_asof_manifest.py", file=sys.stderr)
            return 1
        return 0
    target.write_text(rendered, encoding="utf-8")
    print(f"wrote {target} ({len(json.loads(rendered))} entries)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
