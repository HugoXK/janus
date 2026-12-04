"""Claim-level citation audit for the four-section brief (card #142).

The audit is a pure read over the same payload the brief renders. These tests
pin the card's contract: refs resolve per token, strength is the weakest link,
breadth is capped by its uncited 200-close window, lookahead is removed from
both sides of the ratio, and the CLI fails closed with 3 for an audit that does
not clear its threshold.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval import citation_audit
from janus.eval.citation_audit import CitationAuditError, audit_brief
from janus.memory.models import Observation, ObservationKind, Thesis
from janus.memory.spans import SourceSpan, SpanStore
from janus.memory.store import JanusStore

runner = CliRunner()
END = datetime(2026, 11, 27, 21, tzinfo=timezone.utc)
AS_OF = datetime(2026, 11, 28, tzinfo=timezone.utc)


def _price(store: JanusStore, entity: str, close_at: float, days: int = 250) -> None:
    for index in range(days):
        stamp = END - timedelta(days=days - 1 - index)
        obs_id = f"price:{entity}:{stamp.date().isoformat()}"
        store.insert_observation(
            Observation(
                id=obs_id,
                entity_id=entity,
                kind=ObservationKind.price,
                source="test",
                published_at=stamp,
                observed_at=stamp,
                value={"close": close_at + index * 0.1},
                raw_hash=f"raw:{obs_id}",
            )
        )


def _seed(store: JanusStore) -> None:
    for entity, close_at in (("SPY", 400.0), ("ACME", 100.0), ("BETA", 50.0)):
        _price(store, entity, close_at)
    store.insert_thesis(
        Thesis(
            id="thesis-acme-1",
            entity_id="ACME",
            horizon="6m",
            statement="Margins expand",
            created_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
            as_of=datetime(2026, 10, 1, tzinfo=timezone.utc),
        )
    )


def _span(store: JanusStore, observation_id: str) -> None:
    observation = store.get_observation(observation_id)
    assert observation is not None
    SpanStore(store).add(
        SourceSpan(
            id=f"span:{observation_id}",
            observation_id=observation_id,
            blob_hash=observation.raw_hash,
            locator="row=1",
            excerpt="fixture excerpt",
        )
    )


def _audit(store: JanusStore):
    return audit_brief(store, AS_OF, watchlist=("ACME", "BETA"), benchmark="SPY")


def _section(store: JanusStore, name: str):
    audit = _audit(store)
    return audit, [claim for claim in audit.claims if claim.section == name]


def test_four_sections_resolve_expected_kinds_and_ref_counts() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    _span(store, "price:SPY:2026-11-27")
    _span(store, "price:ACME:2026-11-27")
    _span(store, "price:BETA:2026-11-27")

    audit = _audit(store)
    def claims(name: str):
        return [claim for claim in audit.claims if claim.section == name]

    regime = claims("regime")
    breadth = claims("breadth")
    changes = claims("watchlist changes")
    thesis = claims("thesis alerts")

    assert len(regime) == 1 and len(regime[0].refs) == 1
    assert regime[0].refs[0].kind == "span"
    assert len(breadth) == 1 and len(breadth[0].refs) == 2
    assert {ref.kind for ref in breadth[0].refs} == {"span"}
    assert len(changes) == 2 and all(len(claim.refs) == 2 for claim in changes)
    # First/last price in the window: the last one carries the span.
    assert {ref.kind for claim in changes for ref in claim.refs} == {
        "observation",
        "span",
    }
    assert len(thesis) == 1 and len(thesis[0].refs) == 1
    assert thesis[0].refs[0].kind == "thesis"


def test_breadth_is_capped_at_observation_strength() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    _span(store, "price:ACME:2026-11-27")
    _span(store, "price:BETA:2026-11-27")

    audit, breadth = _section(store, "breadth")

    assert breadth[0].strength == 2
    assert "window_uncited" in breadth[0].issues
    assert audit.window_uncited == 1
    assert audit.span_backed == 0
    assert audit.coverage == 1.0
    assert audit.strength_score == round(10 / 15, 6)


def test_audit_is_byte_stable_and_hash_is_recomputable() -> None:
    store = JanusStore(":memory:")
    _seed(store)
    _span(store, "price:SPY:2026-11-27")

    first = json.dumps(_audit(store).to_dict(), sort_keys=True)
    second = json.dumps(_audit(store).to_dict(), sort_keys=True)

    assert first == second
    payload = json.loads(first)
    digest = payload.pop("audit_hash")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == digest


def test_coverage_denominator_excludes_insufficient_lines() -> None:
    audit = audit_brief(JanusStore(":memory:"), AS_OF)

    assert audit.claims == ()
    assert len(audit.insufficient) == 4
    assert {item.section for item in audit.insufficient} == {
        "regime",
        "breadth",
        "watchlist changes",
        "thesis alerts",
    }
    payload = audit.to_dict()
    assert payload["status"] == "no_claims"
    assert "coverage" not in payload
    assert "strength_score" not in payload


def test_lookahead_is_removed_from_both_denominator_and_numerator(monkeypatch) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    future = Observation(
        id="future",
        entity_id="ACME",
        kind=ObservationKind.news,
        source="test",
        published_at=AS_OF + timedelta(days=1),
        value={"title": "tomorrow"},
        raw_hash="future",
    )
    store.insert_observation(future)
    payload = citation_audit.render_market_brief(store, AS_OF, watchlist=("ACME", "BETA"))
    payload["sections"][3]["lines"] = [
        {"text": "future line [source=future as_of=x]", "source": "future", "as_of": payload["as_of"]}
    ]
    monkeypatch.setattr(citation_audit, "render_market_brief", lambda *a, **k: payload)

    audit = audit_brief(store, AS_OF, watchlist=("ACME", "BETA"))

    assert audit.lookahead == 1
    assert audit.claims[-1].issues == ("lookahead",)
    assert audit.to_dict()["coverage"] == 1.0
    assert len(audit.to_dict()["lookahead_claims"]) == 1


def test_stale_stamp_is_an_issue_but_not_a_lookahead(monkeypatch) -> None:
    store = JanusStore(":memory:")
    _seed(store)
    payload = citation_audit.render_market_brief(store, AS_OF, watchlist=("ACME", "BETA"))
    payload["sections"][2]["lines"][0]["as_of"] = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(citation_audit, "render_market_brief", lambda *a, **k: payload)

    audit = audit_brief(store, AS_OF, watchlist=("ACME", "BETA"))

    assert audit.stale_stamp == 1
    assert any("stale_stamp" in claim.issues for claim in audit.claims)
    assert audit.lookahead == 0


def test_naive_as_of_is_an_explicit_error() -> None:
    with pytest.raises(CitationAuditError, match="timezone"):
        audit_brief(JanusStore(":memory:"), datetime(2026, 11, 28))


def _conflict_store(*, keyed: bool) -> JanusStore:
    store = JanusStore(":memory:")
    if keyed:
        for obs_id, value in (("conflict-a", 1.0), ("conflict-b", 2.0)):
            store.insert_observation(
                Observation(
                    id=obs_id,
                    entity_id="CONF",
                    kind=ObservationKind.fundamental,
                    source="test",
                    published_at=datetime(2026, 11, 26, tzinfo=timezone.utc),
                    value={"fact": "eps", "value": value},
                    raw_hash=obs_id,
                )
            )
    else:
        for obs_id, title in (("headline-a", "a"), ("headline-b", "b")):
            store.insert_observation(
                Observation(
                    id=obs_id,
                    entity_id="CONF",
                    kind=ObservationKind.news,
                    source="test",
                    published_at=datetime(2026, 11, 26, tzinfo=timezone.utc),
                    value={"title": title},
                    raw_hash=obs_id,
                )
            )
    return store


def test_unkeyed_headlines_do_not_report_a_conflict() -> None:
    audit = audit_brief(_conflict_store(keyed=False), AS_OF, watchlist=("CONF",))

    assert audit.claims[0].conflict is False
    assert audit.claims[0].conflict_keys == ()
    assert audit.conflict == 0


def test_keyed_different_values_report_a_conflict() -> None:
    audit = audit_brief(_conflict_store(keyed=True), AS_OF, watchlist=("CONF",))

    assert audit.claims[0].conflict is True
    assert audit.claims[0].conflict_keys == (("fundamental", "eps"),)
    assert audit.conflict == 1


def _run(db: Path, *extra: str):
    return runner.invoke(
        app,
        ["audit", "citations", "--as-of", AS_OF.isoformat(), "--db", str(db), *extra],
    )


def _combined(result) -> str:
    """Stdout plus stderr: failure lines are written to stderr on purpose."""

    return result.output + getattr(result, "stderr", "")


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory) -> Path:
    """One on-disk store for the CLI tests: per-insert fsync is the slow part."""

    db = tmp_path_factory.mktemp("citation-audit") / "janus.db"
    _seed(JanusStore(str(db)))
    return db


def test_cli_passes_on_a_fully_cited_brief(seeded_db: Path) -> None:
    result = _run(seeded_db, "--watchlist", "ACME,BETA")

    assert result.exit_code == 0, result.output
    assert "claims=5" in result.output
    assert "coverage=1.000000" in result.output
    assert "window_uncited" in result.output


def test_cli_json_is_deterministic_and_carries_the_hash(seeded_db: Path) -> None:
    first = _run(seeded_db, "--watchlist", "ACME,BETA", "--json")
    second = _run(seeded_db, "--watchlist", "ACME,BETA", "--json")

    assert first.exit_code == 0, first.output
    assert first.output == second.output
    payload = json.loads(first.stdout)
    digest = payload.pop("audit_hash")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == digest


def test_cli_missing_or_naive_as_of_exit_2(seeded_db: Path) -> None:
    missing = runner.invoke(app, ["audit", "citations", "--db", str(seeded_db)])
    naive = runner.invoke(
        app,
        [
            "audit",
            "citations",
            "--as-of",
            "2026-11-28T00:00:00",
            "--db",
            str(seeded_db),
        ],
    )

    assert missing.exit_code == 2, missing.output
    assert naive.exit_code == 2, naive.output
    assert "timezone" in naive.output


def test_cli_rejects_bad_min_coverage_and_empty_watchlist(seeded_db: Path) -> None:
    too_high = _run(seeded_db, "--min-coverage", "1.5")
    negative = _run(seeded_db, "--min-coverage", "-0.1")
    empty = _run(seeded_db, "--watchlist", "ACME,,BETA")

    assert too_high.exit_code == 2, too_high.output
    assert negative.exit_code == 2, negative.output
    assert empty.exit_code == 2, empty.output
    assert "empty" in empty.output


@pytest.mark.parametrize(
    "kind", ["missing_parent_dir", "path_is_a_directory", "corrupt_file"]
)
def test_cli_unopenable_store_exits_1_with_one_stable_line(
    tmp_path: Path, kind: str
) -> None:
    db = tmp_path / "janus.db"
    if kind == "missing_parent_dir":
        db = tmp_path / "no" / "such" / "dir" / "janus.db"
    elif kind == "path_is_a_directory":
        db.mkdir()
    else:
        db.write_bytes(b"this is not a sqlite database")

    result = _run(db, "--watchlist", "ACME")

    text = _combined(result)
    assert result.exit_code == 1, text
    assert "error [store_unavailable]: cannot open store:" in text
    assert "Traceback" not in text


def test_cli_unresolved_ref_exits_3_and_names_section_and_digest(
    seeded_db: Path, monkeypatch
) -> None:
    store = JanusStore(str(seeded_db))
    payload = citation_audit.render_market_brief(store, AS_OF, watchlist=("ACME", "BETA"))
    payload["sections"][3]["lines"] = [
        {
            "text": "ghost line [source=missing as_of=x]",
            "source": "missing",
            "as_of": payload["as_of"],
        }
    ]
    monkeypatch.setattr(citation_audit, "render_market_brief", lambda *a, **k: payload)

    result = _run(seeded_db, "--watchlist", "ACME,BETA", "--json")

    assert result.exit_code == 3, result.output
    assert "unresolved" in result.output
    audit = json.loads(result.stdout if hasattr(result, "stdout") else result.output)
    unresolved = audit["unresolved_claims"]
    assert unresolved and unresolved[0]["section"] == "thesis alerts"
    # The stable failure line, not just the roster, must name section and digest:
    # dropping either from core/janus/cli.py::audit_citations has to fail here.
    assert (
        f"unresolved refs in thesis alerts/{unresolved[0]['text_digest']}"
        in _combined(result)
    )


def test_cli_no_claims_exits_3_instead_of_reporting_full_coverage(
    tmp_path: Path,
) -> None:
    db = tmp_path / "empty.db"

    result = _run(db, "--json")

    assert result.exit_code == 3, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "no_claims"
    assert "coverage" not in payload
    assert "0.0" not in result.output
