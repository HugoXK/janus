from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.config import Settings, load_settings
from janus.data.base import DataSource
from janus.data.licensing import (
    BUILTIN_POSTURES,
    SHIPPED_SOURCES,
    LicenseConfigError,
    LicenseDecision,
    LicenseExportDenied,
    LicenseRefusal,
    load_postures,
    sources_for_as_of,
    sources_in_payload,
)
from janus.data.scheduler import IngestionScheduler
from janus.memory.audit import AuditChain
from janus.memory.models import Observation, ObservationKind, utcnow
from janus.memory.snapshot_archive import snapshot_sources
from janus.memory.store import JanusStore
from janus.share.service import ShareRequest, ShareService

AS_OF = datetime(2026, 2, 1, tzinfo=timezone.utc)


def _obs(
    obs_id: str,
    *,
    source: str,
    entity: str = "ACME",
    published_at: datetime | None = None,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=entity,
        kind=ObservationKind.price,
        source=source,
        published_at=published_at or AS_OF - timedelta(days=1),
        value={"close": 100.0},
        raw_hash=f"hash:{obs_id}",
    )


def _denied_settings() -> Settings:
    return Settings(data={"sources": {"tiingo": {"storage": "denied"}}})


class _TiingoSource(DataSource):
    name = "tiingo"

    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, entity_id: str, start: datetime, end: datetime) -> list[Observation]:
        self.calls += 1
        return [_obs(f"tiingo:{entity_id}", source=self.name)]


class _GdeltSource(DataSource):
    name = "gdelt"

    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, entity_id: str, start: datetime, end: datetime) -> list[Observation]:
        self.calls += 1
        return [_obs(f"gdelt:{entity_id}", source=self.name)]


def _run(source: DataSource, store: JanusStore, **kwargs) -> object:
    return IngestionScheduler(store, **kwargs).run(
        source,
        ["ACME"],
        AS_OF - timedelta(days=2),
        AS_OF,
    )


def _share(store: JanusStore, payload: dict[str, object]) -> ShareRequest:
    return ShareService(store).request(
        kind="thesis",
        payload=payload,
        as_of=AS_OF,
        snapshot_hash="snap",
    )


def test_refused_source_writes_nothing() -> None:
    store = JanusStore(":memory:")
    source = _TiingoSource()
    result = _run(source, store, settings=_denied_settings())

    assert isinstance(result, LicenseRefusal)
    assert result.code == "license_storage_denied"
    assert result.source == "tiingo"
    assert source.calls == 0
    assert (
        store.connection.execute(
            "SELECT COUNT(*) FROM observation WHERE source = 'tiingo'"
        ).fetchone()[0]
        == 0
    )
    run = store.connection.execute(
        "SELECT status, counts FROM ingestion_run WHERE id = ?", (result.run_id,)
    ).fetchone()
    assert run is not None
    assert run["status"] == "refused"
    assert json.loads(run["counts"]) == {"code": "license_storage_denied", "refused": 1}
    rows = store.connection.execute(
        "SELECT kind, ref_id FROM audit_entry WHERE kind = 'license_refusal'"
    ).fetchall()
    assert [(row["kind"], row["ref_id"]) for row in rows] == [("license_refusal", "tiingo")]


def test_refusal_is_append_only_and_as_of() -> None:
    store = JanusStore(":memory:")
    result = _run(_TiingoSource(), store, settings=_denied_settings())
    assert isinstance(result, LicenseRefusal)
    chain = AuditChain(store)

    visible = chain.entries(as_of=utcnow())
    assert [(entry.kind, entry.ref_id) for entry in visible] == [
        ("license_refusal", "tiingo")
    ]
    assert visible[0].payload["code"] == "license_storage_denied"
    assert chain.entries(as_of=datetime(2000, 1, 1, tzinfo=timezone.utc)) == []

    seq = visible[0].seq
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.connection.execute(
            "UPDATE audit_entry SET ref_id = 'other' WHERE seq = ?", (seq,)
        )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.connection.execute("DELETE FROM audit_entry WHERE seq = ?", (seq,))


def test_unknown_posture_fails_closed(monkeypatch, tmp_path) -> None:
    monkeypatch.delitem(BUILTIN_POSTURES, "gdelt")
    store = JanusStore(":memory:")
    source = _GdeltSource()
    result = _run(source, store, settings=Settings(data={}))

    assert isinstance(result, LicenseRefusal)
    assert result.code == "license_posture_unknown"
    assert source.calls == 0
    assert (
        store.connection.execute(
            "SELECT COUNT(*) FROM observation WHERE source = 'gdelt'"
        ).fetchone()[0]
        == 0
    )
    assert (
        store.connection.execute(
            "SELECT COUNT(*) FROM audit_entry WHERE kind = 'license_refusal'"
        ).fetchone()[0]
        == 1
    )

    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_CONFIG", str(tmp_path / "missing.toml"))
    checked = CliRunner().invoke(app, ["license", "check"])
    assert checked.exit_code == 1
    assert "gdelt" in checked.output
    assert "license_posture_unknown" in checked.output


def test_config_validation_names_the_offender(monkeypatch, tmp_path) -> None:
    with pytest.raises(LicenseConfigError) as bad_value:
        load_postures(Settings(data={"sources": {"tiingo": {"storage": "maybe"}}}))
    message = str(bad_value.value)
    assert "tiingo" in message
    assert "maybe" in message
    assert "allowed|denied" in message

    with pytest.raises(LicenseConfigError) as bad_source:
        load_postures(
            Settings(data={"sources": {"not_an_adapter": {"storage": "allowed"}}})
        )
    assert "not_an_adapter" in str(bad_source.value)

    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(
            [
                "[data.sources.tiingo]",
                'storage = "allowed"',
                "retention_days = 30",
                'attribution = "Tiingo, operator override"',
                "",
            ]
        )
    )
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_CONFIG", str(config))

    effective = load_postures(load_settings())["tiingo"]
    assert effective.storage is LicenseDecision.ALLOWED
    assert effective.retention_days == 30
    shown = CliRunner().invoke(app, ["license", "show", "tiingo"])
    assert shown.exit_code == 0, shown.output
    assert "storage=allowed" in shown.output
    assert "retention_days=30d" in shown.output
    assert "operator override" in shown.output

    checked = CliRunner().invoke(app, ["license", "check"])
    assert checked.exit_code == 0, checked.output
    assert (
        f"ok: {len(SHIPPED_SOURCES)} source postures valid" in checked.output
    )

    with pytest.raises(LicenseConfigError) as widened:
        load_postures(Settings(data={"sources": {"tiingo": {"export": "allowed"}}}))
    widen_message = str(widened.value)
    assert "tiingo" in widen_message
    assert "export" in widen_message
    assert "denied" in widen_message
    assert "allowed" in widen_message
    assert "code change" in widen_message


def test_override_may_only_narrow() -> None:
    narrowing = load_postures(
        Settings(data={"sources": {"sec_edgar": {"export": "denied"}}})
    )["sec_edgar"]
    assert narrowing.export is LicenseDecision.DENIED
    assert narrowing.storage is LicenseDecision.ALLOWED
    assert narrowing.share is LicenseDecision.ALLOWED

    with pytest.raises(LicenseConfigError) as widened:
        load_postures(Settings(data={"sources": {"rss": {"share": "allowed"}}}))

    message = str(widened.value)
    assert "rss" in message
    assert "share" in message
    assert "'denied'" in message
    assert "'allowed'" in message


def test_outbound_paths_refuse_denied_sources(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_CONFIG", str(tmp_path / "missing.toml"))
    runner = CliRunner()

    denied_db = tmp_path / "denied.db"
    denied_store = JanusStore(denied_db)
    denied_store.insert_observation(_obs("tiingo:ACME", source="tiingo"))
    assert snapshot_sources(denied_store, AS_OF) == ("tiingo",)
    stamp = AS_OF.isoformat()

    denied_jsonl = tmp_path / "denied.jsonl"
    exported = runner.invoke(
        app,
        [
            "retention",
            "export",
            "ACME",
            "--as-of",
            stamp,
            "--out",
            str(denied_jsonl),
            "--db",
            str(denied_db),
        ],
    )
    assert exported.exit_code == 1
    assert "license_export_denied" in exported.output
    assert "tiingo" in exported.output
    assert not denied_jsonl.exists()
    assert denied_store.connection.execute(
        "SELECT COUNT(*) FROM audit_entry WHERE kind = 'license_export_denied'"
    ).fetchone()[0] == 1

    shared = runner.invoke(
        app,
        [
            "share",
            "request",
            "--kind",
            "thesis",
            "--as-of",
            stamp,
            "--snapshot-hash",
            "snap",
            "--payload",
            json.dumps({"source": "tiingo", "thesis": "rates"}),
            "--db",
            str(denied_db),
        ],
    )
    assert shared.exit_code == 1
    assert "license_export_denied" in shared.output
    assert "tiingo" in shared.output
    assert denied_store.connection.execute(
        "SELECT COUNT(*) FROM share_request"
    ).fetchone()[0] == 0
    assert denied_store.connection.execute(
        "SELECT COUNT(*) FROM audit_entry WHERE kind = 'license_export_denied'"
    ).fetchone()[0] == 2

    denied_archive = tmp_path / "denied-archive"
    archived = runner.invoke(
        app,
        [
            "archive",
            "export",
            "--out",
            str(denied_archive),
            "--as-of",
            stamp,
            "--db",
            str(denied_db),
        ],
    )
    assert archived.exit_code == 1
    assert "license_export_denied" in archived.output
    assert "tiingo" in archived.output
    assert not denied_archive.exists()
    rows = denied_store.connection.execute(
        "SELECT ref_id FROM audit_entry WHERE kind = 'license_export_denied' ORDER BY seq"
    ).fetchall()
    assert [row["ref_id"] for row in rows] == ["tiingo", "tiingo", "tiingo"]

    allowed_db = tmp_path / "allowed.db"
    allowed_store = JanusStore(allowed_db)
    allowed_store.insert_observation(
        _obs("sec:ACME", source="sec_edgar", entity="ACME")
    )
    allowed_jsonl = tmp_path / "allowed.jsonl"
    exported = runner.invoke(
        app,
        [
            "retention",
            "export",
            "ACME",
            "--as-of",
            stamp,
            "--out",
            str(allowed_jsonl),
            "--db",
            str(allowed_db),
        ],
    )
    assert exported.exit_code == 0, exported.output
    assert allowed_jsonl.exists()
    assert len(allowed_jsonl.read_text().splitlines()) == 1

    shared = runner.invoke(
        app,
        [
            "share",
            "request",
            "--kind",
            "thesis",
            "--as-of",
            stamp,
            "--snapshot-hash",
            "snap",
            "--payload",
            json.dumps({"source": "sec_edgar", "thesis": "rates"}),
            "--db",
            str(allowed_db),
        ],
    )
    assert shared.exit_code == 0, shared.output
    assert allowed_store.connection.execute(
        "SELECT COUNT(*) FROM share_request WHERE status = 'pending'"
    ).fetchone()[0] == 1

    allowed_archive = tmp_path / "allowed-archive"
    archived = runner.invoke(
        app,
        [
            "archive",
            "export",
            "--out",
            str(allowed_archive),
            "--as-of",
            stamp,
            "--db",
            str(allowed_db),
        ],
    )
    assert archived.exit_code == 0, archived.output
    assert (allowed_archive / "manifest.json").exists()


def test_share_gate_reads_store_provenance_when_payload_is_silent() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("tiingo:ACME", source="tiingo"))
    assert sources_for_as_of(store, AS_OF) == ("tiingo",)

    with pytest.raises(LicenseExportDenied) as denied:
        _share(store, {"thesis": "rates from tiingo"})

    assert denied.value.source == "tiingo"
    assert denied.value.reason == "denied_source"
    assert "tiingo" in str(denied.value)
    assert store.connection.execute("SELECT COUNT(*) FROM share_request").fetchone()[0] == 0
    rows = store.connection.execute(
        "SELECT payload FROM audit_entry WHERE kind = 'license_export_denied'"
    ).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0]["payload"])["reason"] == "denied_source"


def test_payload_source_cannot_bypass_store_provenance() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("tiingo:ACME", source="tiingo"))

    with pytest.raises(LicenseExportDenied) as denied:
        _share(store, {"thesis": "rates", "source": "tiingo"})

    assert denied.value.source == "tiingo"
    assert store.connection.execute("SELECT COUNT(*) FROM share_request").fetchone()[0] == 0
    assert (
        store.connection.execute(
            "SELECT COUNT(*) FROM audit_entry WHERE kind = 'license_export_denied'"
        ).fetchone()[0]
        == 1
    )


def test_payload_denied_source_is_refused_without_a_store_row() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("sec:ACME", source="sec_edgar"))

    with pytest.raises(LicenseExportDenied) as denied:
        _share(store, {"thesis": "rates", "source": "tiingo"})

    assert denied.value.source == "tiingo"
    assert store.connection.execute("SELECT COUNT(*) FROM share_request").fetchone()[0] == 0
    assert (
        store.connection.execute(
            "SELECT COUNT(*) FROM audit_entry WHERE kind = 'license_export_denied'"
        ).fetchone()[0]
        == 1
    )


def test_allowed_store_provenance_allows_share() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("sec:ACME", source="sec_edgar"))
    assert sources_for_as_of(store, AS_OF) == ("sec_edgar",)

    request = _share(store, {"thesis": "rates"})

    assert request.status == "pending"
    assert store.connection.execute("SELECT COUNT(*) FROM share_request").fetchone()[0] == 1
    assert (
        store.connection.execute(
            "SELECT COUNT(*) FROM audit_entry WHERE kind = 'license_export_denied'"
        ).fetchone()[0]
        == 0
    )


def test_empty_provenance_is_refused_not_shared() -> None:
    store = JanusStore(":memory:")

    with pytest.raises(LicenseExportDenied) as denied:
        _share(store, {"thesis": "rates"})

    assert denied.value.reason == "unknown_provenance"
    assert "unknown_provenance" in str(denied.value)
    assert store.connection.execute("SELECT COUNT(*) FROM share_request").fetchone()[0] == 0
    rows = store.connection.execute(
        "SELECT payload FROM audit_entry WHERE kind = 'license_export_denied'"
    ).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0]["payload"])["reason"] == "unknown_provenance"


def test_rss_default_posture_denies_redistribution() -> None:
    posture = BUILTIN_POSTURES["rss"]
    assert posture.storage is LicenseDecision.ALLOWED
    assert posture.export is LicenseDecision.ALLOWED
    assert posture.share is LicenseDecision.DENIED
    assert posture.attribution == "Publisher of each feed item"


def test_payload_source_scan_is_recursive_and_sorted() -> None:
    payload = {
        "source": "tiingo",
        "nested": [{"sources": ["yfinance", "sec_edgar"]}],
        "other": {"source": "tiingo"},
    }
    assert sources_in_payload(payload) == ("sec_edgar", "tiingo", "yfinance")
    assert sources_in_payload({"nothing": True}) == ()
