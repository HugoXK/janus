from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone

import pytest

from janus.analysis.consensus import (
    ConsensusAmbiguousError,
    ConsensusFormatError,
    ConsensusHistoryError,
    ConsensusNotFoundError,
    ConsensusStore,
    revision,
    surprise,
)
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
_SECOND = timedelta(seconds=1)
_MICRO = timedelta(microseconds=1)


def _payload(eps: float = 1.20) -> dict:
    return {
        "entity_id": "ACME",
        "source": "manual",
        "published_at": T0.isoformat(),
        "points": [
            {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": eps},
            {"kind": "estimate", "metric": "revenue", "period": "2026Q1", "value": 100.0},
            {
                "kind": "guidance",
                "metric": "eps",
                "period": "2026Q1",
                "low": 1.15,
                "high": 1.25,
            },
        ],
    }


def test_import_is_deterministic_and_idempotent() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = consensus.import_snapshot(_payload())
    second = consensus.import_snapshot(_payload())

    assert [point.id for point in first] == [point.id for point in second]
    assert len(first) == 3
    rows = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert rows == 3


def test_guidance_range_uses_midpoint_and_validates() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    points = consensus.import_snapshot(_payload())

    guidance = [point for point in points if point.kind == "guidance"]
    assert guidance[0].midpoint == pytest.approx(1.20)

    broken = _payload()
    broken["points"] = [
        {"kind": "guidance", "metric": "eps", "period": "2026Q1", "low": 2.0, "high": 1.0}
    ]
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(broken)


def test_naive_and_unknown_metric_are_explicit_errors() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    naive = _payload()
    naive["published_at"] = "2026-02-01T00:00:00"
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(naive)

    broken = _payload()
    broken["points"] = [
        {"kind": "estimate", "metric": "ebitda", "period": "2026Q1", "value": 1.0}
    ]
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(broken)


def test_reimport_keeps_the_first_observed_time() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = consensus.import_snapshot(_payload())[0]
    consensus.import_snapshot(_payload())

    stored = store.connection.execute(
        "SELECT observed_at FROM consensus_point WHERE id = ?", (first.id,)
    ).fetchone()
    assert datetime.fromisoformat(stored["observed_at"]) == first.observed_at
    count = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert count == 3


def test_latest_answers_the_clock_the_mode_names() -> None:
    # Published 2026-03-01, imported 2026-03-05: at 2026-03-03 the world knew
    # the number, this system had not ingested it yet.
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    observed = datetime(2026, 3, 5, tzinfo=timezone.utc)
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus.import_snapshot(payload, observed_at=observed)

    between = datetime(2026, 3, 3, tzinfo=timezone.utc)
    published_points = consensus.latest("ACME", as_of=between)
    observed_points = consensus.latest("ACME", as_of=between, mode="observed")

    assert len(published_points) == 3
    assert observed_points == []
    assert published_points[0].published_at == published


def test_observed_mode_sees_the_point_once_it_is_imported() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    observed = datetime(2026, 3, 5, tzinfo=timezone.utc)
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus.import_snapshot(payload, observed_at=observed)

    # The boundary is inclusive on the observation clock.
    before = consensus.latest("ACME", as_of=observed - _SECOND, mode="observed")
    at = consensus.latest("ACME", as_of=observed, mode="observed")

    assert before == []
    assert len(at) == 3
    assert all(point.observed_at == observed for point in at)


def test_bad_as_of_is_a_format_error_on_every_read_path() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload())

    key = {"metric": "eps", "period": "2026Q1"}
    for bad in (None, "2026-11-28", datetime(2026, 3, 1)):
        for read in (
            lambda stamp: consensus.latest("ACME", as_of=stamp),
            lambda stamp: consensus.require("ACME", as_of=stamp),
            lambda stamp: consensus.history("ACME", as_of=stamp, **key),
            lambda stamp: revision(consensus, "ACME", as_of=stamp, **key),
            lambda stamp: surprise(consensus, "ACME", as_of=stamp, actual=1.0, **key),
        ):
            with pytest.raises(
                ConsensusFormatError,
                match="as_of must be a timezone-aware datetime",
            ):
                read(bad)


def test_not_found_message_names_the_clock_once() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    stamp = datetime(2026, 3, 3, tzinfo=timezone.utc)

    with pytest.raises(ConsensusNotFoundError) as observed:
        consensus.require("ACME", as_of=stamp, mode="observed")
    assert str(observed.value) == (
        f"no consensus for ACME: no observed_at point at or before {stamp.isoformat()}"
    )

    with pytest.raises(ConsensusNotFoundError) as published:
        consensus.require("ACME", as_of=stamp)
    assert str(published.value) == (
        f"no consensus for ACME: no published_at point at or before {stamp.isoformat()}"
    )
    assert " at at " not in str(published.value)


def test_published_boundary_is_inclusive_on_both_read_paths() -> None:
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    store = JanusStore(":memory:")
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus = ConsensusStore(store)
    consensus.import_snapshot(payload, observed_at=published)

    assert len(consensus.latest("ACME", as_of=published)) == 3
    assert consensus.latest("ACME", as_of=published - _MICRO) == []
    key = {"metric": "eps", "period": "2026Q1"}
    assert len(consensus.history("ACME", as_of=published, **key)) == 1
    assert consensus.history("ACME", as_of=published - _MICRO, **key) == []


def test_observed_boundary_is_inclusive_on_both_read_paths() -> None:
    imported = datetime(2026, 3, 5, tzinfo=timezone.utc)
    store = JanusStore(":memory:")
    payload = _payload()
    payload["published_at"] = datetime(2026, 3, 1, tzinfo=timezone.utc).isoformat()
    consensus = ConsensusStore(store)
    consensus.import_snapshot(payload, observed_at=imported)

    assert len(consensus.latest("ACME", as_of=imported, mode="observed")) == 3
    assert consensus.latest("ACME", as_of=imported - _MICRO, mode="observed") == []
    key = {"metric": "eps", "period": "2026Q1"}
    assert (
        len(consensus.history("ACME", as_of=imported, mode="observed", **key)) == 1
    )
    assert (
        consensus.history("ACME", as_of=imported - _MICRO, mode="observed", **key)
        == []
    )


def test_require_names_the_clock_that_was_empty() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    observed = datetime(2026, 3, 5, tzinfo=timezone.utc)
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus.import_snapshot(payload, observed_at=observed)

    as_of = datetime(2026, 3, 3, tzinfo=timezone.utc)
    with pytest.raises(ConsensusNotFoundError) as error:
        consensus.require("ACME", as_of=as_of, mode="observed")
    assert "observed_at point at or before" in str(error.value)
    assert "published_at" not in str(error.value)

    assert len(consensus.require("ACME", as_of=as_of)) == 3


def test_history_respects_the_mode_as_well() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    second = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
    imported = datetime(2026, 3, 5, tzinfo=timezone.utc)
    for published, eps in ((first, 1.20), (second, 1.32)):
        payload = _payload(eps)
        payload["published_at"] = published.isoformat()
        consensus.import_snapshot(payload, observed_at=imported)

    as_of = datetime(2026, 3, 3, tzinfo=timezone.utc)
    published_history = consensus.history(
        "ACME", as_of=as_of, metric="eps", period="2026Q1"
    )
    observed_history = consensus.history(
        "ACME", as_of=as_of, metric="eps", period="2026Q1", mode="observed"
    )

    assert [point.published_at for point in published_history] == [first, second]
    assert observed_history == []

    later = datetime(2026, 3, 6, tzinfo=timezone.utc)
    observed_later = consensus.history(
        "ACME", as_of=later, metric="eps", period="2026Q1", mode="observed"
    )
    assert [point.published_at for point in observed_later] == [first, second]


def test_unknown_mode_is_rejected_before_any_query() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    with pytest.raises(ValueError, match="mode must be 'published' or 'observed'"):
        consensus.latest("ACME", as_of=T0, mode="guessed")
    with pytest.raises(ValueError, match="mode must be 'published' or 'observed'"):
        consensus.history(
            "ACME", as_of=T0, metric="eps", period="2026Q1", mode="guessed"
        )


def test_identical_points_in_one_snapshot_collapse_to_one_id() -> None:
    # Content-addressed ids make duplicates the same row; pinned so the collapse
    # is a documented property rather than a surprise.
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    payload = _payload()
    payload["points"].append(
        {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": 1.20}
    )

    points = consensus.import_snapshot(payload)

    assert len(points) == 3
    count = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert count == 3


def test_reimport_is_idempotent_across_two_store_handles(tmp_path) -> None:
    # The #207 lesson: idempotency has to hold across connections on one file,
    # not only across two calls on one connection.
    path = tmp_path / "janus.sqlite"
    first_store = JanusStore(str(path))
    first = ConsensusStore(first_store).import_snapshot(_payload())
    first_store.close()

    second_store = JanusStore(str(path))
    try:
        second = ConsensusStore(second_store).import_snapshot(_payload())
        stored = second_store.connection.execute(
            "SELECT observed_at FROM consensus_point WHERE id = ?", (first[0].id,)
        ).fetchone()
        count = second_store.connection.execute(
            "SELECT COUNT(*) FROM consensus_point"
        ).fetchone()[0]
    finally:
        second_store.close()

    assert [point.id for point in first] == [point.id for point in second]
    assert count == 3
    assert datetime.fromisoformat(stored["observed_at"]) == first[0].observed_at


AS_OF = datetime(2026, 3, 4, tzinfo=timezone.utc)


def _series(store: JanusStore, values: list[float], *, observed=None) -> None:
    for offset, eps in enumerate(values):
        payload = _payload(eps)
        payload["published_at"] = datetime(
            2026, 3, 1 + offset, tzinfo=timezone.utc
        ).isoformat()
        ConsensusStore(store).import_snapshot(payload, observed_at=observed)


def test_revision_reports_direction_change_and_percent() -> None:
    store = JanusStore(":memory:")
    _series(store, [1.20, 1.32])

    result = revision(
        ConsensusStore(store), "ACME", as_of=AS_OF, metric="eps", period="2026Q1"
    )

    assert (result.direction, result.previous, result.current) == ("up", 1.20, 1.32)
    assert result.change == pytest.approx(0.12)
    assert result.change_pct == pytest.approx(10.0)
    assert result.previous_id != result.current_id


def test_revision_needs_two_points_and_honours_the_mode() -> None:
    store = JanusStore(":memory:")
    _series(store, [1.20])
    with pytest.raises(ConsensusHistoryError, match="only 1 published_at point at or before"):
        revision(
            ConsensusStore(store), "ACME", as_of=AS_OF, metric="eps", period="2026Q1"
        )

    later = datetime(2026, 3, 5, tzinfo=timezone.utc)
    imported = JanusStore(":memory:")
    _series(imported, [1.20, 1.32], observed=later)
    as_of = datetime(2026, 3, 3, tzinfo=timezone.utc)
    consensus = ConsensusStore(imported)
    assert revision(
        consensus, "ACME", as_of=as_of, metric="eps", period="2026Q1"
    ).direction == "up"
    with pytest.raises(ConsensusHistoryError, match="only 0 observed_at point at or before"):
        revision(
            consensus, "ACME", as_of=as_of, metric="eps", period="2026Q1",
            mode="observed",
        )


def test_surprise_scores_beat_inline_miss_and_null_percent() -> None:
    store = JanusStore(":memory:")
    _series(store, [1.20])
    consensus = ConsensusStore(store)

    def score(actual: float) -> float:
        return surprise(
            consensus, "ACME", as_of=AS_OF, metric="eps", period="2026Q1",
            actual=actual,
        )

    assert score(1.45).direction == "beat"
    assert score(1.45).surprise == pytest.approx(0.25)
    assert score(0.0).surprise_pct == pytest.approx(-100.0)
    assert score(1.20).direction == "inline"
    assert score(1.10).direction == "miss"

    zero = JanusStore(":memory:")
    ConsensusStore(zero).import_snapshot(_payload(0.0))
    result = surprise(
        ConsensusStore(zero), "ACME", as_of=T0, metric="eps", period="2026Q1",
        actual=0.5,
    )
    assert result.surprise_pct is None
    assert result.surprise == pytest.approx(0.5)


def test_surprise_rejects_a_non_finite_actual() -> None:
    store = JanusStore(":memory:")
    ConsensusStore(store).import_snapshot(_payload())
    with pytest.raises(ConsensusFormatError):
        surprise(
            ConsensusStore(store), "ACME", as_of=T0, metric="eps", period="2026Q1",
            actual=float("inf"),
        )


def test_cli_consensus_import_show_revision_surprise(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    db, runner = str(tmp_path / "janus.sqlite"), CliRunner()
    as_of = "2026-03-03T00:00:00+00:00"
    for published, eps in (
        ("2026-03-01T00:00:00+00:00", 1.20),
        ("2026-03-02T00:00:00+00:00", 1.32),
    ):
        payload = _payload(eps)
        payload["published_at"] = published
        snapshot = tmp_path / "snap.json"
        snapshot.write_text(json.dumps(payload), encoding="utf-8")
        result = runner.invoke(app, ["consensus", "import", str(snapshot), "--db", db])
        assert result.exit_code == 0, result.output

    for args, expected in (
        (["show", "ACME", "--as-of", as_of, "--json"], ("1.32",)),
        (["revision", "ACME", "--as-of", as_of, "--metric", "eps",
          "--period", "2026Q1"], ("up", "0.12")),
        (["surprise", "ACME", "--as-of", as_of, "--metric", "eps",
          "--period", "2026Q1", "--actual", "1.45"], ("beat", "0.13")),
    ):
        result = runner.invoke(app, ["consensus", *args, "--db", db])
        assert result.exit_code == 0, result.output
        assert all(token in result.output for token in expected)

    # Both rows were imported just now, so the observed clock has nothing at
    # 2026-03-02T12:00Z and the error names that clock.
    hidden = runner.invoke(
        app,
        ["consensus", "show", "ACME", "--as-of", "2026-03-02T12:00:00+00:00",
         "--mode", "observed", "--db", db],
    )
    assert hidden.exit_code == 1
    assert "observed_at point at or before" in hidden.output


def test_history_message_names_the_count_and_one_clock() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus.import_snapshot(payload, observed_at=published)

    with pytest.raises(ConsensusHistoryError) as error:
        revision(
            consensus, "ACME", as_of=AS_OF, metric="eps", period="2026Q1"
        )
    assert str(error.value) == (
        "need at least two estimate points for ACME eps 2026Q1: "
        f"only 1 published_at point at or before {AS_OF.isoformat()}"
    )

    with pytest.raises(ConsensusHistoryError) as observed:
        revision(
            consensus, "ACME", as_of=AS_OF, metric="eps", period="2026Q1",
            mode="observed",
        )
    assert str(observed.value) == (
        "need at least two estimate points for ACME eps 2026Q1: "
        f"only 1 observed_at point at or before {AS_OF.isoformat()}"
    )


def test_neither_message_doubles_the_preposition() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)

    with pytest.raises(ConsensusNotFoundError) as missing:
        consensus.require("ACME", as_of=AS_OF)
    with pytest.raises(ConsensusHistoryError) as short:
        revision(consensus, "ACME", as_of=AS_OF, metric="eps", period="2026Q1")

    for message in (str(missing.value), str(short.value)):
        assert " at at " not in message
        assert "_at at" not in message


def test_not_found_renders_the_normalised_instant() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    offset = datetime(
        2026, 3, 3, 12, tzinfo=timezone(timedelta(hours=8))
    )

    with pytest.raises(ConsensusNotFoundError) as missing:
        consensus.require("ACME", as_of=offset)
    rendered = str(missing.value).rsplit(" at or before ", 1)[1]
    assert rendered.endswith("+00:00")
    assert datetime.fromisoformat(rendered) == offset

    with pytest.raises(ConsensusNotFoundError) as scored:
        surprise(
            consensus, "ACME", as_of=offset, metric="eps", period="2026Q1",
            actual=1.0,
        )
    rendered = str(scored.value).rsplit(" at or before ", 1)[1]
    assert rendered.endswith("+00:00")
    assert datetime.fromisoformat(rendered) == offset


def _tie_store() -> JanusStore:
    """Two snapshots published at the same instant that disagree on eps."""

    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    store = JanusStore(":memory:")
    for offset, eps in enumerate((1.20, 1.32)):
        payload = _payload(eps)
        payload["published_at"] = published.isoformat()
        ConsensusStore(store).import_snapshot(
            payload, observed_at=published + timedelta(days=offset)
        )
    return store


TIE_STAMP = "2026-03-01T12:00:00+00:00"
TIE_MESSAGE = f"ambiguous published_at: 2 points for ACME eps 2026Q1 share {TIE_STAMP}"


def test_ambiguous_same_instant_is_refused_by_latest_and_require() -> None:
    consensus = ConsensusStore(_tie_store())

    with pytest.raises(ConsensusAmbiguousError) as latest:
        consensus.latest("ACME", as_of=AS_OF)
    assert str(latest.value) == TIE_MESSAGE

    with pytest.raises(ConsensusAmbiguousError) as required:
        consensus.require("ACME", as_of=AS_OF)
    assert str(required.value) == TIE_MESSAGE


def test_ambiguity_does_not_depend_on_insertion_order() -> None:
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    messages = []
    for order in ((1.20, 1.32), (1.32, 1.20)):
        store = JanusStore(":memory:")
        for eps in order:
            payload = _payload(eps)
            payload["published_at"] = published.isoformat()
            ConsensusStore(store).import_snapshot(payload)
        with pytest.raises(ConsensusAmbiguousError) as error:
            ConsensusStore(store).latest("ACME", as_of=AS_OF)
        messages.append(str(error.value))

    assert messages[0] == messages[1] == TIE_MESSAGE


def test_history_keeps_both_tied_points_in_a_stable_order() -> None:
    points = ConsensusStore(_tie_store()).history(
        "ACME", as_of=AS_OF, metric="eps", period="2026Q1"
    )

    assert [point.published_at.isoformat() for point in points] == [TIE_STAMP, TIE_STAMP]
    assert points == sorted(points, key=lambda point: (point.published_at, point.id))
    assert len({point.id for point in points}) == 2


def test_ambiguity_follows_the_clock_the_mode_filters() -> None:
    consensus = ConsensusStore(_tie_store())

    # The publish clock ties; the ingest stamps differ because the two snapshots
    # were imported on different days.
    later = datetime(2026, 3, 5, tzinfo=timezone.utc)
    points = consensus.latest("ACME", as_of=later, mode="observed")

    estimates = [
        point.value
        for point in points
        if point.metric == "eps" and point.kind == "estimate"
    ]
    assert estimates == [1.32]


def test_revision_refuses_a_tied_last_pair() -> None:
    consensus = ConsensusStore(_tie_store())

    with pytest.raises(ConsensusAmbiguousError) as error:
        revision(consensus, "ACME", as_of=AS_OF, metric="eps", period="2026Q1")

    assert str(error.value) == (
        "cannot compute a revision for ACME eps 2026Q1: "
        f"last two published_at points share {TIE_STAMP}"
    )


CONTESTED_STAMP = "2026-02-01T12:00:00+00:00"
CONTESTED_LATER_STAMP = "2026-03-01T12:00:00+00:00"
CONTESTED_AS_OF = datetime(2026, 4, 1, tzinfo=timezone.utc)
CONTESTED_MESSAGE = (
    "cannot compute a revision for ACME eps 2026Q1: "
    f"2 points share {CONTESTED_STAMP} as the previous published_at stamp, "
    "so the previous value is ambiguous (candidate changes: 0.1, 0.2)"
)


def _window_store(rows: list[tuple[float, str]]) -> JanusStore:
    """One estimate snapshot per ``(eps, published_at)`` row, in the given order."""

    store = JanusStore(":memory:")
    for eps, published in rows:
        payload = _payload(eps)
        payload["published_at"] = published
        ConsensusStore(store).import_snapshot(payload)
    return store


def test_contested_window_refuses_a_historical_tie() -> None:
    # Measured case from #236: the tie sits one position before the last pair,
    # so the old last-two check passed and the hash silently chose `previous`.
    store = _window_store(
        [
            (1.0, CONTESTED_STAMP),
            (1.1, CONTESTED_STAMP),
            (1.2, CONTESTED_LATER_STAMP),
        ]
    )

    with pytest.raises(ConsensusAmbiguousError) as error:
        revision(
            ConsensusStore(store),
            "ACME",
            as_of=CONTESTED_AS_OF,
            metric="eps",
            period="2026Q1",
        )

    assert str(error.value) == CONTESTED_MESSAGE


def test_contested_window_message_ignores_insertion_order() -> None:
    messages = []
    for rows in (
        [(1.0, CONTESTED_STAMP), (1.1, CONTESTED_STAMP), (1.2, CONTESTED_LATER_STAMP)],
        [(1.1, CONTESTED_STAMP), (1.0, CONTESTED_STAMP), (1.2, CONTESTED_LATER_STAMP)],
    ):
        store = _window_store(rows)
        with pytest.raises(ConsensusAmbiguousError) as error:
            revision(
                ConsensusStore(store),
                "ACME",
                as_of=CONTESTED_AS_OF,
                metric="eps",
                period="2026Q1",
            )
        messages.append(str(error.value))

    assert messages[0] == messages[1] == CONTESTED_MESSAGE


def test_contested_window_leaves_the_single_value_read_alone() -> None:
    # Negative control for the scoping #235 merged: the newest bucket is clean,
    # so `latest()` answers instead of raising.
    store = _window_store(
        [
            (1.0, CONTESTED_STAMP),
            (1.1, CONTESTED_STAMP),
            (1.2, CONTESTED_LATER_STAMP),
        ]
    )

    points = ConsensusStore(store).latest(
        "ACME",
        as_of=CONTESTED_AS_OF,
        metric="eps",
        kind="estimate",
        period="2026Q1",
    )

    assert [point.midpoint for point in points] == [1.2]


def test_contested_window_ignores_a_tie_older_than_the_previous_slot() -> None:
    # The tie is older than `points[-2]`, so it cannot change `previous` and
    # must not refuse the read.
    store = _window_store(
        [
            (1.0, CONTESTED_STAMP),
            (1.1, CONTESTED_STAMP),
            (1.2, CONTESTED_LATER_STAMP),
            (1.3, "2026-04-01T12:00:00+00:00"),
        ]
    )

    result = revision(
        ConsensusStore(store),
        "ACME",
        as_of=datetime(2026, 5, 1, tzinfo=timezone.utc),
        metric="eps",
        period="2026Q1",
    )

    assert (result.previous, result.current) == (1.2, 1.3)
    assert result.change == pytest.approx(0.1)


def test_uncontested_windows_still_compute_down_and_flat() -> None:
    down = revision(
        ConsensusStore(_window_store([(1.32, CONTESTED_STAMP), (1.20, CONTESTED_LATER_STAMP)])),
        "ACME",
        as_of=CONTESTED_AS_OF,
        metric="eps",
        period="2026Q1",
    )
    flat = revision(
        ConsensusStore(_window_store([(1.20, CONTESTED_STAMP), (1.20, CONTESTED_LATER_STAMP)])),
        "ACME",
        as_of=CONTESTED_AS_OF,
        metric="eps",
        period="2026Q1",
    )

    assert down.direction == "down"
    assert down.change == pytest.approx(-0.12)
    assert flat.direction == "flat"
    assert flat.change == 0.0


def test_contested_window_leaves_history_intact() -> None:
    store = _window_store(
        [
            (1.0, CONTESTED_STAMP),
            (1.1, CONTESTED_STAMP),
            (1.2, CONTESTED_LATER_STAMP),
        ]
    )

    points = ConsensusStore(store).history(
        "ACME", as_of=CONTESTED_AS_OF, metric="eps", period="2026Q1"
    )

    assert [point.midpoint for point in points] == [1.0, 1.1, 1.2]


def _two_point_store() -> tuple[ConsensusStore, datetime]:
    store = JanusStore(":memory:")
    _series(store, [1.20, 1.32])
    return ConsensusStore(store), datetime(2026, 3, 2, tzinfo=timezone.utc)


def test_revision_includes_the_second_publish_instant() -> None:
    consensus, second = _two_point_store()

    result = revision(
        consensus, "ACME", as_of=second, metric="eps", period="2026Q1"
    )

    assert result.direction == "up"


def test_revision_excludes_one_microsecond_before_the_second_publish() -> None:
    consensus, second = _two_point_store()

    with pytest.raises(ConsensusHistoryError):
        revision(
            consensus, "ACME", as_of=second - _MICRO, metric="eps", period="2026Q1"
        )


def test_revision_renders_the_normalised_instant() -> None:
    store = JanusStore(":memory:")
    _series(store, [1.20])
    offset = datetime(2026, 3, 3, 12, tzinfo=timezone(timedelta(hours=8)))

    with pytest.raises(ConsensusHistoryError) as error:
        revision(
            ConsensusStore(store), "ACME", as_of=offset, metric="eps",
            period="2026Q1",
        )

    rendered = str(error.value).rsplit(" at or before ", 1)[1]
    assert rendered.endswith("+00:00")
    assert datetime.fromisoformat(rendered) == offset


def test_a_superseded_tie_does_not_lock_the_key_out() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    for eps in (1.00, 1.10):
        payload = _payload(eps)
        payload["published_at"] = "2026-02-01T12:00:00+00:00"
        consensus.import_snapshot(payload)
    later = _payload(1.20)
    later["published_at"] = "2026-03-01T12:00:00+00:00"
    consensus.import_snapshot(later)

    april = datetime(2026, 4, 1, tzinfo=timezone.utc)
    points = consensus.latest("ACME", as_of=april)
    estimates = [
        point.value for point in points if point.metric == "eps" and point.kind == "estimate"
    ]
    assert estimates == [1.20]

    history = consensus.history(
        "ACME", as_of=april, metric="eps", period="2026Q1"
    )
    assert len(history) == 3


def test_filter_miss_names_the_filter_not_the_clock() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    payload = _payload()
    payload["published_at"] = "2026-02-10T00:00:00+00:00"
    consensus.import_snapshot(payload)

    later = datetime(2026, 3, 1, tzinfo=timezone.utc)
    with pytest.raises(ConsensusNotFoundError) as filtered:
        consensus.require("ACME", as_of=later, period="2025Q4")
    with pytest.raises(ConsensusNotFoundError) as invalid:
        consensus.require("ACME", as_of=later, metric="nope")
    with pytest.raises(ConsensusNotFoundError) as clock:
        consensus.require("ACME", as_of=datetime(2026, 1, 1, tzinfo=timezone.utc))

    filtered_message = str(filtered.value)
    assert "matching period=2025Q4" in filtered_message
    assert "matching metric=nope" in str(invalid.value)
    # The same entity and as_of, so only the cause can differ.
    assert filtered_message != str(clock.value)
    assert "no published_at point at or before" in str(clock.value)
    assert "matching" not in str(clock.value)


def test_filter_miss_lists_every_filter_it_was_given() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    payload = _payload()
    payload["published_at"] = "2026-02-10T00:00:00+00:00"
    consensus.import_snapshot(payload)

    with pytest.raises(ConsensusNotFoundError) as error:
        consensus.require(
            "ACME",
            as_of=datetime(2026, 3, 1, tzinfo=timezone.utc),
            metric="revenue",
            kind="guidance",
            period="2026Q1",
        )

    message = str(error.value)
    # revenue 2026Q1 exists as an estimate, but not as guidance; the message
    # must name the filters that excluded it rather than the timestamp.
    assert "matching kind=guidance metric=revenue period=2026Q1" in message
    assert "no published_at point at or before" not in message


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2025Q4\nsecond line", "period=2025Q4\\nsecond line"),
        ("a\x85b", "period=a\\x85b"),
        ("a\u2028b", "period=a\\u2028b"),
        ("a\u2029b", "period=a\\u2029b"),
    ],
)
def test_filter_value_cannot_forge_a_second_line(
    value: str, expected: str
) -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    payload = _payload()
    payload["published_at"] = "2026-02-10T00:00:00+00:00"
    consensus.import_snapshot(payload)

    with pytest.raises(ConsensusNotFoundError) as error:
        consensus.require(
            "ACME", as_of=datetime(2026, 3, 1, tzinfo=timezone.utc), period=value
        )

    message = str(error.value)
    assert len(message.splitlines()) == 1
    # Visible, not stripped: a stripped separator would read as a different value.
    assert expected in message


def test_filter_miss_stays_a_not_found_when_the_diagnostic_read_is_ambiguous() -> None:
    # The diagnostic unfiltered read can itself fail; the empty read must still
    # raise what it always raised, not an error about a key the filter excluded.
    consensus = ConsensusStore(_tie_store())

    with pytest.raises(ConsensusNotFoundError) as error:
        consensus.require("ACME", as_of=AS_OF, metric="nope")

    # Base behaviour for the empty case: ConsensusNotFoundError, and the
    # diagnostic's own failure does not replace it with an error about a key
    # the caller's filter excluded.
    message = str(error.value)
    assert "no published_at point at or before" in message
    assert "ambiguous" not in message
    assert "matching" not in message
def test_as_of_type_errors_are_format_errors() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload())

    naive = datetime(2026, 2, 1)
    for bad in (None, "2026-11-28", naive):
        with pytest.raises(ConsensusFormatError, match="as_of must be a timezone-aware datetime"):
            consensus.latest("ACME", as_of=bad)  # type: ignore[arg-type]
        with pytest.raises(ConsensusFormatError, match="as_of must be a timezone-aware datetime"):
            consensus.require("ACME", as_of=bad)  # type: ignore[arg-type]


def test_not_found_message_names_the_clock_without_a_doubled_at() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload())
    stamp = T0 - timedelta(days=1)

    with pytest.raises(ConsensusNotFoundError) as observed:
        consensus.require("ACME", as_of=stamp, mode="observed")
    assert str(observed.value) == (
        f"no consensus for ACME: no observed_at point at or before {stamp.isoformat()}"
    )

    with pytest.raises(ConsensusNotFoundError) as published:
        consensus.require("ACME", as_of=stamp, mode="published")
    assert str(published.value) == (
        f"no consensus for ACME: no published_at point at or before {stamp.isoformat()}"
    )
    assert " at at " not in str(published.value)


def test_published_boundary_is_inclusive() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    consensus.import_snapshot(_payload())

    at = consensus.latest("ACME", as_of=T0)
    before = consensus.latest("ACME", as_of=T0 - timedelta(microseconds=1))
    assert len(at) == 3
    assert before == []

    at_history = consensus.history("ACME", as_of=T0, metric="eps", period="2026Q1")
    before_history = consensus.history(
        "ACME", as_of=T0 - timedelta(microseconds=1), metric="eps", period="2026Q1"
    )
    assert at_history
    assert before_history == []


def test_observed_boundary_is_inclusive() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    observed = T0 + timedelta(days=5)
    consensus.import_snapshot(_payload(), observed_at=observed)

    at = consensus.latest("ACME", as_of=observed, mode="observed")
    before = consensus.latest(
        "ACME", as_of=observed - timedelta(microseconds=1), mode="observed"
    )
    assert len(at) == 3
    assert before == []

    at_history = consensus.history(
        "ACME", as_of=observed, metric="eps", period="2026Q1", mode="observed"
    )
    before_history = consensus.history(
        "ACME",
        as_of=observed - timedelta(microseconds=1),
        metric="eps",
        period="2026Q1",
        mode="observed",
    )
    assert at_history
    assert before_history == []
