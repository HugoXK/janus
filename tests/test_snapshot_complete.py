"""A hash-addressed snapshot must be the record, or say it is a prefix (#510).

`janus snapshot` reused the list page bound (200 rows) without saying so: an
entity with 250 observations at `T` got `count=200` and a hash over a prefix of
its own history. The payload now carries the measured total at the same cut and
`truncated` when the page did not hold it; the hash keeps the construction it
always had, so a hash already quoted for a complete record does not move.

The fixtures put the counts exactly on the boundary — 249, 250 — because the
defect is invisible at 1 row and indistinguishable from a page change at 201.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from typer.testing import CliRunner

from janus.cli import app
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

T = datetime(2026, 4, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)

runner = CliRunner()


def _observation(index: int, *, published_at: datetime) -> Observation:
    return Observation(
        id=f"obs-{index:03d}",
        entity_id="ACME",
        kind=ObservationKind.news,
        source="test",
        published_at=published_at,
        value={"headline": f"row {index}"},
        raw_hash=f"hash-{index}",
    )


def _store(count: int, *, path: str = ":memory:") -> JanusStore:
    store = JanusStore(path)
    for index in range(count):
        store.insert_observation(_observation(index, published_at=T - timedelta(hours=1)))
    return store


def _canonical_hash(payload: dict) -> str:
    """The construction `snapshot()` has always hashed: entity, instant, rows."""

    hashed = {
        "entity_id": payload["entity_id"],
        "as_of": payload["as_of"],
        "observations": payload["observations"],
    }
    canonical = json.dumps(hashed, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_a_small_snapshot_is_complete_and_unmarked() -> None:
    payload = JanusService(_store(3)).snapshot("ACME", T)

    assert payload["count"] == 3
    assert payload["truncated"] is False
    assert payload["total_at_as_of"] == 3
    assert payload["snapshot_hash"] == _canonical_hash(payload)


def test_two_hundred_and_forty_nine_rows_fit_the_page() -> None:
    payload = JanusService(_store(249)).snapshot("ACME", T)

    assert payload["count"] == 249
    assert payload["truncated"] is False
    assert payload["total_at_as_of"] == 249


def test_two_hundred_and_fifty_rows_are_the_record_not_a_page() -> None:
    payload = JanusService(_store(250)).snapshot("ACME", T)

    # The list page bound is 200; a snapshot may not stop there.
    assert payload["count"] == 250
    assert payload["truncated"] is False
    assert payload["total_at_as_of"] == 250
    assert payload["snapshot_hash"] == _canonical_hash(payload)


def test_a_record_larger_than_the_ceiling_says_it_was_cut(monkeypatch) -> None:
    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "220")
    payload = JanusService(_store(250)).snapshot("ACME", T)

    assert payload["count"] == 220
    assert payload["truncated"] is True
    assert payload["total_at_as_of"] == 250
    # The hash still covers exactly the rows that were reported.
    assert payload["snapshot_hash"] == _canonical_hash(payload)


def test_raising_the_ceiling_completes_the_record_and_moves_the_hash(
    monkeypatch,
) -> None:
    store = _store(250)
    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "220")
    cut = JanusService(store).snapshot("ACME", T)

    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "1000")
    complete = JanusService(store).snapshot("ACME", T)

    assert complete["count"] == 250
    assert complete["truncated"] is False
    assert complete["total_at_as_of"] == 250
    assert complete["snapshot_hash"] == _canonical_hash(complete)
    assert complete["snapshot_hash"] != cut["snapshot_hash"]


def test_the_later_row_never_appears() -> None:
    store = _store(250)
    store.insert_observation(_observation(999, published_at=T + DAY))
    payload = JanusService(store).snapshot("ACME", T)

    assert payload["total_at_as_of"] == 250
    assert all(row["id"] != "obs-999" for row in payload["observations"])


def test_count_and_list_do_not_drift() -> None:
    store = _store(250)

    for mode in ("published", "observed"):
        counted = store.count_observations_as_of("ACME", T, mode=mode)
        listed = store.query_observations_as_of("ACME", T, mode=mode, limit=None)
        assert counted == len(listed)


def test_the_snapshot_is_byte_identical_on_a_second_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "220")
    path = tmp_path / "janus.db"
    store = _store(250, path=str(path))
    store.close()

    env = {"JANUS_DB": str(path), "JANUS_MCP_MAX_LIMIT": "220"}
    args = ["snapshot", "ACME", "--as-of", T.isoformat(), "--json"]
    first = runner.invoke(app, args, env=env)
    second = runner.invoke(app, args, env=env)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.output == second.output
    assert json.loads(first.output)["truncated"] is True


def test_the_text_line_names_the_cut(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "220")
    path = tmp_path / "janus.db"
    store = _store(250, path=str(path))
    store.close()

    result = runner.invoke(
        app,
        ["snapshot", "ACME", "--as-of", T.isoformat(), "--out", str(tmp_path / "s.json")],
        env={"JANUS_DB": str(path), "JANUS_MCP_MAX_LIMIT": "220"},
    )

    assert result.exit_code == 0, result.output
    assert "count=220" in result.output
    assert "truncated=true total=250" in result.output


def test_the_written_file_carries_the_marker(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_MCP_MAX_LIMIT", "220")
    path = tmp_path / "janus.db"
    store = _store(250, path=str(path))
    store.close()
    out = tmp_path / "snapshot.json"

    result = runner.invoke(
        app,
        ["snapshot", "ACME", "--as-of", T.isoformat(), "--out", str(out)],
        env={"JANUS_DB": str(path), "JANUS_MCP_MAX_LIMIT": "220"},
    )

    assert result.exit_code == 0, result.output
    written = json.loads(out.read_text())
    assert written["truncated"] is True
    assert written["total_at_as_of"] == 250
    assert written["snapshot_hash"] == _canonical_hash(written)


def test_a_complete_snapshot_written_to_a_file_is_not_marked(tmp_path) -> None:
    path = tmp_path / "janus.db"
    store = _store(3, path=str(path))
    store.close()
    out = tmp_path / "snapshot.json"

    result = runner.invoke(
        app,
        ["snapshot", "ACME", "--as-of", T.isoformat(), "--out", str(out)],
        env={"JANUS_DB": str(path)},
    )

    assert result.exit_code == 0, result.output
    written = json.loads(out.read_text())
    assert written["truncated"] is False
    assert written["count"] == 3
    assert written["snapshot_hash"] == _canonical_hash(written)


def test_count_matches_a_kind_and_snapshot_scoped_page() -> None:
    store = JanusStore(":memory:")
    rows = [
        ("o1", ObservationKind.price, "snap-price"),
        ("o2", ObservationKind.news, "snap-news"),
        ("o3", ObservationKind.news, "snap-news"),
    ]
    for observation_id, kind, snapshot_id in rows:
        store.insert_observation(
            Observation(
                id=observation_id,
                entity_id="ACME",
                kind=kind,
                source="wire",
                published_at=T - timedelta(hours=1),
                observed_at=T - timedelta(hours=1),
                value={"value": observation_id},
                raw_hash=f"hash-{observation_id}",
                snapshot_id=snapshot_id,
            )
        )

    for mode in ("published", "observed"):
        # The unfiltered count is unchanged: all three rows are in the window.
        assert store.count_observations_as_of("ACME", T, mode=mode) == 3

        news_page = store.query_observations_as_of(
            "ACME", T, kind=ObservationKind.news, mode=mode, limit=None
        )
        assert store.count_observations_as_of(
            "ACME", T, kind=ObservationKind.news, mode=mode
        ) == len(news_page) == 2

        snapshot_page = store.query_observations_as_of(
            "ACME", T, snapshot_id="snap-news", mode=mode, limit=None
        )
        assert store.count_observations_as_of(
            "ACME", T, snapshot_id="snap-news", mode=mode
        ) == len(snapshot_page) == 2
        assert store.count_observations_as_of(
            "ACME", T, snapshot_id="snap-price", mode=mode
        ) == len(
            store.query_observations_as_of(
                "ACME", T, snapshot_id="snap-price", mode=mode, limit=None
            )
        ) == 1
