"""The four-section daily brief: `janus brief --as-of` without an entity.

These tests pin the card's acceptance criteria: four sections always print,
every fact carries a stored source id and the as-of it was read at, output is
byte-identical across runs, and an as-of before the store's coverage errors
instead of printing an empty brief.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind, Thesis
from janus.memory.store import JanusStore

runner = CliRunner()
SECTIONS = ("regime", "breadth", "watchlist changes", "thesis alerts")
END = datetime(2026, 11, 27, 21, tzinfo=timezone.utc)
AS_OF = "2026-11-28"


def _obs(
    store: JanusStore,
    entity: str,
    stamp: datetime,
    close: float = 0.0,
    kind: ObservationKind = ObservationKind.price,
) -> None:
    value = {"close": close} if kind is ObservationKind.price else {"title": "note"}
    store.insert_observation(
        Observation(
            id=f"{kind.value}:{entity}:{stamp.date().isoformat()}",
            entity_id=entity,
            kind=kind,
            source="test",
            published_at=stamp,
            observed_at=stamp,
            value=value,
            raw_hash="test",
        )
    )


def _seed(store: JanusStore) -> None:
    for entity, start in (("SPY", 400.0), ("ACME", 100.0), ("BETA", 50.0)):
        for index in range(250):
            _obs(store, entity, END - timedelta(days=249 - index), start + index * 0.1)
    _obs(store, "ACME", datetime(2026, 11, 25, 14, tzinfo=timezone.utc), kind=ObservationKind.news)
    for thesis_id, created in (
        ("thesis-acme-1", datetime(2026, 10, 1, tzinfo=timezone.utc)),
        # Written about the same earlier date but stored after the as-of: lookahead.
        ("thesis-acme-later", datetime(2026, 12, 1, tzinfo=timezone.utc)),
    ):
        store.insert_thesis(
            Thesis(
                id=thesis_id,
                entity_id="ACME",
                horizon="6m",
                statement=f"Margins expand ({thesis_id})",
                created_at=created,
                as_of=datetime(2026, 10, 1, tzinfo=timezone.utc),
            )
        )


def _run(db: Path, *extra: str):
    return runner.invoke(
        app,
        ["brief", "--as-of", AS_OF, "--watchlist", "ACME,BETA", "--db", str(db), *extra],
    )


def _sections(output: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    current: str | None = None
    for line in output.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            found[current] = []
        elif current is not None and line.strip():
            found[current].append(line)
    return found


def test_empty_store_prints_four_sections_with_insufficient_lines(tmp_path: Path) -> None:
    result = _run(tmp_path / "empty.db")

    assert result.exit_code == 0, result.output
    sections = _sections(result.output)
    assert list(sections) == list(SECTIONS)
    for name, lines in sections.items():
        assert lines and all(line.startswith("insufficient data — ") for line in lines), name


def test_every_fact_cites_source_id_and_as_of(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    _seed(store)

    result = _run(db)

    assert result.exit_code == 0, result.output
    sections = _sections(result.output)
    assert set(sections) == set(SECTIONS)
    assert "thesis-acme-later" not in result.output
    for name, lines in sections.items():
        for fact in (line for line in lines if not line.startswith("insufficient data — ")):
            assert "[source=" in fact, f"{name} fact without source: {fact}"
            assert "as_of=" in fact, f"{name} fact without as_of: {fact}"


def test_two_runs_are_byte_identical_and_json_matches(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db)))

    first, second = _run(db), _run(db)
    first_json, second_json = _run(db, "--json"), _run(db, "--json")

    assert first.exit_code == 0, first.output
    assert first.output == second.output
    payload = json.loads(first_json.output)
    assert payload == json.loads(second_json.output)
    assert [section["name"] for section in payload["sections"]] == list(SECTIONS)
    for section in payload["sections"]:
        for line in section["lines"]:
            if line["text"].startswith("insufficient data — "):
                assert line["source"] is None
            else:
                assert line["source"] and line["as_of"] == payload["as_of"]
    for section in payload["sections"]:
        for line in section["lines"]:
            assert line["text"] in first.output


def test_as_of_before_earliest_covered_date_exits_nonzero(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db)))

    result = runner.invoke(
        app, ["brief", "--as-of", "2026-01-01", "--watchlist", "ACME", "--db", str(db)]
    )

    assert result.exit_code != 0
    assert "earliest" in result.output.lower()
    assert "## regime" not in result.output


def test_known_facts_carry_structured_values_matching_the_text(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db)))

    result = _run(db, "--json")

    assert result.exit_code == 0, result.output
    sections = {section["name"]: section for section in json.loads(result.output)["sections"]}

    regime = sections["regime"]["lines"][0]
    values = regime["values"]
    assert values["kind"] == "regime"
    assert f"regime={values['regime']}" in regime["text"]
    assert f"volatility={values['volatility']:.2f}" in regime["text"]
    assert f"trend={values['trend']:.2f}" in regime["text"]
    assert f"breadth={values['breadth']:.3f}" in regime["text"]
    assert f"benchmark={values['benchmark']}" in regime["text"]
    assert values["benchmark"] == "ACME"
    assert values["trend_window"] == 200
    assert values["volatility_window"] == 20

    breadth = sections["breadth"]["lines"][0]
    values = breadth["values"]
    assert values["kind"] == "breadth"
    assert values["covered"] >= 1
    assert f"breadth={values['value']:.3f}" in breadth["text"]
    assert values["window"] == 200

    change = sections["watchlist changes"]["lines"][0]
    values = change["values"]
    assert values["kind"] == "entity_change"
    assert values["entity_id"] == "ACME"
    assert values["days"] == 7
    assert f"{values['count']} observations" in change["text"]
    assert isinstance(values["kinds"], dict) and values["kinds"]["price"] >= 1
    assert isinstance(values["close"], float)

    alert = sections["thesis alerts"]["lines"][0]
    values = alert["values"]
    assert values["kind"] == "thesis"
    assert values["thesis_id"] == "thesis-acme-1"
    assert values["status"] == "active"
    assert values["statement"] in alert["text"]


def test_insufficient_facts_do_not_carry_fabricated_values(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["brief", "--as-of", AS_OF, "--db", str(tmp_path / "empty.db"), "--json"],
    )

    assert result.exit_code == 0, result.output
    for section in json.loads(result.output)["sections"]:
        for line in section["lines"]:
            assert line["text"].startswith("insufficient data — ")
            assert "values" not in line
