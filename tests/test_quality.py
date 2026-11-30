from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from janus.data.quality import CLOCK_SKEW_TOLERANCE, check_observations
from janus.memory.models import Observation, ObservationKind


def _observation(
    obs_id: str = "px-1",
    *,
    entity_id: str = "ACME",
    close: float = 100.0,
    published_at: datetime | None = None,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=entity_id,
        kind=ObservationKind.price,
        source="test",
        published_at=published_at or datetime(2026, 1, 1, tzinfo=timezone.utc),
        value={"close": close},
        raw_hash=f"hash:{obs_id}",
    )


def test_valid_observation_has_no_errors() -> None:
    report = check_observations(
        [_observation()],
        as_of=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    assert report.ok
    assert report.errors == ()


def test_duplicate_and_non_positive_price_are_errors() -> None:
    report = check_observations(
        [_observation("dup", close=-1), _observation("dup", close=10)],
        as_of=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    codes = {issue.code for issue in report.errors}
    assert "duplicate_id" in codes
    assert "non_positive_price" in codes


def test_future_timestamp_is_an_error() -> None:
    future = _observation("future", published_at=datetime(2026, 1, 10, tzinfo=timezone.utc))
    report = check_observations([future], as_of=datetime(2026, 1, 5, tzinfo=timezone.utc))
    assert any(issue.code == "future_timestamp" for issue in report.errors)


def test_stale_feed_is_a_warning() -> None:
    stale = _observation("stale", published_at=datetime(2025, 12, 1, tzinfo=timezone.utc))
    report = check_observations(
        [stale],
        as_of=datetime(2026, 1, 5, tzinfo=timezone.utc),
        max_age_days=7,
    )
    assert any(issue.code == "stale_feed" for issue in report.warnings)


def test_stale_feed_is_per_entity() -> None:
    fresh = _observation(
        "fresh",
        entity_id="FRESH",
        published_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
    )
    stale = _observation(
        "stale",
        entity_id="STALE",
        published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
    )
    report = check_observations(
        [fresh, stale],
        as_of=datetime(2026, 1, 5, tzinfo=timezone.utc),
        max_age_days=7,
    )
    stale_ids = {issue.observation_id for issue in report.warnings if issue.code == "stale_feed"}
    assert stale_ids == {"STALE"}


def test_issues_carry_source_and_entity() -> None:
    report = check_observations([_observation("bad", close=-1)])
    issue = next(item for item in report.errors if item.code == "non_positive_price")
    assert issue.source == "test"
    assert issue.entity_id == "ACME"


def test_quality_cli_json(tmp_path, monkeypatch) -> None:
    import json

    from typer.testing import CliRunner

    from janus.cli import app
    from janus.memory.store import JanusStore

    path = tmp_path / "janus.db"
    store = JanusStore(path)
    store.insert_observation(_observation("bad", close=-1))
    monkeypatch.setenv("JANUS_DB", str(path))
    runner = CliRunner()

    result = runner.invoke(
        app,
        ["quality", "ACME", "--as-of", "2026-01-02T00:00:00+00:00", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["checked"] == 1
    assert "non_positive_price" in {issue["code"] for issue in payload["errors"]}


def test_quality_report_samples_the_newest_rows_and_reports_truncation() -> None:
    from janus.mcp.service import JanusService
    from janus.memory.store import JanusStore

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    store = JanusStore(":memory:")
    for index in range(600):
        store.insert_observation(
            _observation(
                f"p{index}",
                close=100.0 + index * 0.01,
                published_at=start + timedelta(days=index),
            )
        )
    as_of = start + timedelta(days=599)
    service = JanusService(store)

    sampled = service.quality_report("ACME", as_of)
    assert sampled["truncated"] is True
    assert sampled["checked"] == 500
    assert sampled["window"]["to"] == as_of.isoformat()
    assert sampled["window"]["from"] == (start + timedelta(days=100)).isoformat()
    assert [issue["code"] for issue in sampled["warnings"]] == []

    full = service.quality_report("ACME", as_of, limit=None)
    assert full["truncated"] is False
    assert full["checked"] == 600


def test_quality_report_exposes_the_staleness_threshold() -> None:
    from janus.mcp.service import JanusService
    from janus.memory.store import JanusStore

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    store = JanusStore(":memory:")
    store.insert_observation(_observation("old", published_at=start))
    service = JanusService(store)
    as_of = start + timedelta(days=30)

    strict = service.quality_report("ACME", as_of, max_age_days=7)
    assert [issue["code"] for issue in strict["warnings"]] == ["stale_feed"]
    relaxed = service.quality_report("ACME", as_of, max_age_days=60)
    assert relaxed["warnings"] == []


def test_quality_cli_works_on_an_encrypted_store(tmp_path) -> None:
    import base64
    import json

    from typer.testing import CliRunner

    from janus.cli import app
    from janus.memory.store import open_store

    master = base64.b64encode(b"q" * 32).decode()
    env = {"JANUS_MASTER_KEY": master}
    db = tmp_path / "encrypted.db"
    runner = CliRunner()

    init = runner.invoke(app, ["keys", "init", "--db", str(db), "--json"], env=env)
    assert init.exit_code == 0, init.output
    store = open_store(str(db), environ=env)
    store.insert_observation(_observation("px-1"))
    store.close()

    ok = runner.invoke(
        app,
        [
            "quality",
            "ACME",
            "--as-of",
            "2026-01-02T00:00:00+00:00",
            "--db",
            str(db),
            "--json",
        ],
        env=env,
    )
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.output)["checked"] == 1

    missing = runner.invoke(
        app,
        ["quality", "ACME", "--as-of", "2026-01-02T00:00:00+00:00", "--db", str(db)],
        env={},
    )
    assert missing.exit_code == 1
    combined = missing.output + getattr(missing, "stderr", "")
    assert "key_missing" in combined
    assert "Traceback" not in combined


def test_quality_cli_rejects_naive_as_of(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    result = CliRunner().invoke(app, ["quality", "ACME", "--as-of", "2026-01-02T00:00:00"])
    assert result.exit_code == 2
    combined = result.output + getattr(result, "stderr", "")
    assert "timezone offset" in combined


def _price(
    obs_id: str,
    day: int,
    *,
    entity_id: str = "ACME",
    source: str = "tiingo",
    close: float | None = None,
    split_factor: float | None = None,
    div_cash: float | None = None,
) -> Observation:
    value = {"close": close}
    if split_factor is not None:
        value["splitFactor"] = split_factor
    if div_cash is not None:
        value["divCash"] = div_cash
    return Observation(
        id=obs_id,
        entity_id=entity_id,
        kind=ObservationKind.price,
        source=source,
        published_at=datetime(2026, 1, day, tzinfo=timezone.utc),
        value=value,
        raw_hash=f"hash:{obs_id}",
    )


def test_split_without_event_is_flagged() -> None:
    report = check_observations([_price("a", 1, close=100.0), _price("b", 2, close=50.0)])

    issue = next(item for item in report.warnings if item.code == "unadjusted_split")
    assert issue.source == "tiingo"
    assert issue.entity_id == "ACME"
    assert "2026-01-01" in issue.message
    assert "2026-01-02" in issue.message
    assert "2x split" in issue.message
    assert issue.severity == "warning"


def test_declared_split_produces_no_split_issue() -> None:
    report = check_observations(
        [
            _price("a", 1, close=100.0),
            _price("b", 2, close=50.0, split_factor=2.0),
        ]
    )

    assert not [item for item in report.issues if item.code == "unadjusted_split"]


def test_normal_move_produces_no_split_issue() -> None:
    report = check_observations([_price("a", 1, close=100.0), _price("b", 2, close=95.0)])

    assert not [item for item in report.issues if item.code == "unadjusted_split"]


def test_dividend_as_price_is_flagged() -> None:
    report = check_observations(
        [
            _price("genuine", 1, close=100.0, div_cash=0.5),
            _price("mis-filed", 2, div_cash=0.5),
        ]
    )

    issue = next(item for item in report.warnings if item.code == "dividend_as_price")
    assert issue.entity_id == "ACME"
    assert issue.source == "tiingo"
    assert "2026-01-02" in issue.message
    assert "2026-01-01" in issue.message


def test_dividend_without_a_genuine_row_is_not_flagged() -> None:
    report = check_observations([_price("solo", 1, div_cash=0.5)])

    assert not [item for item in report.issues if item.code == "dividend_as_price"]


def test_outlier_price_is_flagged() -> None:
    from janus.data.quality import OUTLIER_MAD_THRESHOLD

    observations = [
        _price(f"p{index}", index + 1, close=100.0 + (index % 5) * 0.4) for index in range(11)
    ]
    observations.append(_price("spike", 12, close=160.0))
    report = check_observations(observations)

    issue = next(item for item in report.warnings if item.code == "outlier_price")
    assert "160" in issue.message
    assert "bound [" in issue.message
    z_score = float(issue.message.split(" is ")[1].split(" robust")[0])
    assert z_score > OUTLIER_MAD_THRESHOLD


def test_short_window_reports_insufficient_sample() -> None:
    observations = [
        _price(f"p{index}", index + 1, close=99.0 if index % 2 else 100.0) for index in range(4)
    ]
    observations.append(_price("spike", 5, close=160.0))
    report = check_observations(observations)

    assert not [item for item in report.issues if item.code == "outlier_price"]
    issue = next(item for item in report.warnings if item.code == "insufficient_sample")
    assert "5 price observations" in issue.message


def test_zero_dispersion_reports_insufficient_sample() -> None:
    observations = [_price(f"p{index}", index + 1, close=100.0) for index in range(11)]
    observations.append(_price("same", 12, close=100.0))
    report = check_observations(observations)

    assert not [item for item in report.issues if item.code == "outlier_price"]
    assert any(
        item.code == "insufficient_sample" and "zero dispersion" in item.message
        for item in report.warnings
    )


def test_issue_order_is_byte_stable_across_input_orderings() -> None:
    observations = [
        _price("b1", 1, entity_id="BETA", close=100.0),
        _price("b2", 2, entity_id="BETA", close=50.0),
        _price("a1", 1, entity_id="ACME", close=200.0),
        _price("a2", 2, entity_id="ACME", close=100.0, source="vendor"),
        _price("bad", 3, entity_id="BETA", close=-1.0),
    ]
    forward = check_observations(observations)
    backward = check_observations(list(reversed(observations)))

    assert forward.issues == backward.issues
    price_codes = {
        "unadjusted_split",
        "dividend_as_price",
        "outlier_price",
        "insufficient_sample",
    }
    keys = [
        (item.source, item.entity_id, item.code)
        for item in forward.issues
        if item.code in price_codes
    ]
    assert keys == sorted(keys)


# --- clock family: publisher clock vs ingest clock -------------------------

_CLOCK_BASE = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _clock_row(
    obs_id: str = "clock-1",
    *,
    entity_id: str = "ACME",
    source: str = "feed",
    published_at: datetime | None = None,
    observed_at: datetime | None = None,
    close: float = 100.0,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=entity_id,
        kind=ObservationKind.price,
        source=source,
        published_at=published_at or _CLOCK_BASE,
        observed_at=observed_at or _CLOCK_BASE,
        value={"close": close},
        raw_hash=f"hash:{obs_id}",
    )


def _unvalidated_row(obs_id: str = "clock-1", **overrides) -> Observation:
    """Build a row the way a legacy or hand-written store row would arrive.

    ``Observation`` refuses naive timestamps at construction (``UtcModel``), so a
    row that reaches this check with one did not come through the model. The
    clock checks must still name it instead of crashing.
    """

    fields = {
        "id": obs_id,
        "entity_id": "ACME",
        "kind": ObservationKind.price,
        "source": "feed",
        "published_at": _CLOCK_BASE,
        "observed_at": _CLOCK_BASE,
        "value": {"close": 100.0},
        "raw_hash": f"hash:{obs_id}",
    }
    fields.update(overrides)
    return Observation.model_construct(**fields)


def test_clock_naive_published_at_is_an_error() -> None:
    row = _unvalidated_row(published_at=datetime(2026, 1, 1, 12, 0))
    report = check_observations([row])

    issues = [issue for issue in report.errors if issue.code == "tz_naive_timestamp"]
    assert len(issues) == 1
    assert issues[0].source == "feed"
    assert issues[0].entity_id == "ACME"
    assert "published_at" in issues[0].message
    assert not any(issue.code == "published_after_ingest" for issue in report.issues)


def test_clock_naive_observed_at_is_an_error() -> None:
    row = _unvalidated_row(observed_at=datetime(2026, 1, 1, 12, 0))
    report = check_observations([row])

    issues = [issue for issue in report.errors if issue.code == "tz_naive_timestamp"]
    assert len(issues) == 1
    assert "observed_at" in issues[0].message
    assert "published_at" not in issues[0].message


def test_clock_naive_timestamp_is_refused_by_the_model() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as excinfo:
        Observation(
            id="naive",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="feed",
            published_at=datetime(2026, 1, 1, 12, 0),
            value={"close": 100.0},
            raw_hash="hash:naive",
        )
    assert "published_at must be timezone-aware" in str(excinfo.value)


@pytest.mark.parametrize(
    "observed_offset",
    [
        timedelta(0),
        CLOCK_SKEW_TOLERANCE - timedelta(seconds=1),
        CLOCK_SKEW_TOLERANCE,
    ],
)
def test_clock_skew_within_tolerance_is_clean(observed_offset) -> None:
    row = _clock_row(observed_at=_CLOCK_BASE - observed_offset)
    report = check_observations([row])

    assert [issue.code for issue in report.issues] == []


def test_clock_skew_beyond_tolerance_is_a_warning() -> None:
    observed_at = _CLOCK_BASE - CLOCK_SKEW_TOLERANCE - timedelta(seconds=1)
    row = _clock_row(observed_at=observed_at)
    report = check_observations([row])

    assert [issue.code for issue in report.warnings] == ["published_after_ingest"]
    assert report.errors == ()
    issue = report.warnings[0]
    assert issue.source == "feed"
    assert issue.entity_id == "ACME"
    assert "published_at" in issue.message and "observed_at" in issue.message
    assert str(CLOCK_SKEW_TOLERANCE + timedelta(seconds=1)) in issue.message


def test_clock_ingest_after_publication_is_clean() -> None:
    row = _clock_row(observed_at=_CLOCK_BASE + timedelta(hours=1))
    report = check_observations([row])

    assert [issue.code for issue in report.issues] == []


def test_clock_missing_observed_at_skips_the_skew_check() -> None:
    row = _unvalidated_row(observed_at=None)
    report = check_observations([row])

    assert [issue.code for issue in report.issues] == []


def test_clock_family_is_sorted_by_source_entity_and_code() -> None:
    later = _CLOCK_BASE - CLOCK_SKEW_TOLERANCE - timedelta(minutes=1)
    rows = [
        _unvalidated_row(
            "zeta-row",
            source="zeta",
            entity_id="B",
            published_at=datetime(2026, 1, 1, 12, 0),
        ),
        _clock_row("alpha-z", source="alpha", entity_id="Z", observed_at=later),
        _clock_row("alpha-a", source="alpha", entity_id="A", observed_at=later),
    ]
    report = check_observations(rows)

    clock = [
        (issue.source, issue.entity_id, issue.code)
        for issue in report.issues
        if issue.code in {"tz_naive_timestamp", "published_after_ingest", "future_timestamp"}
    ]
    assert clock == [
        ("alpha", "A", "published_after_ingest"),
        ("alpha", "Z", "published_after_ingest"),
        ("zeta", "B", "tz_naive_timestamp"),
    ]


def test_clock_family_ties_break_on_observation_id() -> None:
    later = _CLOCK_BASE - CLOCK_SKEW_TOLERANCE - timedelta(minutes=1)
    rows = [
        _clock_row("row-b", observed_at=later),
        _clock_row("row-a", observed_at=later),
    ]
    report = check_observations(rows)

    ids = [
        issue.observation_id for issue in report.issues if issue.code == "published_after_ingest"
    ]
    assert ids == ["row-a", "row-b"]


def test_clock_issues_follow_the_existing_order() -> None:
    later = _CLOCK_BASE - CLOCK_SKEW_TOLERANCE - timedelta(minutes=1)
    row = _clock_row("skewed", observed_at=later, close=-1)
    report = check_observations([row])

    codes = [issue.code for issue in report.issues]
    assert codes.index("non_positive_price") < codes.index("published_after_ingest")
