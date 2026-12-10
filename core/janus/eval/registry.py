"""Versioned scenario-pack registry and a multi-pack leaderboard builder (#739).

A pack registry is a manifest of manifests: it names a pack, its version, its
kind (``synthetic``, ``real`` or ``holdout``), the licence posture of the file,
and the run manifest that makes a score reproducible. The verifier loads the
pack, checks the identity fields, and refuses a registry that mixes the three
kinds into one ranking.

The leaderboard is generated from those manifests, one section per pack. A pack
with no run manifest is listed as excluded with a reason, never scored as zero,
and the synthetic/real/holdout sections are never combined into one table.
Nothing here writes outside ``--out``, reads a clock, or fetches a pack.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .beliefbench import (
    BeliefBenchPackError,
    load_pack,
    pack_sha256,
)
from .leaderboard import (
    LeaderboardError,
    load_manifest,
    render_leaderboard,
    verify_manifest,
)

REGISTRY_SCHEMA_VERSION = 1
KINDS = ("synthetic", "real", "holdout")


class RegistryError(ValueError):
    """A registry entry is missing, malformed, or internally inconsistent."""


@dataclass(frozen=True)
class PackEntry:
    id: str
    version: str
    kind: str
    pack: Path
    manifest: Path | None
    licence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "kind": self.kind,
            "pack": str(self.pack),
            "manifest": str(self.manifest) if self.manifest is not None else None,
            "licence": self.licence,
        }


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(f"registry {label} must be a non-empty string")
    return value.strip()


def _path(root: Path, value: Any, label: str) -> Path:
    text = _text(value, label)
    target = Path(text)
    return target if target.is_absolute() else (root / target)


def load_registry(path: str | Path) -> list[PackEntry]:
    """Read and validate a registry file, resolving paths against its parent."""

    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RegistryError(f"cannot read registry {target}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RegistryError(f"registry {target} is not valid JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise RegistryError(f"registry {target} must be a JSON object")
    schema = payload.get("schema_version")
    if schema != REGISTRY_SCHEMA_VERSION:
        raise RegistryError(
            f"registry {target} has schema {schema!r}; this tool reads "
            f"schema {REGISTRY_SCHEMA_VERSION}"
        )
    rows = payload.get("packs")
    if not isinstance(rows, list) or not rows:
        raise RegistryError(f"registry {target} has no packs")
    root = target.parent
    entries: list[PackEntry] = []
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise RegistryError(f"registry pack {index} is not an object")
        kind = _text(row.get("kind"), f"packs[{index}].kind")
        if kind not in KINDS:
            raise RegistryError(
                f"registry pack {index} kind is {kind!r}; choose from {', '.join(KINDS)}"
            )
        entry = PackEntry(
            id=_text(row.get("id"), f"packs[{index}].id"),
            version=_text(row.get("version"), f"packs[{index}].version"),
            kind=kind,
            pack=_path(root, row.get("pack"), f"packs[{index}].pack"),
            manifest=(
                None
                if row.get("manifest") in (None, "")
                else _path(root, row.get("manifest"), f"packs[{index}].manifest")
            ),
            licence=_text(row.get("licence"), f"packs[{index}].licence"),
        )
        key = (entry.id, entry.version)
        if key in seen:
            raise RegistryError(
                f"registry lists {entry.id} {entry.version} twice; a registry is a set"
            )
        seen.add(key)
        entries.append(entry)
    return entries


def verify_entry(entry: PackEntry) -> dict[str, Any]:
    """Load one pack and verify it against its declared identity and manifest.

    The returned ``status`` is ``ok`` only when the pack loads under its kind
    and, when a manifest is named, describes exactly this pack. A missing
    manifest is a distinct ``manifest_missing`` state for a pack that is listed
    but not yet publishable; it is not a zero score.
    """

    bench = load_pack(
        entry.pack,
        allow_holdout=entry.kind == "holdout",
        allow_external=entry.kind == "real",
    )
    if bench.pack_id != entry.id:
        raise RegistryError(
            f"registry id {entry.id!r} does not match pack_id {bench.pack_id!r} "
            f"in {entry.pack}"
        )
    if bench.version != entry.version:
        raise RegistryError(
            f"registry version {entry.version!r} does not match pack version "
            f"{bench.version!r} for {entry.id}"
        )
    if entry.kind == "holdout" and bench.split != "holdout":
        raise RegistryError(
            f"registry marks {entry.id} holdout but the pack split is {bench.split!r}"
        )
    if entry.kind != "holdout" and bench.split == "holdout":
        raise RegistryError(
            f"registry marks {entry.id} {entry.kind} but the pack split is holdout"
        )
    result: dict[str, Any] = {
        "id": entry.id,
        "version": entry.version,
        "kind": entry.kind,
        "scenarios": len(bench),
        "pack_sha256": pack_sha256(entry.pack),
        "pack_path": str(entry.pack),
        "licence": entry.licence,
        "status": "ok",
        "bench": bench,
    }
    if entry.manifest is None:
        result["status"] = "manifest_missing"
        result["reason"] = "no run manifest is recorded for this pack"
        return result
    manifest = load_manifest(entry.manifest)
    verify_manifest(
        entry.pack, bench, manifest, manifest_path=entry.manifest
    )
    result["manifest"] = manifest
    result["manifest_path"] = str(entry.manifest)
    return result


def verify_registry(entries: list[PackEntry]) -> list[dict[str, Any]]:
    """Verify every entry; a failure names the entry instead of aborting silently."""

    results = []
    for entry in entries:
        try:
            results.append(verify_entry(entry))
        except (RegistryError, BeliefBenchPackError, LeaderboardError) as exc:
            results.append(
                {
                    "id": entry.id,
                    "version": entry.version,
                    "kind": entry.kind,
                    "status": "refused",
                    "reason": str(exc),
                }
            )
    return results


def public_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """A JSON-safe verification row: the loaded pack object stays internal."""

    return {key: value for key, value in result.items() if key != "bench"}


def render_registry_leaderboard(results: list[dict[str, Any]]) -> str:
    """One section per pack, grouped by kind; never a cross-kind ranking."""

    lines = [
        "# Janus pack leaderboard",
        "",
        "Generated from a pack registry and the run manifest of each pack. Every",
        "row names its pack, version, kind, scenario count and licence. Synthetic,",
        "real-data and holdout packs are separate sections and are never combined",
        "into one ranking; a score from one kind is not comparable with another.",
        "",
        "A pack with no manifest, or one whose manifest does not describe it, is",
        "listed as excluded with the reason. It is not scored as zero.",
        "",
        "## Registry",
        "",
        "| kind | pack | version | scenarios | status | licence |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in results:
        lines.append(
            f"| `{item['kind']}` | `{item['id']}` | `{item['version']}` | "
            f"{item.get('scenarios', '—')} | `{item['status']}` | "
            f"{item.get('licence', '—')} |"
        )
    for kind in KINDS:
        group = [item for item in results if item["kind"] == kind]
        if not group:
            continue
        lines.extend(["", f"## {kind} packs", ""])
        for item in group:
            blocked = item["status"] != "ok"
            lines.append(f"### {item['id']} {item['version']}")
            lines.append("")
            if blocked:
                lines.append(
                    f"Excluded: `{item['status']}` — {item.get('reason', 'not scored')}."
                )
                lines.append("")
                continue
            bench = item["bench"]
            manifest = item["manifest"]
            lines.append(
                render_leaderboard(
                    bench,
                    manifest,
                    pack_path=_pack_path(item),
                    manifest_path=item["manifest_path"],
                ).split("\n", 1)[1]
            )
    return "\n".join(lines).rstrip() + "\n"


def _pack_path(item: Mapping[str, Any]) -> str:
    """The path is carried separately from ``_public`` so the table stays JSON-safe."""

    value = item.get("pack_path")
    if not isinstance(value, str):
        raise RegistryError("verified entry is missing its pack path")
    return value


def write_registry_leaderboard(out: str | Path, results: list[dict[str, Any]]) -> Path:
    target = Path(out)
    body = render_registry_leaderboard(results)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return target
