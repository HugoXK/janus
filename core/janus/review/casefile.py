"""Research case files: a store-backed, multi-entity as-of archive (#146).

One ``as_of`` freezes several entities straight from the store: their published
reports, the debriefs behind their forecasts, the source-span citation of every
evidence row, and a snapshot reference per entity. The result is a portable
directory (``casefile.json``, ``casefile.md``, one Markdown page per entity)
that verifies offline without opening a database.

This is not the bundle. ``janus bundle`` signs products the caller already has;
a case file is the store's own output and can be fed to a bundle as one input.
It reuses ``eval/bundle.py``'s canonical JSON helper, so a case file never grows
a second hashing scheme.

No wall clock, network, RNG or store write: same store plus same arguments give
byte-identical bytes, and every row the as-of cut removes is counted, not hidden.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..eval.bundle import _canonical, _digest, _relative_ok
from ..memory.spans import SpanStore
from ..memory.store import JanusStore
from .report import DISCLAIMER, ResearchReport, _cell, _inline, build_research_report

CASEFILE_VERSION = 2
#: Fields that record what the cut dropped; outside the hash by design.
HASH_EXCLUDED = frozenset({"bundle_hash", "excluded_after_as_of"})
MAX_ENTITIES = 10
MAX_LIMIT = 500

SKIP_UNKNOWN_PREDICTION = "unknown_prediction"
SKIP_UNKNOWN_THESIS = "unknown_thesis"
SKIP_ENTITY_NOT_SELECTED = "entity_not_selected"

LIMITATIONS = (
    "calibration is cut-scoped in time: it counts every entity's predictions "
    "written at or before `as_of` whose settlement was realized at or before "
    "it, not just the entities in this case file.",
    "debriefs carry no as_of of their own; they are cut by created_at against "
    "the case-file clock.",
    "citations are span references: an evidence row without a source span "
    "keeps a null citation instead of an invented one.",
    "verification checks byte identity of this directory, not that a refit "
    "would reproduce the same numbers.",
)


class CasefileError(ValueError):
    """Base class for case-file failures."""


class InvalidCasefileInput(CasefileError):
    """An entity id, timestamp, limit or output path is unusable."""

    code = "casefile_input_invalid"


class UnknownCasefileEntity(CasefileError):
    """The entity never appeared in the store, at any time."""

    code = "casefile_entity_unknown"


class CasefileExistsError(CasefileError):
    """The output directory already holds files."""

    code = "casefile_exists"


def _instant(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidCasefileInput(f"{label} is not ISO-8601: {value}") from exc
    else:
        raise InvalidCasefileInput(f"{label} must be an ISO-8601 string or datetime")
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise InvalidCasefileInput(f"{label} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _entity_filename(entity_id: str) -> str:
    """The relative page name, refusing anything that can escape ``DIR``."""

    name = f"entities/{entity_id}.md"
    if (
        not _relative_ok(name)
        or len(Path(name).parts) != 2
        or entity_id in {".", ".."}
        or "\\" in entity_id
    ):
        raise InvalidCasefileInput(f"entity id is not a safe file name: {entity_id!r}")
    return name


def _count(store: JanusStore, sql: str, params: tuple[Any, ...]) -> int:
    row = store.connection.execute(sql, params).fetchone()
    return int(row[0]) if row else 0


def _appearances(store: JanusStore, entity_id: str) -> int:
    """Observations, theses and predictions the entity ever had, at any time."""

    return _count(
        store,
        """
        SELECT (SELECT COUNT(*) FROM observation WHERE entity_id = ?)
             + (SELECT COUNT(*) FROM thesis WHERE entity_id = ?)
             + (SELECT COUNT(*) FROM prediction p JOIN thesis t ON t.id = p.thesis_id
                WHERE t.entity_id = ?)
        """,
        (entity_id, entity_id, entity_id),
    )


def _debriefs(
    store: JanusStore, entity_ids: list[str], as_of: datetime
) -> tuple[list[dict[str, Any]], list[dict[str, str]], int, int]:
    """Resolve reviews through prediction → thesis → entity, without guessing."""

    selected = set(entity_ids)
    items: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    orphans = excluded = 0
    for review in store.list_reviews():
        # The cut is the first question (#394): a review stamped after `as_of`
        # is counted here and never inspected, so adding one cannot move a
        # byte the archive carries. Resolving the link first would let a late
        # review of an unselected entity land in `skipped` (inside the hash).
        if review.created_at > as_of:
            excluded += 1
            continue
        prediction = store.get_prediction(review.prediction_id)
        thesis = store.get_thesis(prediction.thesis_id) if prediction else None
        if prediction is None or thesis is None:
            orphans += 1
            skipped.append(
                {
                    "id": review.id,
                    "reason": SKIP_UNKNOWN_PREDICTION
                    if prediction is None
                    else SKIP_UNKNOWN_THESIS,
                }
            )
            continue
        if thesis.entity_id not in selected:
            skipped.append({"id": review.id, "reason": SKIP_ENTITY_NOT_SELECTED})
        else:
            items.append(
                {
                    "id": review.id,
                    "prediction_id": review.prediction_id,
                    "thesis_id": thesis.id,
                    "entity_id": thesis.entity_id,
                    "created_at": review.created_at.isoformat(),
                    "attribution": dict(review.attribution),
                    "calibration": review.calibration,
                    "lessons": review.lessons,
                }
            )
    items.sort(key=lambda item: (item["prediction_id"], item["id"]))
    skipped.sort(key=lambda item: item["id"])
    return items, skipped, orphans, excluded


@dataclass(frozen=True)
class Casefile:
    as_of: datetime
    entities: tuple[dict[str, Any], ...]
    debriefs: dict[str, Any]
    citations: tuple[dict[str, Any], ...]
    snapshot_refs: tuple[dict[str, Any], ...]
    counts: dict[str, Any]
    excluded_after_as_of: dict[str, int]
    disclaimer: str = DISCLAIMER

    def content(self) -> dict[str, Any]:
        return {
            "casefile_version": CASEFILE_VERSION,
            "as_of": self.as_of.isoformat(),
            "entities": list(self.entities),
            "debriefs": dict(self.debriefs),
            "citations": list(self.citations),
            "snapshot_refs": list(self.snapshot_refs),
            "counts": dict(self.counts),
            "excluded_after_as_of": dict(self.excluded_after_as_of),
            "disclaimer": self.disclaimer,
        }

    def bundle_hash(self) -> str:
        """Hash the archive, not the audit trail.

        `excluded_after_as_of` records what the cut dropped (#394); counting a
        later row must never move the hash a citation points at.
        """

        content = {
            key: value
            for key, value in self.content().items()
            if key not in HASH_EXCLUDED
        }
        return hashlib.sha256(_canonical(content)).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {**self.content(), "bundle_hash": self.bundle_hash()}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=2, default=str) + "\n"

    def entity_markdown(self, entry: dict[str, Any]) -> str:
        status = "INSUFFICIENT" if entry["status"] == "insufficient" else "ok"
        head = [
            f"# Janus case file — {entry['entity_id']}",
            "",
            f"- casefile version: {CASEFILE_VERSION}",
            f"- as-of: `{self.as_of.isoformat()}`",
            f"- status: {status}",
            f"- bundle hash: `{self.bundle_hash()}`",
            "",
        ]
        return "\n".join(head) + ResearchReport(**entry["report"]).to_markdown()

    def to_markdown(self) -> str:
        lines = [
            "# Janus research case file",
            "",
            f"- casefile version: {CASEFILE_VERSION}",
            f"- as-of: `{self.as_of.isoformat()}`",
            f"- bundle hash: `{self.bundle_hash()}`",
            f"- entities: {self.counts.get('entities', 0)}",
            "",
            "## Entities",
            "",
            "| entity | status | evidence | theses | forecasts |",
            "| --- | --- | --- | --- | --- |",
        ]
        for entry in self.entities:
            report = entry["report"]
            lines.append(
                f"| `{_cell(entry['entity_id'])}` | {_cell(entry['status'])} | "
                f"{len(report['evidence'])} | {len(report['theses'])} | "
                f"{len(report['forecasts'])} |"
            )
        lines.extend(["", "## Debriefs", ""])
        items = self.debriefs.get("items", [])
        for item in items:
            lines.append(
                f"- `{item['id']}` entity={_inline(item['entity_id'])} "
                f"prediction=`{item['prediction_id']}` calibration={item['calibration']} "
                f"— {_inline(item['lessons']) or 'no lessons recorded'}"
            )
        if not items:
            lines.append("No debriefs at this as-of time.")
        outside = sum(
            1
            for item in self.debriefs.get("skipped", [])
            if item["reason"] == SKIP_ENTITY_NOT_SELECTED
        )
        without_span = self.counts.get("citations_without_span", 0)
        lines.extend(
            [
                f"- orphan debriefs: {self.debriefs.get('orphan_debriefs', 0)}; "
                f"outside the selected entities: {outside}",
                "",
                "## Citations",
                "",
                f"- evidence rows with a source span: "
                f"{self.counts.get('citations', 0) - without_span}",
                f"- evidence rows without a source span: {without_span}",
                "",
                "## Limitations",
                "",
            ]
            + [f"- {item}" for item in LIMITATIONS]
            + ["", "---", "", self.disclaimer]
        )
        return "\n".join(lines) + "\n"


def build_casefile(
    store: JanusStore,
    entity_ids: Iterable[str],
    *,
    as_of: str | datetime,
    limit: int = 50,
) -> Casefile:
    """Freeze one as-of view of ``entity_ids``; never invent evidence."""

    stamp = _instant(as_of, "as_of")
    selected = sorted({str(entity_id) for entity_id in entity_ids})
    if not selected:
        raise InvalidCasefileInput("at least one entity is required")
    if len(selected) > MAX_ENTITIES:
        raise InvalidCasefileInput(
            f"at most {MAX_ENTITIES} entities per case file, got {len(selected)}"
        )
    if not 1 <= limit <= MAX_LIMIT:
        raise InvalidCasefileInput(f"limit must be between 1 and {MAX_LIMIT}")
    for entity_id in selected:
        if _appearances(store, entity_id) == 0:
            raise UnknownCasefileEntity(
                f"unknown entity: {entity_id} "
                "(no observation, thesis or prediction, at any time)"
            )

    from ..mcp.service import JanusService

    service = JanusService(store)
    spans = SpanStore(store)
    stamp_text = stamp.isoformat()
    entities: list[dict[str, Any]] = []
    snapshot_refs: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    excluded = {
        "observations": 0,
        "theses": 0,
        "predictions": 0,
        "settlements": 0,
        "debriefs": 0,
    }
    thesis_entity = {thesis.id: thesis.entity_id for thesis in store.list_theses()}
    late_settlements: dict[str, int] = {}
    orphan_settlements = 0
    for prediction, outcome in store.settled_predictions():
        if outcome.realized_at <= stamp:
            continue
        if prediction.as_of > stamp:
            # The prediction is already counted in `predictions`; counting its
            # settlement too would report one dropped row in two buckets.
            continue
        owner = thesis_entity.get(prediction.thesis_id)
        if owner is None:
            orphan_settlements += 1
            continue
        late_settlements[owner] = late_settlements.get(owner, 0) + 1
    for entity_id in selected:
        report = build_research_report(store, entity_id, stamp, limit=limit)
        entities.append(
            {
                "entity_id": entity_id,
                "status": "ok" if report.evidence else "insufficient",
                "report": report.to_dict(),
            }
        )
        snapshot = service.snapshot(entity_id, stamp)
        snapshot_refs.append(
            {
                "entity_id": entity_id,
                "as_of": snapshot["as_of"],
                "count": snapshot["count"],
                "snapshot_hash": snapshot["snapshot_hash"],
            }
        )
        excluded["observations"] += _count(
            store,
            "SELECT COUNT(*) FROM observation WHERE entity_id = ? AND published_at > ?",
            (entity_id, stamp_text),
        )
        excluded["theses"] += _count(
            store,
            "SELECT COUNT(*) FROM thesis WHERE entity_id = ? AND as_of > ?",
            (entity_id, stamp_text),
        )
        excluded["settlements"] += late_settlements.get(entity_id, 0)
        excluded["predictions"] += _count(
            store,
            "SELECT COUNT(*) FROM prediction p JOIN thesis t ON t.id = p.thesis_id "
            "WHERE t.entity_id = ? AND p.as_of > ?",
            (entity_id, stamp_text),
        )
        for item in report.evidence:
            try:
                citation = spans.citation(item["id"])
            except KeyError:
                citations.append(
                    {"observation_id": item["id"], "span_id": None, "citation_text": None}
                )
            else:
                citations.append(
                    {
                        "observation_id": item["id"],
                        "span_id": citation.span_id,
                        "citation_text": citation.text,
                    }
                )
    citations.sort(key=lambda item: item["observation_id"])

    items, skipped, orphans, excluded_debriefs = _debriefs(store, selected, stamp)
    excluded["debriefs"] = excluded_debriefs
    counts = {
        "entities": len(entities),
        "entities_insufficient": sum(1 for e in entities if e["status"] == "insufficient"),
        "observations": sum(len(e["report"]["evidence"]) for e in entities),
        "theses": sum(len(e["report"]["theses"]) for e in entities),
        "forecasts": sum(len(e["report"]["forecasts"]) for e in entities),
        "debriefs": len(items),
        "orphan_debriefs": orphans,
        "orphan_settlements": orphan_settlements,
        "citations": len(citations),
        "citations_without_span": sum(1 for item in citations if item["span_id"] is None),
    }
    return Casefile(
        as_of=stamp,
        entities=tuple(entities),
        debriefs={"items": items, "orphan_debriefs": orphans, "skipped": skipped},
        citations=tuple(citations),
        snapshot_refs=tuple(snapshot_refs),
        counts=counts,
        excluded_after_as_of=excluded,
    )


def write_casefile(casefile: Casefile, out: Path) -> Path:
    """Write the archive into a new or empty directory; never overwrite."""

    target = Path(out)
    if target.exists() and not target.is_dir():
        raise CasefileExistsError(
            f"output path is not a directory: {target}; choose a new path"
        )
    if target.exists() and any(target.iterdir()):
        raise CasefileExistsError(
            f"output directory is not empty: {target}; choose a new path"
        )
    target.mkdir(parents=True, exist_ok=True)
    (target / "casefile.json").write_text(casefile.to_json(), encoding="utf-8")
    (target / "casefile.md").write_text(casefile.to_markdown(), encoding="utf-8")
    (target / "entities").mkdir(exist_ok=True)
    for entry in casefile.entities:
        page = target / _entity_filename(entry["entity_id"])
        page.write_text(casefile.entity_markdown(entry), encoding="utf-8")
    return target


@dataclass(frozen=True)
class CasefileVerification:
    ok: bool
    errors: tuple[str, ...]
    files: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "errors": list(self.errors), "files": self.files}


def _from_payload(payload: dict[str, Any]) -> Casefile:
    return Casefile(
        as_of=_instant(payload["as_of"], "as_of"),
        entities=tuple(dict(entry) for entry in payload["entities"]),
        debriefs=dict(payload["debriefs"]),
        citations=tuple(dict(entry) for entry in payload["citations"]),
        snapshot_refs=tuple(dict(entry) for entry in payload["snapshot_refs"]),
        counts=dict(payload["counts"]),
        excluded_after_as_of={
            str(key): int(value) for key, value in payload["excluded_after_as_of"].items()
        },
        disclaimer=str(payload["disclaimer"]),
    )


def verify_casefile(path: Path) -> CasefileVerification:
    """Recompute the bundle hash and every file digest, without a store."""

    target = Path(path)
    manifest = target / "casefile.json"
    if not manifest.is_file():
        return CasefileVerification(False, ("missing: casefile.json",))
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return CasefileVerification(False, (f"invalid JSON: casefile.json: {exc}",))
    if not isinstance(payload, dict):
        return CasefileVerification(False, ("invalid JSON: casefile.json is not an object",))

    errors: list[str] = []
    # The hash rule changed in version 2 (`excluded_after_as_of` left the hash),
    # so a v1 archive is a format we cannot check here: say so, and do not call
    # it tampering by reporting a hash mismatch (#394 security review).
    if payload.get("casefile_version") != CASEFILE_VERSION:
        return CasefileVerification(
            False, (f"unsupported casefile_version: {payload.get('casefile_version')!r}",)
        )
    content = {
        key: value for key, value in payload.items() if key not in HASH_EXCLUDED
    }
    if hashlib.sha256(_canonical(content)).hexdigest() != payload.get("bundle_hash"):
        errors.append("mismatch: casefile.json")
    try:
        casefile = _from_payload(payload)
        expected = {
            "casefile.json": casefile.to_json().encode("utf-8"),
            "casefile.md": casefile.to_markdown().encode("utf-8"),
        }
        for entry in casefile.entities:
            expected[_entity_filename(entry["entity_id"])] = casefile.entity_markdown(
                entry
            ).encode("utf-8")
    except InvalidCasefileInput as exc:
        errors.append(f"unsafe path: {exc}")
        return CasefileVerification(False, tuple(errors))
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"invalid JSON: casefile.json: {exc}")
        return CasefileVerification(False, tuple(errors))

    for name in sorted(expected):
        candidate = target / name
        if not candidate.is_file():
            errors.append(f"missing: {name}")
            continue
        try:
            digest = _digest(candidate)
        except OSError as exc:
            # An unreadable page is a verification failure with a reason, exactly
            # as ``missing:`` and ``mismatch:`` are: the crash was the mechanism,
            # the silence was the symptom.
            errors.append(f"unreadable: {name}: {exc.strerror or exc}")
            continue
        if digest != hashlib.sha256(expected[name]).hexdigest():
            errors.append(f"mismatch: {name}")
    undeclared: list[str] = []
    walk_errors: list[str] = []

    def _on_walk_error(exc: OSError) -> None:
        name = "."
        if exc.filename:
            try:
                name = Path(exc.filename).relative_to(target).as_posix()
            except ValueError:
                name = "."
        walk_errors.append(f"unreadable: {name}: {exc.strerror or exc}")

    for root, dirnames, filenames in os.walk(target, onerror=_on_walk_error):
        dirnames.sort()
        relative_root = Path(root).relative_to(target)
        for filename in sorted(filenames):
            name = (
                filename
                if relative_root == Path(".")
                else f"{relative_root.as_posix()}/{filename}"
            )
            if name not in expected:
                undeclared.append(f"undeclared file: {name}")
    errors.extend(sorted(walk_errors))
    errors.extend(sorted(undeclared))
    # A tampered manifest can fail the hash and its own file digest; that is one
    # path, so it is named once rather than twice.
    unique = list(dict.fromkeys(errors))
    return CasefileVerification(not unique, tuple(unique), files=len(expected))
