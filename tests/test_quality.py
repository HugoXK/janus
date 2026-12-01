from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from janus.data.quality import (
    CLOCK_SKEW_TOLERANCE,
    BriefBlocked,
    QualityIssue,
    QualityReport,
    assert_brief_allowed,
    blocking_errors,
    check_observations,
)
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
    stale_issues = [
        issue for issue in report.warnings if issue.code == "stale_feed"
    ]
    assert [(issue.entity_id, issue.observation_id) for issue in stale_issues] == [
        ("STALE", "stale")
    ]
    assert stale_issues[0].source == "test"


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


@pytest.mark.parametrize("as_of", [None, datetime(2026, 1, 1, tzinfo=timezone.utc)])
def test_clock_missing_published_at_returns_a_report(as_of) -> None:
    row = _unvalidated_row(published_at=None)

    report = check_observations([row], as_of=as_of)

    assert report.checked == 1
    assert not report.ok


@pytest.mark.parametrize("as_of", [None, datetime(2026, 1, 1, tzinfo=timezone.utc)])
def test_clock_missing_published_at_is_a_named_error(as_of) -> None:
    row = _unvalidated_row(published_at=None)

    report = check_observations([row], as_of=as_of)

    assert [issue.code for issue in report.issues] == ["missing_published_at"]
    issue = report.issues[0]
    assert issue.severity == "error"
    assert issue.source == "feed"
    assert issue.entity_id == "ACME"
    assert not any(
        issue.code in {"published_after_ingest", "future_timestamp", "stale_feed"}
        for issue in report.issues
    )


def test_clock_naive_only_entity_never_enters_the_freshness_map() -> None:
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    naive = _unvalidated_row("naive-only", published_at=datetime(2025, 12, 1, 12, 0))

    naive_only = check_observations([naive], as_of=as_of, max_age_days=7)

    assert [(issue.code, issue.severity) for issue in naive_only.issues] == [
        ("tz_naive_timestamp", "error")
    ]
    assert not any(issue.code == "stale_feed" for issue in naive_only.issues)

    aware = _unvalidated_row(
        "aware", published_at=datetime(2025, 12, 1, 12, 0, tzinfo=timezone.utc)
    )
    with_aware_sibling = check_observations([naive, aware], as_of=as_of, max_age_days=7)

    stale = [issue for issue in with_aware_sibling.issues if issue.code == "stale_feed"]
    assert len(stale) == 1
    assert "ACME" in stale[0].message


@pytest.mark.parametrize("sources", [("zeta", "alpha"), ("alpha", "zeta")])
def test_clock_missing_published_at_joins_the_clock_sort(sources) -> None:
    rows = [
        _unvalidated_row(f"row-{source}", source=source, published_at=None)
        for source in sources
    ]

    report = check_observations(rows)

    assert [
        issue.source
        for issue in report.issues
        if issue.code == "missing_published_at"
    ] == ["alpha", "zeta"]


# --- freshness family: stale attribution, session gaps, global order --------

_FRESH_AS_OF = datetime(2026, 1, 5, tzinfo=timezone.utc)
_SESSIONS = [date(2026, 1, 2), date(2026, 1, 3), date(2026, 1, 4)]


def _price_row(
    obs_id: str,
    *,
    entity_id: str = "ACME",
    source: str = "fixture-src",
    published_at: datetime,
    close: float = 100.0,
    kind: ObservationKind = ObservationKind.price,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=entity_id,
        kind=kind,
        source=source,
        published_at=published_at,
        value={"close": close},
        raw_hash=f"hash:{obs_id}",
    )


def _session_rows(*days: int) -> list[Observation]:
    return [
        _price_row(
            f"px-{day}",
            published_at=datetime(2026, 1, day, 21, tzinfo=timezone.utc),
        )
        for day in days
    ]


def test_stale_feed_names_source_entity_and_age() -> None:
    stale = _price_row(
        "px-old", published_at=datetime(2025, 12, 1, tzinfo=timezone.utc)
    )
    report = check_observations([stale], as_of=_FRESH_AS_OF, max_age_days=7)

    issue = next(item for item in report.warnings if item.code == "stale_feed")
    assert issue.severity == "warning"
    assert issue.source == "fixture-src"
    assert issue.entity_id == "ACME"
    assert issue.observation_id == "px-old"
    assert "ACME" in issue.message
    assert "fixture-src" in issue.message
    assert "35 days" in issue.message


def test_fresh_price_produces_no_stale_feed() -> None:
    fresh = _price_row(
        "px-new", published_at=datetime(2026, 1, 4, tzinfo=timezone.utc)
    )
    report = check_observations([fresh], as_of=_FRESH_AS_OF, max_age_days=7)

    assert [item.code for item in report.issues] == []


def test_stale_feed_attributes_the_latest_price_row() -> None:
    rows = [
        _price_row(
            "px-late",
            source="feed-late",
            published_at=datetime(2025, 12, 20, tzinfo=timezone.utc),
        ),
        _price_row(
            "px-early",
            source="feed-early",
            published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
        ),
    ]
    report = check_observations(rows, as_of=_FRESH_AS_OF, max_age_days=7)

    issue = next(item for item in report.warnings if item.code == "stale_feed")
    assert (issue.observation_id, issue.source) == ("px-late", "feed-late")


def test_missing_session_names_the_absent_date() -> None:
    report = check_observations(
        _session_rows(2, 4),
        as_of=_FRESH_AS_OF,
        expected_sessions=_SESSIONS,
    )

    gaps = [item for item in report.issues if item.code == "missing_session"]
    assert len(gaps) == 1
    assert gaps[0].severity == "error"
    assert gaps[0].source == "fixture-src"
    assert gaps[0].entity_id == "ACME"
    assert "2026-01-03" in gaps[0].message


def test_missing_session_passes_when_every_date_is_present() -> None:
    report = check_observations(
        _session_rows(2, 3, 4),
        as_of=_FRESH_AS_OF,
        expected_sessions=_SESSIONS,
    )

    assert not any(item.code == "missing_session" for item in report.issues)


def test_missing_session_does_not_judge_sessions_after_as_of() -> None:
    report = check_observations(
        _session_rows(2),
        as_of=_FRESH_AS_OF,
        expected_sessions=[date(2026, 1, 2), date(2026, 1, 9)],
    )

    assert not any(item.code == "missing_session" for item in report.issues)


def test_missing_session_is_one_issue_per_date_when_dates_repeat() -> None:
    report = check_observations(
        _session_rows(2),
        as_of=_FRESH_AS_OF,
        expected_sessions=[date(2026, 1, 3), date(2026, 1, 3)],
    )

    gaps = [item for item in report.issues if item.code == "missing_session"]
    assert len(gaps) == 1


def test_missing_session_counts_only_price_observations() -> None:
    news = _price_row(
        "news-1",
        published_at=datetime(2026, 1, 3, 12, tzinfo=timezone.utc),
        kind=ObservationKind.news,
    )
    report = check_observations(
        _session_rows(2, 4) + [news],
        as_of=_FRESH_AS_OF,
        expected_sessions=_SESSIONS,
    )

    gaps = [item for item in report.issues if item.code == "missing_session"]
    assert len(gaps) == 1
    assert "2026-01-03" in gaps[0].message


def test_missing_session_judges_entity_coverage_not_one_feed() -> None:
    """The card defines a gap as "an entity with no price observation on an
    expected date", so another source covering the date covers the entity."""

    rows = _session_rows(2, 4) + [
        _price_row(
            "px-alt",
            source="feed-alt",
            published_at=datetime(2026, 1, 3, 21, tzinfo=timezone.utc),
        )
    ]
    report = check_observations(
        rows,
        as_of=_FRESH_AS_OF,
        expected_sessions=_SESSIONS,
    )

    assert not any(item.code == "missing_session" for item in report.issues)


def test_report_order_is_independent_of_input_order() -> None:
    rows = [
        _price_row(
            "px-b",
            entity_id="B",
            source="s2",
            published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
        ),
        _price_row(
            "px-a",
            entity_id="A",
            source="s1",
            published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
        ),
        _price_row(
            "px-c",
            entity_id="A",
            source="s1",
            published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
            close=-1,
        ),
        _price_row(
            "px-a",
            entity_id="A",
            source="s1",
            published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
        ),
        _price_row(
            "news-1",
            entity_id="A",
            source="s1",
            published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
            kind=ObservationKind.news,
        ),
    ]
    permutations = [
        rows,
        list(reversed(rows)),
        [rows[2], rows[0], rows[4], rows[3], rows[1]],
    ]
    rendered = [
        [
            (item.code, item.source, item.entity_id, item.observation_id)
            for item in check_observations(
                order, as_of=_FRESH_AS_OF, expected_sessions=_SESSIONS
            ).issues
        ]
        for order in permutations
    ]

    key_order = sorted(
        rendered[0], key=lambda item: (item[1], item[2], item[0], item[3])
    )
    assert rendered[0] == key_order
    assert rendered[0] == rendered[1] == rendered[2]


def test_ingestion_docs_list_every_code_with_its_severity() -> None:
    from pathlib import Path
    import re

    from janus.data.quality import CHECK_SEVERITIES

    docs = (Path(__file__).resolve().parents[1] / "docs" / "INGESTION.md").read_text(
        encoding="utf-8"
    )
    section = docs.split("## Quality checks", 1)[1].split("\n## ", 1)[0]
    documented = set(
        re.findall(r"\|\s*`([a-z_]+)`\s*\|\s*`(error|warning)`\s*\|", section)
    )

    assert documented == set(CHECK_SEVERITIES.items())


# --- P0 gate: the brief refuses to publish on a P0 source error (#74) ------


def _gate_issue(
    code: str,
    *,
    source: str = "p0",
    entity_id: str = "ACME",
    message: str = "problem",
    observation_id: str = "obs-1",
    severity: str = "error",
) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=severity,
        message=message,
        observation_id=observation_id,
        source=source,
        entity_id=entity_id,
    )


def test_brief_blocked_by_a_p0_source_error() -> None:
    report = QualityReport(
        checked=3,
        issues=(
            _gate_issue("non_positive_price", message="close is not positive: -1.0"),
            _gate_issue(
                "missing_provenance",
                source="p1",
                message="source or raw_hash is missing",
                observation_id="obs-2",
            ),
            _gate_issue(
                "stale_feed",
                severity="warning",
                message="latest price is stale",
                observation_id="obs-3",
            ),
        ),
    )

    blocking = blocking_errors(report, p0_sources={"p0"})

    assert len(blocking) == 1
    assert blocking[0].code == "non_positive_price"
    with pytest.raises(BriefBlocked) as excinfo:
        assert_brief_allowed(report, p0_sources={"p0"})
    message = str(excinfo.value)
    assert "p0" in message
    assert "ACME" in message
    assert "non_positive_price" in message
    assert "close is not positive: -1.0" in message
    assert excinfo.value.issues == blocking


def test_brief_gate_passes_warnings_other_sources_and_empty_reports() -> None:
    warning_only = QualityReport(
        checked=1,
        issues=(_gate_issue("stale_feed", severity="warning"),),
    )
    other_source_error = QualityReport(
        checked=1,
        issues=(_gate_issue("missing_provenance", source="p1"),),
    )

    assert blocking_errors(warning_only, p0_sources={"p0"}) == ()
    assert blocking_errors(other_source_error, p0_sources={"p0"}) == ()
    assert blocking_errors(QualityReport(checked=0, issues=()), p0_sources={"p0"}) == ()
    assert_brief_allowed(warning_only, p0_sources={"p0"})
    assert_brief_allowed(other_source_error, p0_sources={"p0"})
    assert_brief_allowed(QualityReport(checked=0, issues=()), p0_sources={"p0"})


def test_brief_gate_message_is_order_independent() -> None:
    issues = (
        _gate_issue("future_timestamp", source="alpha", entity_id="A"),
        _gate_issue("duplicate_id", source="alpha", entity_id="A"),
        _gate_issue("missing_provenance", source="beta", entity_id="B"),
        _gate_issue("stale_feed", severity="warning", source="p0"),
    )
    orders = [
        issues,
        tuple(reversed(issues)),
        (issues[2], issues[0], issues[3], issues[1]),
    ]

    messages = []
    for order in orders:
        report = QualityReport(checked=len(order), issues=order)
        with pytest.raises(BriefBlocked) as excinfo:
            assert_brief_allowed(report, p0_sources={"alpha", "beta", "p0"})
        messages.append(str(excinfo.value))

    assert messages[0] == messages[1] == messages[2]
    assert messages[0].index("duplicate_id") < messages[0].index("future_timestamp")
    assert messages[0].index("future_timestamp") < messages[0].index("missing_provenance")


def test_brief_gate_equal_keys_keep_input_order_and_stay_blocked() -> None:
    first = _gate_issue(
        "non_positive_price", message="close is not positive: -1.0"
    )
    second = _gate_issue(
        "non_positive_price", message="close is not positive: -5.0"
    )

    forward = blocking_errors(
        QualityReport(checked=2, issues=(first, second)), p0_sources={"p0"}
    )
    backward = blocking_errors(
        QualityReport(checked=2, issues=(second, first)), p0_sources={"p0"}
    )

    assert [issue.message for issue in forward] == [
        "close is not positive: -1.0",
        "close is not positive: -5.0",
    ]
    assert [issue.message for issue in backward] == [
        "close is not positive: -5.0",
        "close is not positive: -1.0",
    ]
    with pytest.raises(BriefBlocked) as excinfo:
        assert_brief_allowed(
            QualityReport(checked=2, issues=(first, second)), p0_sources={"p0"}
        )
    message = str(excinfo.value)
    assert "close is not positive: -1.0" in message
    assert "close is not positive: -5.0" in message

def _report_tuples(
    rows: list[Observation],
    *,
    as_of: datetime | None,
    sessions: list[date] | None = None,
) -> list[tuple[str, str, str, str]]:
    return [
        (issue.code, issue.source, issue.entity_id, issue.observation_id)
        for issue in check_observations(
            rows, as_of=as_of, expected_sessions=sessions
        ).issues
    ]


def test_session_cut_uses_the_utc_date_of_as_of() -> None:
    # One row at 21:00Z on Jan 2; Jan 3 is only a gap once the UTC instant has
    # reached Jan 3, no matter which offset spells that instant.
    row = _price_row(
        "px-jan2",
        published_at=datetime(2026, 1, 2, 21, tzinfo=timezone.utc),
    )
    sessions = [date(2026, 1, 2), date(2026, 1, 3)]

    utc = _report_tuples(
        [row],
        as_of=datetime(2026, 1, 2, 21, tzinfo=timezone.utc),
        sessions=sessions,
    )
    ahead = _report_tuples(
        [row],
        as_of=datetime(2026, 1, 3, 2, tzinfo=timezone(timedelta(hours=5))),
        sessions=sessions,
    )
    assert ahead == utc == []

    utc_late = _report_tuples(
        [row],
        as_of=datetime(2026, 1, 3, 3, tzinfo=timezone.utc),
        sessions=sessions,
    )
    behind = _report_tuples(
        [row],
        as_of=datetime(2026, 1, 2, 22, tzinfo=timezone(timedelta(hours=-5))),
        sessions=sessions,
    )
    assert behind == utc_late
    assert utc_late == [("missing_session", "fixture-src", "ACME", "ACME")]


def test_session_cut_is_pinned_at_midnight_utc() -> None:
    # 2026-01-02T23:59:59.999999Z has not reached Jan 3; 2026-01-03T00:00Z has.
    row = _price_row(
        "px-jan2",
        published_at=datetime(2026, 1, 2, 21, tzinfo=timezone.utc),
    )
    sessions = [date(2026, 1, 2), date(2026, 1, 3)]
    before = [
        datetime(2026, 1, 2, 23, 59, 59, 999999, tzinfo=timezone.utc),
        datetime(2026, 1, 3, 4, 59, 59, 999999, tzinfo=timezone(timedelta(hours=5))),
        datetime(2026, 1, 2, 18, 59, 59, 999999, tzinfo=timezone(timedelta(hours=-5))),
    ]
    at_midnight = [
        datetime(2026, 1, 3, 0, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 1, 3, 5, 0, 0, tzinfo=timezone(timedelta(hours=5))),
        datetime(2026, 1, 2, 19, 0, 0, tzinfo=timezone(timedelta(hours=-5))),
    ]

    for stamp in before:
        assert _report_tuples([row], as_of=stamp, sessions=sessions) == []
    for stamp in at_midnight:
        assert _report_tuples([row], as_of=stamp, sessions=sessions) == [
            ("missing_session", "fixture-src", "ACME", "ACME")
        ]


def test_duplicate_id_attribution_is_independent_of_input_order() -> None:
    stamp = datetime(2025, 12, 1, tzinfo=timezone.utc)
    rows = [
        _price_row("dup", source="zzz", published_at=stamp, close=100.0),
        _price_row("dup", source="aaa", published_at=stamp, close=200.0),
    ]

    forward = _report_tuples(rows, as_of=_FRESH_AS_OF)
    backward = _report_tuples(list(reversed(rows)), as_of=_FRESH_AS_OF)

    assert forward == backward
    assert [item[0] for item in forward].count("duplicate_id") == 1


def test_instant_checks_ignore_the_caller_offset() -> None:
    future = _price_row(
        "px-future",
        published_at=datetime(2026, 1, 6, tzinfo=timezone.utc),
    )
    stale = _price_row(
        "px-stale",
        published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
    )
    utc_as_of = datetime(2026, 1, 5, tzinfo=timezone.utc)
    offset_as_of = datetime(2026, 1, 5, 5, tzinfo=timezone(timedelta(hours=5)))

    utc = [
        _ for _ in _report_tuples([future], as_of=utc_as_of) if _[0] == "future_timestamp"
    ]
    offset = [
        _ for _ in _report_tuples([future], as_of=offset_as_of) if _[0] == "future_timestamp"
    ]
    assert utc == offset == [("future_timestamp", "fixture-src", "ACME", "px-future")]

    utc_stale = check_observations([stale], as_of=utc_as_of, max_age_days=7)
    offset_stale = check_observations([stale], as_of=offset_as_of, max_age_days=7)
    assert [issue.message for issue in utc_stale.warnings] == [
        issue.message for issue in offset_stale.warnings
    ]


# --- point-in-time: the price families are bounded by as_of -------------------


def test_split_check_does_not_judge_rows_after_as_of() -> None:
    rows = [_price("a", 1, close=100.0), _price("b", 3, close=50.0)]

    report = check_observations(
        rows, as_of=datetime(2026, 1, 2, tzinfo=timezone.utc)
    )

    assert not [item for item in report.issues if item.code == "unadjusted_split"]


def test_outlier_window_is_bounded_by_as_of() -> None:
    smooth = [_price(f"s{day}", day, close=100.0 + day) for day in range(1, 12)]
    spike = _price("spike", 12, close=160.0)

    report = check_observations(
        smooth + [spike], as_of=datetime(2026, 1, 11, tzinfo=timezone.utc)
    )

    assert not [item for item in report.issues if item.code == "outlier_price"]
    assert not [item for item in report.issues if item.code == "insufficient_sample"]


def test_price_families_skip_rows_without_a_trustworthy_clock() -> None:
    naive_a = _unvalidated_row(
        "naive-a",
        published_at=datetime(2026, 1, 1, 12, 0),
        value={"close": 100.0},
    )
    naive_b = _unvalidated_row(
        "naive-b",
        published_at=datetime(2026, 1, 2, 12, 0),
        value={"close": 50.0},
    )
    missing_clock = _unvalidated_row(
        "no-clock", published_at=None, value={"close": 100.0}
    )

    report = check_observations(
        [naive_a, naive_b, missing_clock],
        as_of=datetime(2026, 1, 5, tzinfo=timezone.utc),
    )

    codes = [item.code for item in report.issues]
    assert "unadjusted_split" not in codes
    assert "insufficient_sample" not in codes
    assert codes.count("missing_published_at") == 1
