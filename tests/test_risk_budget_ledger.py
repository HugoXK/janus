"""Read the book's probabilities from the forecast ledger (#452).

The ledger is the only place a probability is attributable: it names the thesis,
the model version and the instant. These tests pin that the CLI takes the
probability from `Thesis.entity_id` (never from `Prediction.target`), that two
model versions are a refusal rather than an average, and that the published
payload still verifies by hashing what it was handed.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Outcome, Prediction, Thesis
from janus.memory.store import JanusStore
from janus.portfolio.ledger_book import ledger_book

runner = CliRunner()

AS_OF = datetime(2026, 3, 2, tzinfo=timezone.utc)
AS_OF_TEXT = AS_OF.isoformat()
HORIZON = "5d"

A_PATTERN = [0.01, 0.0, -0.01, 0.0]
B_PATTERN = [0.0, 0.02, 0.0, -0.02]


def _csv(tmp_path: Path) -> Path:
    """The two independent series the module tests use, as a long panel."""

    dates = pd.bdate_range(end="2026-02-27", periods=81, tz="UTC")
    columns: dict[str, list[float]] = {}
    for symbol, pattern in {"AAA": A_PATTERN, "BBB": B_PATTERN}.items():
        returns = [pattern[index % len(pattern)] for index in range(80)]
        closes = [100.0]
        for change in returns:
            closes.append(closes[-1] * (1.0 + change))
        columns[symbol] = closes
    prices = pd.DataFrame(columns, index=dates)

    path = tmp_path / "panel.csv"
    rows = ["date,symbol,close,volume"]
    for stamp, row in prices.iterrows():
        for symbol, close in row.items():
            rows.append(f"{stamp.date().isoformat()},{symbol},{close},1000000")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _ledger(tmp_path: Path) -> JanusStore:
    return JanusStore(str(tmp_path / "ledger.db"))


def _thesis(
    store: JanusStore,
    thesis_id: str,
    entity_id: str,
    *,
    horizon: str = HORIZON,
    as_of: datetime = AS_OF,
) -> None:
    store.insert_thesis(
        Thesis(
            id=thesis_id,
            entity_id=entity_id,
            horizon=horizon,
            statement=f"{entity_id} is up",
            as_of=as_of,
        )
    )


def _prediction(
    store: JanusStore,
    prediction_id: str,
    thesis_id: str,
    *,
    probability: float | None,
    model_version: str = "v1",
    target: str = "direction",
    horizon: str = HORIZON,
    as_of: datetime = AS_OF,
    created_at: datetime = AS_OF,
) -> None:
    store.insert_prediction(
        Prediction(
            id=prediction_id,
            thesis_id=thesis_id,
            target=target,
            horizon=horizon,
            probability=probability,
            model_version=model_version,
            features_hash="f" * 64,
            created_at=created_at,
            as_of=as_of,
        )
    )


def _seed_happy(tmp_path: Path) -> JanusStore:
    store = _ledger(tmp_path)
    _thesis(store, "t-aaa", "AAA")
    _thesis(store, "t-bbb", "BBB")
    _prediction(store, "p-aaa", "t-aaa", probability=0.6)
    _prediction(store, "p-bbb", "t-bbb", probability=0.9)
    return store


def _invoke(*args: str):
    return runner.invoke(app, list(args), env={"COLUMNS": "200"})


def _budget(tmp_path: Path, *extra: str, db: Path | None = None):
    return _invoke(
        "portfolio",
        "budget",
        "--prices",
        str(_csv(tmp_path)),
        "--as-of",
        AS_OF_TEXT,
        "--equity",
        "1000000",
        "--max-weight",
        "1.0",
        *(("--db", str(db)) if db is not None else ()),
        *extra,
    )


def _payload(result) -> dict:
    return json.loads(result.output)


def _flat(text: str) -> str:
    """The rendered panel, without styling or wrapping.

    Click renders `BadParameter` inside a rich panel, and the panel's width is
    the terminal's: on a narrow CI terminal a flag can be wrapped mid-word. The
    message is what the assertion is about, not where the box broke the line.
    """

    return "".join(re.sub(r"\x1b\[[0-9;]*m", "", text).split())


def test_the_ledger_book_matches_the_typed_book(tmp_path: Path) -> None:
    store = _seed_happy(tmp_path)
    db = Path(store.path)

    typed = _budget(tmp_path, "--forecast", "AAA=0.6", "--forecast", "BBB=0.9", "--json")
    read = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", db, "--json"
    )

    assert typed.exit_code == 0, typed.output
    assert read.exit_code == 0, read.output
    typed_payload, read_payload = _payload(typed), _payload(read)

    assert [name["weight"] for name in typed_payload["names"]] == [
        name["weight"] for name in read_payload["names"]
    ]
    assert "ledger" not in typed_payload
    assert read_payload["ledger"] == {
        "predictions": 2,
        "as_of": AS_OF_TEXT,
        "horizon": HORIZON,
    }
    # The ledger key is inside the digest, so the same probabilities under a
    # different provenance are a different report.
    assert read_payload["budget_hash"] != typed_payload["budget_hash"]


def test_the_published_payload_still_verifies_by_hashing(tmp_path: Path) -> None:
    store = _seed_happy(tmp_path)
    result = _budget(
        tmp_path,
        "--from-ledger",
        "--ledger-horizon",
        HORIZON,
        "--db",
        Path(store.path),
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = _payload(result)

    expected = payload.pop("budget_hash")
    recomputed = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert recomputed == expected


def test_the_panel_names_the_ledger_read(tmp_path: Path) -> None:
    store = _seed_happy(tmp_path)
    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path)
    )

    assert result.exit_code == 0, result.output
    assert f"ledger 2 predictions at {AS_OF_TEXT}" in result.output


def test_the_ledger_is_read_only(tmp_path: Path) -> None:
    store = _seed_happy(tmp_path)
    before = len(store.list_predictions())
    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path)
    )

    assert result.exit_code == 0, result.output
    assert len(store.list_predictions()) == before
    assert store.get_thesis("t-aaa").status.value == "active"


def test_two_model_versions_are_refused_not_averaged(tmp_path: Path) -> None:
    store = _ledger(tmp_path)
    _thesis(store, "t-aaa", "AAA")
    _prediction(store, "p-1", "t-aaa", probability=0.6, model_version="v1")
    _prediction(store, "p-2", "t-aaa", probability=0.8, model_version="v2")

    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path)
    )

    assert result.exit_code == 2
    assert "AAA" in result.output
    assert "v1" in result.output and "v2" in result.output
    assert "0.7" not in result.output


def test_a_created_at_tie_is_broken_by_id(tmp_path: Path) -> None:
    store = _ledger(tmp_path)
    _thesis(store, "t-aaa", "AAA")
    _prediction(store, "p-a", "t-aaa", probability=0.55, model_version="v1")
    _prediction(store, "p-b", "t-aaa", probability=0.65, model_version="v1")

    first = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path),
        "--json",
    )
    second = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path),
        "--json",
    )

    assert first.exit_code == 0, first.output
    assert first.output == second.output
    # p-b has the larger id, so its probability is the one used: assert the
    # number itself, not just that a row was picked.
    payload = _payload(first)
    assert payload["names"][0]["symbol"] == "AAA"
    store.close()
    book = ledger_book(
        JanusStore(Path(store.path)), as_of=AS_OF, horizon=HORIZON, symbols=["AAA"]
    )
    assert book.forecasts == {"AAA": 0.65}


def test_a_none_probability_is_named_not_zero(tmp_path: Path) -> None:
    store = _ledger(tmp_path)
    _thesis(store, "t-aaa", "AAA")
    _prediction(store, "p-a", "t-aaa", probability=0.6)
    _thesis(store, "t-bbb", "BBB")
    _prediction(store, "p-b", "t-bbb", probability=None)

    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path),
        "--json",
    )

    assert result.exit_code == 0, result.output
    ledger = _payload(result)["ledger"]
    assert {"symbol": "BBB", "reason": "probability is None"} in ledger["excluded"]
    assert [name["symbol"] for name in _payload(result)["names"]] == ["AAA"]


def test_a_ledger_symbol_the_panel_lacks_is_unpriced(tmp_path: Path) -> None:
    store = _ledger(tmp_path)
    _thesis(store, "t-aaa", "AAA")
    _prediction(store, "p-a", "t-aaa", probability=0.6)
    _thesis(store, "t-ccc", "CCC")
    _prediction(store, "p-c", "t-ccc", probability=0.7)

    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path),
        "--json",
    )

    assert result.exit_code == 0, result.output
    assert _payload(result)["ledger"]["unpriced"] == ["CCC"]


def test_target_direction_is_not_read_as_a_ticker(tmp_path: Path) -> None:
    """`target` says what is predicted; the instrument lives on the thesis."""

    store = _ledger(tmp_path)
    _thesis(store, "t-aaa", "AAA")
    _prediction(store, "p-a", "t-aaa", probability=0.6, target="direction")

    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path),
        "--json",
    )

    assert result.exit_code == 0, result.output
    assert [name["symbol"] for name in _payload(result)["names"]] == ["AAA"]


@pytest.mark.parametrize(
    "extra, expected",
    [
        (("--forecast", "AAA=0.6", "--from-ledger", "--ledger-horizon", HORIZON), "exclusive"),
        (("--from-ledger",), "--ledger-horizon"),
        (("--ledger-horizon", HORIZON, "--forecast", "AAA=0.6"), "only applies"),
        (("--from-ledger", "--ledger-horizon", HORIZON), "--db"),
    ],
)
def test_the_flags_refuse_a_partial_read(
    tmp_path: Path, extra: tuple[str, ...], expected: str
) -> None:
    result = _budget(tmp_path, *extra)

    assert result.exit_code == 2
    assert expected.replace(" ", "") in _flat(result.output)


def test_the_wrong_horizon_says_so(tmp_path: Path) -> None:
    store = _seed_happy(tmp_path)
    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", "10d", "--db", Path(store.path)
    )

    assert result.exit_code == 2
    assert f"no directional predictions for 10d at {AS_OF_TEXT}" in result.output


def _settle(store: JanusStore, prediction_id: str, outcome_id: str, realized_at: datetime) -> None:
    store.insert_outcome(
        Outcome(
            id=outcome_id,
            prediction_id=prediction_id,
            realized_value={"direction": "up"},
            realized_at=realized_at,
            source="test",
        )
    )
    store.attach_outcome(prediction_id, outcome_id)


def test_a_prediction_settled_before_the_cut_is_history(tmp_path: Path) -> None:
    store = _seed_happy(tmp_path)
    _settle(store, "p-aaa", "o-1", AS_OF - pd.Timedelta(days=1).to_pytimedelta())

    result = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path),
        "--json",
    )

    assert result.exit_code == 0, result.output
    assert [name["symbol"] for name in _payload(result)["names"]] == ["BBB"]


def test_a_prediction_settled_after_the_cut_stays_in_the_book(tmp_path: Path) -> None:
    """Held at T is decided at T: settling tomorrow does not empty yesterday's book."""

    store = _seed_happy(tmp_path)
    _settle(store, "p-aaa", "o-1", AS_OF + pd.Timedelta(days=1).to_pytimedelta())

    book = ledger_book(store, as_of=AS_OF, horizon=HORIZON, symbols=["AAA", "BBB"])

    assert book.forecasts == {"AAA": 0.6, "BBB": 0.9}
    assert book.excluded == ()


def test_a_thesis_formed_after_the_cut_does_not_explain_a_position(tmp_path: Path) -> None:
    store = _ledger(tmp_path)
    _thesis(store, "t-late", "LATE", as_of=AS_OF + pd.Timedelta(days=2).to_pytimedelta())
    _prediction(store, "p-late", "t-late", probability=0.7)

    book = ledger_book(store, as_of=AS_OF, horizon=HORIZON, symbols=["LATE"])

    assert book.forecasts == {}
    assert "formed after" in book.excluded[0]["reason"]


def test_the_text_and_json_forms_print_the_same_ledger_hash(tmp_path: Path) -> None:
    store = _seed_happy(tmp_path)
    text = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path)
    )
    as_json = _budget(
        tmp_path, "--from-ledger", "--ledger-horizon", HORIZON, "--db", Path(store.path),
        "--json",
    )

    assert text.exit_code == 0, text.output
    published = _payload(as_json)["budget_hash"]
    assert f"budget_hash {published}" in text.output
    assert published != _budget(tmp_path, "--db", Path(store.path)).output
