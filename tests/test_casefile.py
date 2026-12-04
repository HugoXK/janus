"""Research case file tests (#146).

A case file is frozen from the store at one ``as_of``: several entities, their
published reports, debriefs, span citations and snapshot references. It is
deterministic, cut by exactly one clock, and verifies offline.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.bundle import _canonical
from janus.forecast.ledger import PredictionLedger
from janus.memory.models import Observation, ObservationKind, Outcome, Review
from janus.memory.spans import SourceSpan, SpanStore
from janus.memory.store import JanusStore, open_store
from janus.review.casefile import (
    HASH_EXCLUDED,
    InvalidCasefileInput,
    UnknownCasefileEntity,
    build_casefile,
    verify_casefile,
    write_casefile,
)
from janus.review.report import build_research_report
from janus.thesis.tracker import ThesisTracker

AS_OF = datetime(2026, 1, 10, tzinfo=timezone.utc)
AUDIT_KEYS = {"bundle_hash", "excluded_after_as_of"}
runner = CliRunner()


def _observe(store: JanusStore, entity: str, *, age_days: int) -> None:
    store.insert_observation(
        Observation(
            id=f"ob-{entity}",
            entity_id=entity,
            kind=ObservationKind.news,
            source="rss|wire",
            published_at=AS_OF - timedelta(days=age_days),
            value={"title": f"{entity} wins"},
            raw_hash=f"hash-{entity}",
            raw_uri=f"https://example.com/{entity}",
        )
    )


def _seed(store: JanusStore) -> tuple[str, str]:
    for entity, age in (("ACME", 2), ("BETA", 3)):
        _observe(store, entity, age_days=age)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME revenue | margin\noutlook",
        horizon="1M",
        as_of=AS_OF - timedelta(days=2),
        falsifiers=["close below 50-day average"],
    )
    prediction = PredictionLedger(store).record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=AS_OF - timedelta(days=2),
        model_version="logit-v1",
        features_hash="features",
        probability=0.7,
    )
    store.insert_review(
        Review(
            id="rv-1",
            prediction_id=prediction.id,
            attribution={"technical": 0.6, "luck": 0.4},
            calibration=0.9,
            lessons="keep|tight\nline",
            created_at=AS_OF - timedelta(days=1),
        )
    )
    SpanStore(store).add(
        SourceSpan(
            id="span-acme",
            observation_id="ob-ACME",
            blob_hash="hash-ACME",
            locator="page=1",
            excerpt="ACME wins.",
        )
    )
    return thesis.id, prediction.id


def _store() -> JanusStore:
    store = JanusStore(":memory:")
    _seed(store)
    return store


def _body(payload: dict) -> dict:
    """Everything the case file carries except the truncation audit and hash."""

    return {key: value for key, value in payload.items() if key not in AUDIT_KEYS}


def _open_seeded(db: str) -> JanusStore:
    store = open_store(db)
    _seed(store)
    store.connection.commit()
    return store


def _export(tmp_path: Path) -> Path:
    db = str(tmp_path / "janus.db")
    _open_seeded(db).connection.close()
    out = tmp_path / "case"
    result = runner.invoke(
        app,
        ["casefile", "export", "--entity", "ACME", "--entity", "BETA",
         "--as-of", AS_OF.isoformat(), "--out", str(out), "--db", db],
    )
    assert result.exit_code == 0, result.output
    return out


def test_a_post_cut_settlement_moves_nothing_but_the_drop_count() -> None:
    """#394: a settlement written after the cut may not rewrite the archive."""

    store = _store()
    before = build_casefile(store, ["ACME"], as_of=AS_OF)
    entry = before.entities[0]
    forecast = entry["report"]["forecasts"][0]
    assert forecast["outcome_id"] is None
    assert entry["report"]["calibration"]["n"] == 0

    store.insert_outcome(
        Outcome(
            id="oc-late",
            prediction_id=forecast["id"],
            realized_value={"direction": "up"},
            realized_at=AS_OF + timedelta(days=5),
            source="settlement",
            score=1.0,
        )
    )
    store.attach_outcome(forecast["id"], "oc-late")

    after = build_casefile(store, ["ACME"], as_of=AS_OF)
    assert after.entities[0]["report"]["forecasts"][0]["outcome_id"] is None
    assert after.entities[0]["report"]["calibration"]["n"] == 0
    assert after.bundle_hash() == before.bundle_hash()
    assert after.excluded_after_as_of["settlements"] == 1


def test_a_settlement_at_the_cut_is_part_of_the_archive() -> None:
    """The counter is a cut, not a blanket ban: `realized_at == as_of` is in view."""

    store = _store()
    forecast = build_casefile(store, ["ACME"], as_of=AS_OF).entities[0]["report"]["forecasts"][0]
    store.insert_outcome(
        Outcome(
            id="oc-now",
            prediction_id=forecast["id"],
            realized_value={"direction": "up"},
            realized_at=AS_OF,
            source="settlement",
            score=1.0,
        )
    )
    store.attach_outcome(forecast["id"], "oc-now")

    after = build_casefile(store, ["ACME"], as_of=AS_OF)
    assert after.entities[0]["report"]["forecasts"][0]["outcome_id"] == "oc-now"
    assert after.entities[0]["report"]["calibration"]["n"] == 1
    assert after.excluded_after_as_of["settlements"] == 0


def test_casefile_is_byte_stable_and_bundle_hash_recomputes() -> None:
    store = _store()
    first = build_casefile(store, ["BETA", "ACME"], as_of=AS_OF)
    assert first.to_json() == build_casefile(store, ["ACME", "BETA"], as_of=AS_OF).to_json()
    content = {
        key: value for key, value in json.loads(first.to_json()).items()
        if key not in HASH_EXCLUDED
    }
    assert hashlib.sha256(_canonical(content)).hexdigest() == first.to_dict()["bundle_hash"]


def test_as_of_is_the_only_clock() -> None:
    store = _store()
    before = json.loads(build_casefile(store, ["ACME", "BETA"], as_of=AS_OF).to_json())
    stamp = AS_OF + timedelta(seconds=1)
    store.insert_observation(
        Observation(
            id="ob-late",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=stamp,
            value={"title": "late"},
            raw_hash="hash-late",
        )
    )
    store.insert_review(
        Review(
            id="rv-late",
            prediction_id=store.list_predictions()[0].id,
            attribution={"luck": 1.0},
            lessons="late",
            created_at=stamp,
        )
    )
    casefile = build_casefile(store, ["ACME", "BETA"], as_of=AS_OF)
    after = json.loads(casefile.to_json())

    assert _body(after) == _body(before)
    assert after["excluded_after_as_of"]["observations"] == 1
    assert after["excluded_after_as_of"]["debriefs"] == 1
    assert "ob-late" not in casefile.to_json() and "rv-late" not in casefile.to_json()


def test_naive_as_of_and_unknown_entities_are_explicit() -> None:
    store = _store()
    with pytest.raises(InvalidCasefileInput, match="timezone-aware"):
        build_casefile(store, ["ACME"], as_of=datetime(2026, 1, 10))
    with pytest.raises(UnknownCasefileEntity, match="NOPE"):
        build_casefile(store, ["NOPE"], as_of=AS_OF)


def test_an_entity_without_evidence_is_marked_not_faked() -> None:
    store = _store()
    store.insert_observation(
        Observation(
            id="ob-gamma",
            entity_id="GAMMA",
            kind=ObservationKind.news,
            source="rss",
            published_at=AS_OF + timedelta(days=1),
            value={"title": "later"},
            raw_hash="hash-gamma",
        )
    )
    casefile = build_casefile(store, ["GAMMA"], as_of=AS_OF)
    gamma = casefile.to_dict()["entities"][0]
    assert gamma["status"] == "insufficient"
    assert gamma["report"]["evidence"] == []
    assert "INSUFFICIENT" in casefile.entity_markdown(gamma)


def test_entity_report_does_not_drift_from_the_report_builder() -> None:
    store = _store()
    casefile = build_casefile(store, ["ACME"], as_of=AS_OF)
    expected = build_research_report(store, "ACME", AS_OF, limit=50).to_dict()
    assert casefile.to_dict()["entities"][0]["report"] == expected


def test_structure_order_and_citation_shape() -> None:
    store = _store()
    payload = build_casefile(store, ["BETA", "ACME"], as_of=AS_OF).to_dict()

    assert set(payload) == {
        "casefile_version", "as_of", "entities", "debriefs", "citations",
        "snapshot_refs", "counts", "excluded_after_as_of", "disclaimer", "bundle_hash",
    }
    assert payload["casefile_version"] == 2
    assert [item["entity_id"] for item in payload["entities"]] == ["ACME", "BETA"]
    assert set(payload["debriefs"]) == {"items", "orphan_debriefs", "skipped"}
    assert [item["id"] for item in payload["debriefs"]["items"]] == ["rv-1"]
    assert [item["observation_id"] for item in payload["citations"]] == [
        "ob-ACME",
        "ob-BETA",
    ]
    first, second = payload["citations"]
    assert first["span_id"] == "span-acme" and "page=1" in first["citation_text"]
    assert second == {"observation_id": "ob-BETA", "span_id": None, "citation_text": None}
    assert payload["counts"]["citations_without_span"] == 1
    assert set(payload["snapshot_refs"][0]) == {
        "entity_id",
        "as_of",
        "count",
        "snapshot_hash",
    }


def test_markdown_is_escaped_and_byte_stable() -> None:
    store = _store()
    casefile = build_casefile(store, ["ACME", "BETA"], as_of=AS_OF)
    text = casefile.to_markdown()
    assert text == build_casefile(store, ["ACME", "BETA"], as_of=AS_OF).to_markdown()
    assert "keep|tight line" in text
    assert text.count("| --- | --- | --- | --- | --- |") == 1
    entity = casefile.entity_markdown(casefile.to_dict()["entities"][0])
    assert "ACME revenue | margin outlook" in entity and "\n## Evidence" in entity

def test_cli_export_roundtrip_and_json(tmp_path: Path) -> None:
    out = _export(tmp_path)
    assert sorted(path.name for path in (out / "entities").iterdir()) == ["ACME.md", "BETA.md"]

    db = str(tmp_path / "janus.db")
    again = runner.invoke(
        app,
        ["casefile", "export", "--entity", "ACME", "--as-of", AS_OF.isoformat(),
         "--out", str(tmp_path / "json"), "--db", db, "--json"],
    )
    assert again.exit_code == 0, again.output
    manifest = json.loads((tmp_path / "json" / "casefile.json").read_text())
    assert json.loads(again.stdout.strip()) == manifest


@pytest.mark.parametrize(
    "argv",
    [
        ["--entity", "ACME", "--out", "x"],
        ["--as-of", AS_OF.isoformat(), "--out", "x"],
        ["--entity", "NOPE", "--as-of", AS_OF.isoformat(), "--out", "x"],
        ["--entity", "ACME", "--as-of", "2026-01-10T00:00:00", "--out", "x"],
        ["--entity", "ACME", "--as-of", AS_OF.isoformat(), "--out", "x", "--limit", "0"],
    ],
)
def test_cli_export_parameter_errors_exit_2(tmp_path: Path, argv: list[str]) -> None:
    db = str(tmp_path / "janus.db")
    _open_seeded(db).connection.close()
    result = runner.invoke(app, ["casefile", "export", *argv, "--db", db])
    assert result.exit_code == 2, result.output


def test_cli_export_refuses_a_non_empty_directory(tmp_path: Path) -> None:
    db = str(tmp_path / "janus.db")
    _open_seeded(db).connection.close()
    out = tmp_path / "case"
    out.mkdir()
    (out / "keep.txt").write_text("occupied")
    result = runner.invoke(
        app,
        ["casefile", "export", "--entity", "ACME", "--as-of", AS_OF.isoformat(),
         "--out", str(out), "--db", db],
    )
    assert result.exit_code == 2 and "not empty" in result.output


def test_cli_export_all_entities_without_evidence_exits_3(tmp_path: Path) -> None:
    db = str(tmp_path / "janus.db")
    store = _open_seeded(db)
    store.insert_observation(
        Observation(
            id="ob-gamma",
            entity_id="GAMMA",
            kind=ObservationKind.news,
            source="rss",
            published_at=AS_OF + timedelta(days=1),
            value={"title": "later"},
            raw_hash="hash-gamma",
        )
    )
    store.connection.commit()
    store.connection.close()
    out = tmp_path / "case"
    result = runner.invoke(
        app,
        ["casefile", "export", "--entity", "GAMMA", "--as-of", AS_OF.isoformat(),
         "--out", str(out), "--db", db],
    )
    assert result.exit_code == 3, result.output
    assert "GAMMA" in result.output and not out.exists()

def test_the_casefile_carries_no_secrets_or_host_paths(tmp_path: Path) -> None:
    store = _store()
    out = tmp_path / "case"
    write_casefile(build_casefile(store, ["ACME", "BETA"], as_of=AS_OF), out)
    text = (out / "casefile.json").read_text() + (out / "casefile.md").read_text()
    text += "".join(path.read_text() for path in (out / "entities").iterdir())
    for pattern in ("api_key", "secret", "BEGIN PRIVATE KEY", "/home/", "C:\\"):
        assert pattern not in text


def test_verify_detects_tampering_missing_files_and_escapes(tmp_path: Path) -> None:
    out = _export(tmp_path)
    assert verify_casefile(out).ok

    payload = json.loads((out / "casefile.json").read_text())
    payload["bundle_hash"] = "0" * 64
    (out / "casefile.json").write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n")
    result = runner.invoke(app, ["casefile", "verify", str(out)])
    assert result.exit_code == 1 and "casefile.json" in result.output

    (out / "casefile.md").unlink()
    result = runner.invoke(app, ["casefile", "verify", str(out)])
    assert result.exit_code == 1 and "casefile.md" in result.output

    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    clean, escaped = _export(clean_dir), tmp_path / "escaped"
    escaped.mkdir()
    (escaped / "casefile.md").write_bytes((clean / "casefile.md").read_bytes())
    shutil.copytree(clean / "entities", escaped / "entities")
    payload = json.loads((clean / "casefile.json").read_text())
    payload["entities"][0]["entity_id"] = "../evil"
    payload = {key: value for key, value in payload.items() if key != "bundle_hash"}
    payload["bundle_hash"] = hashlib.sha256(_canonical(payload)).hexdigest()
    (escaped / "casefile.json").write_text(
        json.dumps(payload, sort_keys=True, indent=2) + "\n"
    )
    result = runner.invoke(app, ["casefile", "verify", str(escaped)])
    assert result.exit_code == 1 and "unsafe path" in result.output

def test_verify_rejects_an_empty_directory(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    result = verify_casefile(empty)
    assert not result.ok and "casefile.json" in result.errors[0]


def test_a_version_1_archive_is_unsupported_not_tampered(tmp_path: Path) -> None:
    """#394 security: a format migration must not read as tampering."""

    out = _export(tmp_path)
    manifest = out / "casefile.json"
    payload = json.loads(manifest.read_text())
    payload["casefile_version"] = 1
    # Recompute a v1 hash: version 1 hashed the audit counters too.
    v1_content = {
        key: value for key, value in payload.items() if key != "bundle_hash"
    }
    payload["bundle_hash"] = hashlib.sha256(_canonical(v1_content)).hexdigest()
    manifest.write_text(json.dumps(payload, sort_keys=True, indent=2, default=str) + "\n")

    result = verify_casefile(out)
    assert result.ok is False
    assert result.errors == ("unsupported casefile_version: 1",)


def test_the_audit_counters_are_advisory_not_authenticated(tmp_path: Path) -> None:
    """The doc says the counters are a hint; this pins that promise."""

    out = _export(tmp_path)
    manifest = out / "casefile.json"
    payload = json.loads(manifest.read_text())
    payload["excluded_after_as_of"] = {
        key: 0 for key in payload["excluded_after_as_of"]
    }
    manifest.write_text(json.dumps(payload, sort_keys=True, indent=2, default=str) + "\n")

    result = verify_casefile(out)
    assert result.ok is True, result.errors


def test_calibration_sees_a_settlement_the_prediction_row_has_not_absorbed() -> None:
    """#394: the cut reads settlement rows, not the mutable `outcome_id`."""

    store = _store()
    forecast = build_casefile(store, ["ACME"], as_of=AS_OF).entities[0]["report"][
        "forecasts"
    ][0]
    store.insert_outcome(
        Outcome(
            id="oc-cut",
            prediction_id=forecast["id"],
            realized_value={"direction": "up"},
            realized_at=AS_OF - timedelta(days=1),
            source="settlement",
            score=1.0,
        )
    )
    # The settlement row is at the cut, but the prediction has not absorbed its
    # id yet: the archive must already see it.
    dangling = json.loads(build_casefile(store, ["ACME"], as_of=AS_OF).to_json())
    store.attach_outcome(forecast["id"], "oc-cut")
    attached = json.loads(build_casefile(store, ["ACME"], as_of=AS_OF).to_json())

    assert dangling["entities"][0]["report"]["calibration"]["n"] == 1
    assert attached["entities"][0]["report"]["calibration"]["n"] == 1
    assert _body(dangling) == _body(attached)
    assert dangling["bundle_hash"] == attached["bundle_hash"]


def test_a_late_debrief_on_an_unselected_entity_is_absorbed_by_the_cut() -> None:
    """The `created_at` cut runs before entity selection, so the row is counted."""

    store = _store()
    thesis = ThesisTracker(store).create(
        entity_id="BETA",
        statement="BETA margin",
        horizon="1M",
        as_of=AS_OF - timedelta(days=2),
        falsifiers=["margin below 10%"],
    )
    prediction = PredictionLedger(store).record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=AS_OF - timedelta(days=2),
        model_version="logit-v1",
        features_hash="features",
        probability=0.4,
    )
    store.insert_review(
        Review(
            id="rv-beta-early",
            prediction_id=prediction.id,
            attribution={"technical": 0.5, "luck": 0.5},
            calibration=0.5,
            lessons="early",
            created_at=AS_OF - timedelta(days=1),
        )
    )
    before = build_casefile(store, ["ACME"], as_of=AS_OF)
    store.insert_review(
        Review(
            id="rv-beta-late",
            prediction_id=prediction.id,
            attribution={"technical": 0.5, "luck": 0.5},
            calibration=0.5,
            lessons="late",
            created_at=AS_OF + timedelta(days=1),
        )
    )
    after = build_casefile(store, ["ACME"], as_of=AS_OF)
    assert (
        after.excluded_after_as_of["debriefs"]
        == before.excluded_after_as_of["debriefs"] + 1
    )
    assert after.bundle_hash() == before.bundle_hash()
    assert after.to_markdown() == before.to_markdown()


def test_the_rendered_limitation_is_cut_scoped(tmp_path: Path) -> None:
    out = _export(tmp_path)
    markdown = (out / "casefile.md").read_text()
    assert "store-wide" not in markdown
    assert "every entity and every time" not in markdown


def test_a_tampered_manifest_is_named_once(tmp_path: Path) -> None:
    out = _export(tmp_path)
    manifest = out / "casefile.json"
    payload = json.loads(manifest.read_text())
    payload["as_of"] = "2027-01-01T00:00:00+00:00"
    manifest.write_text(json.dumps(payload, sort_keys=True, indent=2, default=str) + "\n")

    result = verify_casefile(out)
    assert result.ok is False
    assert result.errors.count("mismatch: casefile.json") == 1


def test_a_settlement_of_a_post_cut_prediction_is_counted_once() -> None:
    """One dropped row, one bucket: the prediction already names it."""

    store = _store()
    thesis_id = build_casefile(store, ["ACME"], as_of=AS_OF).entities[0]["report"][
        "theses"
    ][0]["id"]
    late = PredictionLedger(store).record(
        thesis_id=thesis_id,
        target="direction",
        horizon="1M",
        as_of=AS_OF + timedelta(days=3),
        model_version="logit-v1",
        features_hash="features",
        probability=0.6,
    )
    store.insert_outcome(
        Outcome(
            id="oc-after-cut",
            prediction_id=late.id,
            realized_value={"direction": "up"},
            realized_at=AS_OF + timedelta(days=5),
            source="settlement",
            score=1.0,
        )
    )
    store.attach_outcome(late.id, "oc-after-cut")

    case = build_casefile(store, ["ACME"], as_of=AS_OF)
    assert case.excluded_after_as_of["predictions"] == 1
    assert case.excluded_after_as_of["settlements"] == 0


def test_a_late_settlement_with_no_thesis_link_is_counted_not_lost() -> None:
    """A settlement whose thesis cannot be resolved still leaves a trace."""

    store = _store()
    orphan = PredictionLedger(store).record(
        thesis_id="thesis-missing",
        target="direction",
        horizon="1M",
        as_of=AS_OF - timedelta(days=1),
        model_version="logit-v1",
        features_hash="features",
        probability=0.5,
    )
    store.insert_outcome(
        Outcome(
            id="oc-orphan",
            prediction_id=orphan.id,
            realized_value={"direction": "up"},
            realized_at=AS_OF + timedelta(days=2),
            source="settlement",
            score=1.0,
        )
    )
    store.attach_outcome(orphan.id, "oc-orphan")

    case = build_casefile(store, ["ACME"], as_of=AS_OF)
    assert case.excluded_after_as_of["settlements"] == 0
    assert case.counts["orphan_settlements"] == 1
def _unreadable(path: Path, mode: int = 0o000):
    """Make ``path`` unreadable for the duration of a ``with`` block."""

    import os

    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file, so the refusal cannot be shown")
    return _chmod_for_block(path)


class _chmod_for_block:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.original = path.stat().st_mode

    def __enter__(self) -> Path:
        self.path.chmod(0o000)
        return self.path

    def __exit__(self, *_exc) -> None:
        self.path.chmod(self.original)


def test_verify_reports_an_unreadable_page_and_keeps_checking(tmp_path: Path) -> None:
    """#407 AC1: an unreadable page is a named failure, not a traceback."""

    out = _export(tmp_path)
    pages = sorted((out / "entities").glob("*.md"))
    assert len(pages) == 2
    unreadable, tampered = pages
    tampered.write_bytes(tampered.read_bytes() + b"\ntampered\n")
    unreadable_name = unreadable.relative_to(out).as_posix()
    tampered_name = tampered.relative_to(out).as_posix()

    with _unreadable(unreadable):
        result = verify_casefile(out)

    assert not result.ok
    assert result.files == 4
    assert any(
        entry.startswith(f"unreadable: {unreadable_name}: ")
        and "Permission denied" in entry
        for entry in result.errors
    )
    assert f"mismatch: {tampered_name}" in result.errors


def test_verify_emits_json_when_a_page_is_unreadable(tmp_path: Path) -> None:
    """#407 AC2: ``--json`` still emits, exit 1, and no traceback."""

    out = _export(tmp_path)
    page = sorted((out / "entities").glob("*.md"))[0]

    with _unreadable(page):
        result = runner.invoke(app, ["casefile", "verify", str(out), "--json"])

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["files"] == 4
    assert any(entry.startswith("unreadable: ") for entry in payload["errors"])
    assert "Traceback" not in result.output


def test_verify_reports_an_unreadable_directory_and_still_sweeps(tmp_path: Path) -> None:
    """#407 AC3: a walk error is named, and an undeclared file is still reported."""

    out = _export(tmp_path)
    blocked = out / "junk"
    blocked.mkdir()
    (out / "stray.txt").write_text("hello")

    with _unreadable(blocked):
        result = verify_casefile(out)

    assert not result.ok
    assert any(
        entry.startswith("unreadable: junk: ") and "Permission denied" in entry
        for entry in result.errors
    )
    assert "undeclared file: stray.txt" in result.errors
