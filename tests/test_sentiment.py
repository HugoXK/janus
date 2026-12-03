"""Contract tests for the sentiment feature producer (JAN-068 slice v2)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.sentiment import (
    CREDIBILITY_TIERS,
    DEFAULT_HALF_LIFE_HOURS,
    SentimentInputError,
    SentimentItem,
    UnknownCredibilityTier,
    load_sentiment_items,
    sentiment_features,
)
from janus.cli import app

runner = CliRunner()
AS_OF = datetime(2026, 2, 24, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "sentiment" / "items.json"


def _weight(item: SentimentItem, as_of: datetime, half_life_hours: float) -> float:
    age_hours = (as_of - item.published_at).total_seconds() / 3600.0
    return CREDIBILITY_TIERS[item.credibility] * 0.5 ** (age_hours / half_life_hours)


def test_fixture_produces_weighted_score_with_three_items() -> None:
    """AC1: the committed fixture yields Σw·score/Σw with three items used."""

    items = load_sentiment_items(FIXTURE)
    result = sentiment_features(items, as_of=AS_OF)

    weights = [_weight(item, AS_OF, DEFAULT_HALF_LIFE_HOURS) for item in items]
    expected = sum(w * item.score for w, item in zip(weights, items)) / sum(weights)

    assert result["sentiment_items"] == 3
    assert result["coverage"]["items_used"] == 3
    assert result["sentiment_half_life_hours"] == DEFAULT_HALF_LIFE_HOURS
    assert abs(result["sentiment_score"] - expected) <= 1e-12
    assert result["coverage"]["sources"] == [
        "desk-primary",
        "social-feed",
        "wire-primary",
    ]


def test_decay_is_monotone_in_age() -> None:
    """AC2: ageing an item by one half-life halves its weight."""

    fresh = SentimentItem(
        source="primary-a", published_at=AS_OF - timedelta(hours=1), score=1.0,
        credibility="primary",
    )
    fresh_bear = SentimentItem(
        source="primary-b", published_at=AS_OF - timedelta(hours=1), score=-1.0,
        credibility="primary",
    )
    baseline = sentiment_features([fresh, fresh_bear], as_of=AS_OF)
    assert baseline["sentiment_score"] == pytest.approx(0.0, abs=1e-12)

    aged_bear = SentimentItem(
        source="primary-b", published_at=AS_OF - timedelta(hours=25), score=-1.0,
        credibility="primary",
    )
    aged = sentiment_features([fresh, aged_bear], as_of=AS_OF)
    assert aged["sentiment_score"] > baseline["sentiment_score"]
    assert aged["sentiment_score"] == pytest.approx(1.0 / 3.0, abs=1e-12)


def test_future_items_are_dropped_not_raised() -> None:
    """AC3: rows published after as_of are excluded and counted."""

    items = load_sentiment_items(FIXTURE) + [
        SentimentItem(
            source="wire-primary",
            published_at=AS_OF + timedelta(hours=1),
            score=-0.9,
            credibility="primary",
        )
    ]
    result = sentiment_features(items, as_of=AS_OF)

    assert result["coverage"]["items_dropped_future"] == 1
    assert result["coverage"]["items_used"] == 3
    assert result["sentiment_score"] == pytest.approx(
        sentiment_features(load_sentiment_items(FIXTURE), as_of=AS_OF)["sentiment_score"],
        abs=1e-12,
    )


def test_missing_source_is_none_but_measured_zero_is_zero() -> None:
    """AC4: no data is None with a coverage note; a measured 0.0 stays 0.0."""

    empty = sentiment_features([], as_of=AS_OF)
    assert empty["sentiment_score"] is None
    assert empty["sentiment_items"] == 0
    assert empty["coverage"]["items_used"] == 0
    assert empty["coverage"]["sources"] == []

    zero = sentiment_features(
        [
            SentimentItem(
                source="wire-primary",
                published_at=AS_OF - timedelta(hours=1),
                score=0.0,
                credibility="primary",
            )
        ],
        as_of=AS_OF,
    )
    assert zero["sentiment_score"] == 0.0
    assert zero["coverage"]["items_used"] == 1


def test_naive_published_at_is_rejected_by_name() -> None:
    """AC5: a naive timestamp fails with the field name, not a silent coercion."""

    naive = datetime(2026, 2, 23, 23, 0, 0)
    with pytest.raises(SentimentInputError) as raised:
        sentiment_features(
            [SentimentItem(source="wire-primary", published_at=naive, score=0.5,
                           credibility="primary")],
            as_of=AS_OF,
        )
    message = str(raised.value)
    assert "published_at" in message
    assert "timezone-aware" in message


def test_unknown_credibility_tier_is_typed() -> None:
    """AC5: an unrecognised tier raises the typed error naming tier and set."""

    item = SentimentItem(
        source="blog",
        published_at=AS_OF - timedelta(hours=1),
        score=0.5,
        credibility="blog",
    )
    with pytest.raises(UnknownCredibilityTier) as raised:
        sentiment_features([item], as_of=AS_OF)
    message = str(raised.value)
    assert raised.value.tier == "blog"
    assert set(raised.value.known_tiers) == set(CREDIBILITY_TIERS)
    assert "blog" in message
    for tier in CREDIBILITY_TIERS:
        assert tier in message


def test_output_is_byte_stable_and_order_independent() -> None:
    """AC6: same fixture and as_of produce identical bytes under shuffles."""

    items = load_sentiment_items(FIXTURE)
    first = json.dumps(sentiment_features(items, as_of=AS_OF), sort_keys=True).encode()
    second = json.dumps(sentiment_features(items, as_of=AS_OF), sort_keys=True).encode()
    shuffled = json.dumps(
        sentiment_features(list(reversed(items)), as_of=AS_OF), sort_keys=True
    ).encode()
    assert first == second == shuffled


def test_cli_emits_fixture_keys_and_usage_errors() -> None:
    """AC7: the CLI path works and both usage failures exit 2 with a reason."""

    ok = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", AS_OF.isoformat(), "--input", str(FIXTURE),
         "--json"],
    )
    assert ok.exit_code == 0, ok.output
    payload = json.loads(ok.output)
    for key in ("sentiment_score", "sentiment_items", "sentiment_half_life_hours", "coverage"):
        assert key in payload
    assert payload["sentiment_items"] == 3

    missing = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", AS_OF.isoformat(),
         "--input", "/nonexistent/items.json", "--json"],
    )
    assert missing.exit_code == 2, missing.output

    naive = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", "2026-02-24T00:00:00", "--input", str(FIXTURE)],
    )
    assert naive.exit_code == 2, naive.output
    assert "must include a timezone offset" in naive.output


def test_sentiment_does_not_touch_the_regime_model() -> None:
    """AC8: the HMM surface is untouched; no import from this module."""

    import janus.analysis.sentiment as module

    source = Path(module.__file__).read_text()
    assert "regime_model" not in source


def test_docs_state_coverage_and_short_interest_open_item() -> None:
    """AC9: ANALYSIS.md documents coverage, optionality, and the open item."""

    docs = (Path(__file__).parent.parent / "docs" / "ANALYSIS.md").read_text()
    assert "## Sentiment features (v1)" in docs
    section = docs.split("## Sentiment features (v1)", 1)[1].split("\n## ", 1)[0]
    assert "short_interest" in section
    assert "optional" in section.lower()
    assert "no paid" in section.lower() or "no live" in section.lower()
