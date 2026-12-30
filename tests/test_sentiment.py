"""Contract tests for the sentiment feature producer (JAN-068 slice v2)."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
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

    items = load_sentiment_items(FIXTURE, as_of=AS_OF)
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

    items = load_sentiment_items(FIXTURE, as_of=AS_OF) + [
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
        sentiment_features(load_sentiment_items(FIXTURE, as_of=AS_OF), as_of=AS_OF)[
            "sentiment_score"
        ],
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
    """AC6/N2: shuffled rows, including full-key ties, produce the same bytes."""

    # Two rows that share (published_at, source) prove the sort is a total
    # order: a stable-only key would leave their sum order to the input.
    tie = datetime(2026, 2, 23, 23, tzinfo=timezone.utc)
    items = load_sentiment_items(FIXTURE, as_of=AS_OF) + [
        SentimentItem(source="wire-primary", published_at=tie, score=0.1,
                      credibility="primary"),
        SentimentItem(source="wire-primary", published_at=tie, score=-0.1,
                      credibility="primary"),
    ]
    baseline = sentiment_features(items, as_of=AS_OF)
    expected = json.dumps(baseline, sort_keys=True).encode()

    rng = random.Random(20260224)
    for _ in range(20):
        shuffled = list(items)
        rng.shuffle(shuffled)
        payload = sentiment_features(shuffled, as_of=AS_OF)
        assert json.dumps(payload, sort_keys=True).encode() == expected
        assert payload["sentiment_score"] == baseline["sentiment_score"]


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

    human = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", AS_OF.isoformat(), "--input", str(FIXTURE)],
    )
    assert human.exit_code == 0, human.output
    assert "sentiment_score" in human.output
    assert "items 3 used" in human.output
    assert "future dropped" in human.output
    assert "aged dropped" in human.output
    assert "half_life 24h" in human.output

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
    """AC9: ANALYSIS.md documents coverage, optionality, and the delivered short interest."""

    docs = (Path(__file__).parent.parent / "docs" / "ANALYSIS.md").read_text()
    assert "## Sentiment features (v1)" in docs
    section = docs.split("## Sentiment features (v1)", 1)[1].split("\n## ", 1)[0]
    assert "short_interest" in section
    assert "optional" in section.lower()
    assert "no paid" in section.lower() or "no live" in section.lower()
    assert "janus short-interest import" in section
    assert "janus short-interest features" in section
    assert "not implemented" not in section


def test_future_row_with_unknown_tier_is_dropped_not_raised() -> None:
    """B1: a future row cannot fail a replay with a tier added after as_of."""

    past = {
        "source": "wire-primary",
        "published_at": "2026-02-23T23:00:00+00:00",
        "score": 0.5,
        "credibility": "primary",
    }
    future_unknown = {
        "source": "wire-primary",
        "published_at": "2026-02-25T00:00:00+00:00",
        "score": 0.5,
        "credibility": "rumor",
    }
    result = sentiment_features([past, future_unknown], as_of=AS_OF)

    assert result["coverage"]["items_dropped_future"] == 1
    assert result["coverage"]["items_used"] == 1
    assert result["sentiment_score"] == pytest.approx(0.5, abs=1e-12)
    assert result["coverage"]["sources"] == ["wire-primary"]


def test_future_row_with_out_of_range_score_is_dropped_not_raised() -> None:
    """B1: a future row cannot fail a replay with a score the past never used."""

    past = SentimentItem(
        source="wire-primary",
        published_at=AS_OF - timedelta(hours=1),
        score=0.5,
        credibility="primary",
    )
    future_bad = SentimentItem(
        source="wire-primary",
        published_at=AS_OF + timedelta(hours=1),
        score=9.0,
        credibility="primary",
    )
    result = sentiment_features([past, future_bad], as_of=AS_OF)

    assert result["coverage"]["items_dropped_future"] == 1
    assert result["coverage"]["items_used"] == 1
    assert result["sentiment_score"] == pytest.approx(0.5, abs=1e-12)


def test_participating_row_is_still_validated_loudly() -> None:
    """B1: cutting before validation must not turn validation into a skip."""

    bogus = SentimentItem(
        source="wire-primary",
        published_at=AS_OF - timedelta(hours=1),
        score=9.0,
        credibility="primary",
    )
    with pytest.raises(SentimentInputError):
        sentiment_features([bogus], as_of=AS_OF)


def test_numeric_string_score_is_coerced_not_rejected() -> None:
    """B2: a numeric string is coerced once and the coercion is kept."""

    row = {
        "source": "wire-primary",
        "published_at": "2026-02-23T23:00:00+00:00",
        "score": "0.5",
        "credibility": "primary",
    }
    result = sentiment_features([row], as_of=AS_OF)

    assert result["sentiment_score"] == pytest.approx(0.5, abs=1e-12)
    assert result["coverage"]["items_used"] == 1


def test_naive_future_timestamp_is_still_rejected() -> None:
    """B1: the naive-timestamp rejection holds on rows that would be dropped."""

    future_naive = SentimentItem(
        source="wire-primary",
        published_at=datetime(2099, 1, 1, 0, 0, 0),
        score=0.5,
        credibility="primary",
    )
    with pytest.raises(SentimentInputError) as raised:
        sentiment_features([future_naive], as_of=AS_OF)
    assert "published_at" in str(raised.value)


@pytest.mark.parametrize(
    "credibility, age_hours, half_life",
    [
        # 24528 h is exactly 2**-1022, the last normal weight.
        ("primary", 24528, 24.0),
        # One hour later the raw weight is subnormal; unshifted it read
        # 0.7999999999999999.
        ("primary", 24529, 24.0),
        # A social weight leaves the normal range earlier.
        ("social", 25761, 24.0),
        ("social", 25762, 24.0),
        # Raw weight 5e-324 / 0.0; unshifted these read 1.0 or divided by zero.
        ("primary", 25799, 24.0),
        ("primary", 25800, 24.0),
        ("primary", 1075, 1.0),
    ],
)
def test_subnormal_weights_are_normalised_exactly(
    credibility: str, age_hours: float, half_life: float
) -> None:
    """B2: the largest-weight normalisation keeps a single row's own score."""

    aged = SentimentItem(
        source="wire-primary",
        published_at=AS_OF - timedelta(hours=age_hours),
        score=0.8,
        credibility=credibility,
    )
    result = sentiment_features([aged], as_of=AS_OF, half_life_hours=half_life)

    assert result["coverage"]["items_used"] == 1
    assert result["coverage"]["items_dropped_aged"] == 0
    assert result["sentiment_score"] == 0.8


@pytest.mark.parametrize("age_hours", [25776, 24529])
def test_mixed_tiers_keep_their_ratio(age_hours: int) -> None:
    """B2: the shift preserves the tier ratio instead of dropping the lighter row."""

    rows = [
        SentimentItem(source="wire-primary",
                      published_at=AS_OF - timedelta(hours=age_hours), score=0.8,
                      credibility="primary"),
        SentimentItem(source="social-feed",
                      published_at=AS_OF - timedelta(hours=age_hours), score=0.9,
                      credibility="social"),
    ]
    result = sentiment_features(rows, as_of=AS_OF)

    assert result["coverage"]["items_used"] == 2
    assert result["coverage"]["items_dropped_aged"] == 0
    assert result["sentiment_score"] == 0.8230769230769232


def test_rows_below_float_resolution_after_the_shift_are_aged_out() -> None:
    """B2: a row that even the shift cannot represent is counted, not weighed as 0."""

    rows = [
        SentimentItem(source="wire-primary",
                      published_at=AS_OF - timedelta(hours=1), score=0.37,
                      credibility="primary"),
        SentimentItem(source="social-feed",
                      published_at=AS_OF - timedelta(hours=200000), score=-1.0,
                      credibility="social"),
    ]
    result = sentiment_features(rows, as_of=AS_OF, half_life_hours=1.0)

    assert result["coverage"]["items_used"] == 1
    assert result["coverage"]["items_dropped_aged"] == 1
    assert result["sentiment_score"] == 0.37


def test_ordinary_range_output_is_unchanged_by_the_shift() -> None:
    """B2: the shift is gated on min(raw_weights) < sys.float_info.min, so normal output is pinned."""

    result = sentiment_features(load_sentiment_items(FIXTURE, as_of=AS_OF), as_of=AS_OF)
    assert result["sentiment_score"] == 0.7557221973572728


def test_denormal_weight_keeps_the_single_row_score() -> None:
    """B2: a denormal weight reports its own score, not a normalised 1.0."""

    denormal = SentimentItem(
        source="wire-primary",
        published_at=AS_OF - timedelta(hours=1070),
        score=0.8,
        credibility="primary",
    )
    result = sentiment_features([denormal], as_of=AS_OF, half_life_hours=1.0)

    assert result["coverage"]["items_used"] == 1
    assert result["sentiment_score"] == 0.8


def test_unhashable_credibility_is_a_typed_error() -> None:
    """JR1: a non-string tier must not escape as `TypeError: unhashable type`."""

    item = SentimentItem(
        source="wire-primary",
        published_at=AS_OF - timedelta(hours=1),
        score=0.5,
        credibility=["primary"],  # type: ignore[arg-type]
    )
    with pytest.raises(UnknownCredibilityTier):
        sentiment_features([item], as_of=AS_OF)


def test_cli_malformed_fixture_exits_2(tmp_path: Path) -> None:
    """N1: a malformed --input is a usage error, not an escaping traceback."""

    base = ["sentiment", "features", "--as-of", AS_OF.isoformat(), "--input"]

    broken = tmp_path / "broken.json"
    broken.write_text('{"not": "a list"}')
    not_a_list = runner.invoke(app, base + [str(broken), "--json"])
    assert not_a_list.exit_code == 2, not_a_list.output
    # Bare exit 2 also passes when the command does not exist at base, so the
    # typed message is what pins this to the real refusal (N1).
    assert "invalid sentiment input" in not_a_list.output

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{bad json")
    unparseable = runner.invoke(app, base + [str(bad_json), "--json"])
    assert unparseable.exit_code == 2, unparseable.output

    bad_tier = tmp_path / "tier.json"
    bad_tier.write_text(
        '[{"source": "wire", "published_at": "2026-02-23T23:00:00+00:00",'
        ' "score": 0.5, "credibility": "rumor"}]'
    )
    unknown_tier = runner.invoke(app, base + [str(bad_tier), "--json"])
    assert unknown_tier.exit_code == 2, unknown_tier.output


def test_cli_string_score_is_scored_not_a_traceback(tmp_path: Path) -> None:
    """B2: a numeric string reaches the weighted sum as a number, exit 0."""

    fixture = tmp_path / "string-score.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "source": "wire-primary",
                    "published_at": "2026-02-23T23:00:00+00:00",
                    "score": "0.5",
                    "credibility": "primary",
                }
            ]
        )
    )
    result = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", AS_OF.isoformat(), "--input", str(fixture),
         "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["sentiment_score"] == pytest.approx(0.5, abs=1e-12)
    assert "Traceback" not in result.output


def test_cli_undecodable_fixture_exits_2(tmp_path: Path) -> None:
    """N1: a fixture the reader cannot decode is exit 2, not a traceback."""

    latin1 = tmp_path / "latin1.json"
    latin1.write_bytes(
        '[{"source": "café", "published_at": "2026-02-23T23:00:00+00:00",'
        ' "score": 0.5, "credibility": "primary"}]'.encode("latin-1")
    )
    result = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", AS_OF.isoformat(), "--input", str(latin1)],
    )
    assert result.exit_code == 2, result.output
    assert "invalid sentiment input" in result.output
    assert "Traceback" not in result.output


def test_boundary_294_years_under_default_half_life_keeps_the_score() -> None:
    """B2 boundary: 2.94 years is a subnormal weight, scored exactly."""

    aged = SentimentItem(
        source="wire-primary",
        published_at=AS_OF - timedelta(hours=2.94 * 365 * 24),
        score=0.8,
        credibility="primary",
    )
    result = sentiment_features([aged], as_of=AS_OF)

    assert result["coverage"]["items_used"] == 1
    assert result["sentiment_score"] == 0.8


def test_undecodable_fixture_is_a_typed_error(tmp_path: Path) -> None:
    """JR1: bytes that are not UTF-8 are a typed refusal, not a ValueError leak."""

    latin1 = tmp_path / "latin1.json"
    latin1.write_bytes(
        '[{"source": "café", "published_at": "2026-02-23T23:00:00+00:00",'
        ' "score": 0.5, "credibility": "primary"}]'.encode("latin-1")
    )

    with pytest.raises(SentimentInputError) as raised:
        load_sentiment_items(latin1, as_of=AS_OF)
    assert "UTF-8" in str(raised.value)


def test_fixture_future_unknown_tier_is_dropped_not_rejected(tmp_path: Path) -> None:
    """B1 on the file path: the loader cuts before it validates, like the scorer."""

    fixture = tmp_path / "future-tier.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "source": "wire-primary",
                    "published_at": "2026-02-23T23:00:00+00:00",
                    "score": 0.5,
                    "credibility": "primary",
                },
                {
                    "source": "wire-primary",
                    "published_at": "2026-02-25T00:00:00+00:00",
                    "score": 0.5,
                    "credibility": "rumor",
                },
            ]
        )
    )

    rows = load_sentiment_items(fixture, as_of=AS_OF)
    result = sentiment_features(rows, as_of=AS_OF)

    assert result["sentiment_score"] == 0.5
    assert result["coverage"]["items_used"] == 1
    assert result["coverage"]["items_dropped_future"] == 1


def test_subnormal_boundary_via_cli_half_life_flag(tmp_path: Path) -> None:
    """B2 boundary: the documented --half-life-hours 1 flag no longer divides by 0."""

    fixture = tmp_path / "aged.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "source": "wire-primary",
                    "published_at": (AS_OF - timedelta(hours=1075)).isoformat(),
                    "score": 0.8,
                    "credibility": "primary",
                }
            ]
        )
    )
    result = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", AS_OF.isoformat(), "--input", str(fixture),
         "--half-life-hours", "1", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["sentiment_score"] == 0.8
    assert payload["coverage"]["items_used"] == 1


def test_boolean_score_is_rejected() -> None:
    """#405 N3: ``true`` is not a score, by either input shape."""

    item = SentimentItem(
        source="wire-primary",
        published_at=AS_OF - timedelta(hours=1),
        score=True,
        credibility="primary",
    )
    with pytest.raises(SentimentInputError) as from_item:
        sentiment_features([item], as_of=AS_OF)
    message = str(from_item.value)
    assert "score" in message and "boolean" in message

    mapping = {
        "source": "wire-primary",
        "published_at": AS_OF - timedelta(hours=1),
        "score": True,
        "credibility": "primary",
    }
    with pytest.raises(SentimentInputError) as from_mapping:
        sentiment_features([mapping], as_of=AS_OF)
    assert "boolean" in str(from_mapping.value)


def test_cli_boolean_score_exits_2(tmp_path: Path) -> None:
    """#405 N3: the CLI path refuses the same row with exit 2 and no traceback."""

    path = tmp_path / "items.json"
    path.write_text(
        json.dumps(
            [
                {
                    "source": "wire-primary",
                    "published_at": (AS_OF - timedelta(hours=1)).isoformat(),
                    "score": True,
                    "credibility": "primary",
                }
            ]
        )
    )
    result = runner.invoke(
        app,
        ["sentiment", "features", "--as-of", AS_OF.isoformat(), "--input", str(path)],
    )
    assert result.exit_code == 2, result.output
    assert "invalid sentiment input" in result.output
    assert "Traceback" not in result.output


def test_payload_echoes_as_of() -> None:
    """#405 N4: the artifact records the cut it was read at."""

    items = load_sentiment_items(FIXTURE, as_of=AS_OF)
    result = sentiment_features(items, as_of=AS_OF)

    assert result["as_of"] == AS_OF.isoformat()
    assert datetime.fromisoformat(result["as_of"]) == AS_OF


def test_two_as_of_values_produce_different_payloads() -> None:
    """#405 N4: the echo is the cut, not a constant."""

    later = AS_OF + timedelta(hours=1)
    early = sentiment_features(load_sentiment_items(FIXTURE, as_of=AS_OF), as_of=AS_OF)
    late = sentiment_features(load_sentiment_items(FIXTURE, as_of=later), as_of=later)

    assert early["as_of"] != late["as_of"]
    assert datetime.fromisoformat(late["as_of"]) == later


def test_reading_a_fixture_asks_for_utf8_explicitly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#381: the codec is named, never inherited from the host locale."""

    seen: list[dict[str, object]] = []
    real_read_text = Path.read_text

    def recording_read_text(self: Path, *args: object, **kwargs: object) -> str:
        seen.append(dict(kwargs))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", recording_read_text)
    fixture = tmp_path / "items.json"
    fixture.write_text("[]", encoding="utf-8")

    assert load_sentiment_items(fixture, as_of=AS_OF) == []
    assert seen, "read_text was never called"
    assert seen[0].get("encoding") == "utf-8"


def test_a_utf8_fixture_loads_under_an_ascii_locale(tmp_path: Path) -> None:
    """#381 AC2: the same fixture must load when the preferred encoding is ASCII.

    Loading ``café`` on this host proves nothing: the host's preferred encoding
    is UTF-8, so a bare ``read_text()`` decodes the fixture correctly and the
    bug stays hidden. Only a subprocess with an ASCII locale separates the two.
    """

    fixture = tmp_path / "ascii-locale.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "source": "café",
                    "published_at": "2026-01-01T00:00:00+00:00",
                    "score": 0.5,
                    "credibility": "primary",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    script = (
        "from datetime import datetime, timezone\n"
        "from janus.analysis.sentiment import load_sentiment_items\n"
        f"items = load_sentiment_items({str(fixture)!r}, "
        "as_of=datetime(2026, 1, 2, tzinfo=timezone.utc))\n"
        "assert len(items) == 1, len(items)\n"
        "assert items[0].source == 'caf\\u00e9', items[0].source\n"
        "print('ok')\n"
    )
    env = {
        **os.environ,
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "core"),
    }

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
