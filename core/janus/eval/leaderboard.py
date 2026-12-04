"""The static leaderboard artefact (#222).

A leaderboard is a *publication-shaped* Markdown file: one row per baseline from
:func:`janus.eval.baselines.run_baselines`, the exact inputs it was scored on, and
the caveats that make the number readable. Generating it is engineering;
publishing it is an Owner decision about public exposure, so this module writes
a file at ``--out`` and stops there — it never touches ``docs/`` and has no
network path.

Determinism is the point: the same pack and the same manifest must produce the
same bytes on every run, or a reader cannot tell whether a number changed or the
tool did. Nothing here reads a clock, a random seed that is not fixed by the
harness, or the environment.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .baselines import run_baselines
from .beliefbench import (
    ANSWER_IN_EVIDENCE,
    ANSWER_IN_QUESTION,
    MANIFEST_SCHEMA_VERSION,
    OVERLAPPING_CONFLICT,
    POST_AS_OF_IMPORT,
    BeliefBench,
    contamination_report,
    pack_sha256,
)


class LeaderboardError(ValueError):
    """A leaderboard input is missing, malformed, or describes another pack."""


#: The four single-pack contamination conditions from #221, with the plain
#: reading of each. The condition names are the code's own constants, so the
#: artefact cannot rename a rule the harness enforces.
CAVEATS: tuple[tuple[str, str], ...] = (
    (
        ANSWER_IN_EVIDENCE,
        "the resolution value's normalized text appears inside an evidence entry",
    ),
    (
        ANSWER_IN_QUESTION,
        "the question contains the resolution word or the numeric answer before "
        "its question mark",
    ),
    (
        OVERLAPPING_CONFLICT,
        "two scenarios share an entity and metric, their resolution windows "
        "overlap, and they disagree",
    ),
    (
        POST_AS_OF_IMPORT,
        "the evidence cites a document observed after the scenario's as_of",
    ),
)

NOT_ADVICE = (
    "Not investment advice. No return promise: a baseline score on a fixed "
    "scenario pack is not a forecast of returns, and it is not comparable with a "
    "score measured on a different pack."
)

#: The table columns, in the order they are rendered.
COLUMNS = ("n", "brier", "log_loss", "ece", "directional_accuracy", "citation_coverage")


def load_manifest(path: str | Path) -> dict[str, Any]:
    """Read a #221 manifest, naming the file when it is missing or unreadable."""

    target = Path(path)
    try:
        body = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise LeaderboardError(
            f"manifest {target} does not exist; a published number must carry "
            "the record that makes it reproducible"
        ) from exc
    except OSError as exc:
        raise LeaderboardError(f"manifest {target} is unreadable ({exc})") from exc
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LeaderboardError(f"manifest {target} is not valid JSON ({exc})") from exc
    if not isinstance(payload, dict) or not payload:
        raise LeaderboardError(f"manifest {target} must be a non-empty JSON object")
    return payload


def verify_manifest(
    pack_path: str | Path,
    bench: BeliefBench,
    manifest: dict[str, Any],
    *,
    manifest_path: str | Path,
) -> None:
    """Refuse a manifest that does not describe this exact pack.

    A manifest is the record a published score rests on; one that names another
    pack, another scenario count, or a schema this tool cannot read would make
    the artefact claim provenance it does not have.
    """

    recorded = manifest.get("pack_sha256")
    actual = pack_sha256(pack_path)
    if recorded != actual:
        raise LeaderboardError(
            f"manifest {manifest_path} records pack_sha256 {recorded!r}, but "
            f"{pack_path} has {actual}; the manifest does not describe this pack"
        )
    count = manifest.get("scenario_count")
    if count != len(bench):
        raise LeaderboardError(
            f"manifest {manifest_path} records {count!r} scenarios, but "
            f"{pack_path} has {len(bench)}"
        )
    schema = manifest.get("manifest_schema_version")
    if schema != MANIFEST_SCHEMA_VERSION:
        raise LeaderboardError(
            f"manifest {manifest_path} has schema {schema!r}; this tool reads "
            f"schema {MANIFEST_SCHEMA_VERSION}"
        )


def _format(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _table(reports: dict[str, Any]) -> list[str]:
    header = "| baseline | " + " | ".join(COLUMNS) + " |"
    rule = "| --- | " + " | ".join("---" for _ in COLUMNS) + " |"
    lines = [header, rule]
    for name in sorted(reports):
        report = reports[name]
        cells = [
            _format(getattr(report, column)) if column != "n" else str(report.n)
            for column in COLUMNS
        ]
        lines.append(f"| `{name}` | " + " | ".join(cells) + " |")
    return lines


def render_leaderboard(
    bench: BeliefBench,
    manifest: dict[str, Any],
    *,
    pack_path: str | Path,
    manifest_path: str | Path,
) -> str:
    """Render the artefact as Markdown. Pure: no writes, no clock, no network."""

    verify_manifest(pack_path, bench, manifest, manifest_path=manifest_path)
    # The artefact prints "a pack with any hit is refused before a score is
    # produced", so the refusal belongs here and not only in load_pack: this
    # function is public and pure, and a caller that loaded the pack with
    # enforce_contamination=False would otherwise get a table under a sentence
    # claiming the pack was refused (#437 B1).
    hits = contamination_report(bench)
    if hits:
        shown = "; ".join(
            f"{hit.condition} on {hit.scenario_id} at {hit.field}" for hit in hits[:3]
        )
        remainder = "" if len(hits) <= 3 else f" (+{len(hits) - 3} more)"
        raise LeaderboardError(
            f"pack {bench.pack_id} has {len(hits)} structural contamination "
            f"hit(s): {shown}{remainder}; a pack with any hit is refused before "
            "a score is produced"
        )
    reports = run_baselines(bench)
    manifest_digest = hashlib.sha256(Path(manifest_path).read_bytes()).hexdigest()
    harness = manifest.get("harness") or {}
    harness_parts = [
        f"cli `{harness.get('cli_version', 'unknown')}`",
        f"beliefbench.py `{harness.get('beliefbench_sha256', 'unknown')}`",
        f"baselines.py `{harness.get('baselines_sha256', 'unknown')}`",
    ]
    lines = [
        f"# Janus leaderboard — {bench.pack_id}",
        "",
        "One row per baseline, measured on the scenario pack named below. The",
        "manifest is the record that makes these numbers reproducible; a score",
        "without one is not comparable with any other run.",
        "",
        "## Inputs",
        "",
        f"- pack id: `{bench.pack_id}` version `{bench.version}` split "
        f"`{bench.split}`",
        f"- pack sha256: `{manifest['pack_sha256']}`",
        f"- scenarios: {len(bench)}",
        f"- subset rule: {manifest.get('subset_rule', 'unrecorded')}",
        f"- manifest: `{Path(manifest_path).name}` sha256 `{manifest_digest}`",
        f"- harness: {', '.join(harness_parts)}",
        f"- structural contamination scan: {len(hits)} hit(s); a pack with any "
        "hit is refused before a score is produced",
        "",
        "## Baselines",
        "",
        *_table(reports),
        "",
        "## Caveats",
        "",
        "A leaderboard without its caveats is a marketing page. This artefact",
        "reports a score on a fixed pack whose answers were checked against four",
        "structural contamination conditions — not against every way an answer",
        "can leak. A paraphrase, a derived number, or knowledge inside a model's",
        "training data is not detected here, and no rule can be written that",
        "detects them all.",
        "",
    ]
    for index, (condition, reading) in enumerate(CAVEATS, start=1):
        lines.append(f"{index}. **{condition}** — {reading}.")
    lines.extend(
        [
            "",
            "The subset rule in force is recorded above; a score measured under a",
            "different rule is a different number and is not comparable.",
            "",
            "## Advice",
            "",
            NOT_ADVICE,
            "",
        ]
    )
    return "\n".join(lines)


def write_leaderboard(
    out_path: str | Path,
    bench: BeliefBench,
    manifest: dict[str, Any],
    *,
    pack_path: str | Path,
    manifest_path: str | Path,
) -> Path:
    """Render and write the artefact, returning the path that was written."""

    target = Path(out_path)
    text = render_leaderboard(
        bench,
        manifest,
        pack_path=pack_path,
        manifest_path=manifest_path,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    # A hidden temporary next to the target plus os.replace: a failing write
    # leaves the previous artefact (or none), never a truncated publication —
    # the same guarantee the render half already gives for bad inputs.
    temporary = target.with_name(f".{target.name}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise LeaderboardError(f"could not write {target}: {exc}") from exc
    return target
