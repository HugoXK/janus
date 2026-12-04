from __future__ import annotations

import io
import zipfile
from datetime import datetime, timezone

import httpx
import pytest

from janus.data.base import DataUnavailable
from janus.data.gdelt_gkg import (
    GDELTKGSource,
    decode_url,
    parse_locations,
    parse_tone,
    slice_timestamps,
)
from janus.memory.entities import Entity, EntityGraph
from janus.memory.models import ObservationKind
from janus.memory.store import JanusStore

START = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
END = datetime(2026, 1, 2, 12, 14, tzinfo=timezone.utc)

PERSONS = "Jane Doe,10;John Roe,20;Bob Smith,30"
ORGS = "Acme Rocket Co,40;Globex,50"
THEMES = "TAX_FNCACT,1;ECON_STOCKMARKET,2"
LOCATIONS = "1#New York#US##40.7128#-74.0060#123;1#London#GB##51.5074#-0.1278#456"
TONE = "1.5,2.0,-1.0,0.5,2.0,1.0,120"


def _row(
    *,
    url: str,
    date: str = "20260102120000",
    persons: str = PERSONS,
    orgs: str = ORGS,
    themes: str = THEMES,
    locations: str = LOCATIONS,
    tone: str = TONE,
    all_names: str = "",
    gid: str = "20260102120000-T1",
) -> str:
    row = [""] * 22
    row[0] = gid
    row[1] = date
    row[2] = "1"
    row[3] = "example.com"
    row[4] = url
    row[7] = themes
    row[8] = locations
    row[9] = persons
    row[10] = orgs
    row[11] = tone
    row[19] = all_names
    return "\t".join(row)


def _payload(rows: list[str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("20260102120000.gkg.csv", "\n".join(rows) + "\n")
    return buffer.getvalue()


def _source(rows: list[str], *, graph: EntityGraph | None = None) -> tuple[GDELTKGSource, list]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=_payload(rows))

    return (
        GDELTKGSource(
            client=httpx.Client(transport=httpx.MockTransport(handler)), graph=graph
        ),
        calls,
    )


def _graph() -> EntityGraph:
    graph = EntityGraph(JanusStore(":memory:"))
    graph.upsert(Entity(id="ACME", name="Acme Rocket Co"))
    graph.add_alias("Acme Rocket Co", "ACME")
    return graph


def test_gkg_extracts_typed_fields_and_links_entities() -> None:
    rows = [
        _row(url="https://example.com/a", gid="20260102120000-T1"),
        _row(url="https://example.com/b", gid="20260102120000-T2"),
    ]
    source, calls = _source(rows, graph=_graph())
    observations = source.fetch("ACME", START, END)

    assert len(calls) == 1
    assert len(observations) == 2
    first = observations[0]
    assert first.kind is ObservationKind.news
    assert first.value["url"] == "https://example.com/a"
    assert first.raw_uri == "https://example.com/a"
    assert [actor["kind"] for actor in first.value["actors"]].count("person") == 3
    assert [actor["kind"] for actor in first.value["actors"]].count("organization") == 2
    linked = [a for a in first.value["actors"] if a["name"] == "Acme Rocket Co"]
    assert linked and all(a["entity_id"] == "ACME" for a in linked)
    strangers = [a for a in first.value["actors"] if a["name"] != "Acme Rocket Co"]
    assert strangers and all(a["entity_id"] is None for a in strangers)
    assert first.value["themes"] == ["TAX_FNCACT", "ECON_STOCKMARKET"]
    assert len(first.value["locations"]) == 2
    assert first.value["locations"][0]["country_code"] == "US"
    assert first.value["tone"] == {"raw": 1.5, "scale": "gdelt -100..100"}


def test_missing_actors_and_truncated_tone_are_omitted_not_faked() -> None:
    rows = [
        _row(url="https://example.com/a", gid="20260102120000-T1"),
        _row(
            url="https://example.com/b",
            gid="20260102120000-T2",
            persons="",
            orgs="",
            themes="",
            locations="1#Nowhere#US##bad#-74.0#9;1#Paris#FR##48.8566#2.3522#7",
            tone="1.5,2.0",
            all_names="Acme Rocket Co",
        ),
    ]
    source, _ = _source(rows, graph=_graph())
    observations = source.fetch("ACME", START, END)

    assert len(observations) == 2
    bare = next(o for o in observations if o.value["url"].endswith("/b"))
    assert bare.value["actors"] == []
    assert bare.value["themes"] == []
    assert "tone" not in bare.value
    # One bad coordinate drops one location, never the whole record.
    assert [loc["name"] for loc in bare.value["locations"]] == ["Paris"]
    # The healthy record in the same batch keeps every field.
    healthy = next(o for o in observations if o.value["url"].endswith("/a"))
    assert healthy.value["tone"]["raw"] == 1.5
    assert len(healthy.value["locations"]) == 2


def test_unusable_url_is_skipped_with_a_counted_reason() -> None:
    rows = [
        _row(url="https://example.com/a", gid="20260102120000-T1"),
        _row(url="not a url", gid="20260102120000-T2"),
    ]
    source, _ = _source(rows, graph=_graph())
    observations = source.fetch("ACME", START, END)

    assert [o.value["url"] for o in observations] == ["https://example.com/a"]
    assert source.skipped_reasons() == {"unusable url": 1}


def test_undecodable_payload_is_counted_and_does_not_abort_the_batch() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=b"not a zip")

    source = GDELTKGSource(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert source.fetch("ACME", START, END) == []
    assert source.skipped_reasons() == {"undecodable payload": 1}


def test_a_record_that_does_not_mention_the_entity_is_not_labelled_with_it() -> None:
    rows = [_row(url="https://example.com/a", persons="Someone Else,10", orgs="Other Co,20")]
    source, _ = _source(rows, graph=_graph())
    assert source.fetch("ACME", START, END) == []


def test_same_fixture_is_deterministic() -> None:
    rows = [_row(url="https://example.com/a"), _row(url="https://example.com/b")]
    first, _ = _source(rows, graph=_graph())
    second, _ = _source(rows, graph=_graph())
    left = [(o.id, o.value) for o in first.fetch("ACME", START, END)]
    right = [(o.id, o.value) for o in second.fetch("ACME", START, END)]
    assert left == right


def test_window_is_bounded_by_slice_count() -> None:
    source = GDELTKGSource(max_slices=2)
    with pytest.raises(DataUnavailable, match="max_slices=2"):
        source.fetch("ACME", START, START.replace(hour=14))


def test_parse_helpers_validate_input() -> None:
    assert decode_url("javascript:alert(1)") is None
    assert decode_url("https://example.com/x") == "https://example.com/x"
    assert parse_tone("") is None
    assert parse_tone("nan,1,2,3,4,5,6") is None
    assert parse_locations("1#X#US##91.0#0.0#1") == []
    # Only 15-minute boundaries are requested, once each.
    stamps = slice_timestamps(START, END)
    assert [s.strftime("%H%M") for s in stamps] == ["1200"]


def test_asof_cli_prints_the_observation_and_its_citation_url(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    rows = [_row(url="https://example.com/a")]
    source, _ = _source(rows, graph=_graph())
    observations = source.fetch("ACME", START, END)

    db = tmp_path / "janus.db"
    store = JanusStore(db)
    for observation in observations:
        store.insert_observation(observation)
    monkeypatch.setenv("JANUS_DB", str(db))

    run = CliRunner().invoke(app, ["asof", "ACME", "2026-01-03T00:00:00+00:00"])
    assert run.exit_code == 0, run.output
    assert "https://example.com/a" in run.output
