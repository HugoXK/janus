"""Options-implied features: the fixture contract, fail-closed paths, and provenance.

Chain content is committed under ``tests/fixtures/options/ACME`` because the
repository has no point-in-time chain feed. Every case inserts the fixture into
a ``tmp_path`` store and runs the CLI, so the store path is the same one a user
would pass.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from janus.analysis.options import (
    DEFAULT_MAX_AGE_HOURS,
    MAX_MAX_AGE_HOURS,
    InsufficientData,
    OptionsError,
    select_snapshot,
)
from janus.analysis import options as options_module
from janus.cli import app
from janus.contracts import SCHEMA_VERSION, check_schema
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import open_store

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "options" / "ACME"
PACK = "2026-02-15T00:00:00+00:00"
runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter splits option names."""
    return _ANSI.sub("", text)


def _fixture(name: str) -> Observation:
    return Observation(**json.loads((FIXTURES / name).read_text(encoding="utf-8")))


def _db(tmp_path: Path, fixtures: list[str] = ("complete.json",)) -> Path:
    path = tmp_path / "janus.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(str(path))
    try:
        for name in fixtures:
            store.insert_observation(_fixture(name))
    finally:
        store.close()
    return path


def _implied(db: Path, as_of: str = PACK, *extra: str):
    return runner.invoke(
        app,
        [
            "options",
            "implied",
            "--entity",
            "ACME",
            "--as-of",
            as_of,
            "--db",
            str(db),
            *extra,
        ],
    )


def _payload(result) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


# Happy path ----------------------------------------------------------------


def test_happy_path_is_a_number_not_a_screenshot(tmp_path: Path) -> None:
    payload = _payload(_implied(_db(tmp_path), PACK, "--json"))

    assert [row["expiry"] for row in payload["expiries"]] == [
        "2026-03-20",
        "2026-06-19",
        "2026-09-18",
    ]
    front = payload["expiries"][0]
    assert front["atm_iv"] == pytest.approx(0.320, abs=1e-9)
    assert front["skew_95_105"] == pytest.approx(0.06, abs=1e-9)
    assert front["put_call_oi"] == pytest.approx(1.24, abs=1e-9)
    assert front["implied_move_pct"] == pytest.approx(0.048, abs=1e-9)
    assert front["contracts"] == 14
    assert payload["underlying_price"] == pytest.approx(100.0, abs=1e-9)
    summary = payload["summary"]
    assert summary["front"] == "2026-03-20"
    assert summary["back"] == "2026-09-18"
    assert summary["term_slope"] == pytest.approx(0.320 - 0.295, abs=1e-9)
    assert summary["put_call_oi"] == pytest.approx(1.32, abs=1e-9)


def test_every_row_carries_its_provenance(tmp_path: Path) -> None:
    payload = _payload(_implied(_db(tmp_path), PACK, "--json"))

    for row in payload["expiries"]:
        assert row["observation_id"]
        assert row["published_at"]
        assert row["snapshot_id"]
        assert row["strikes_used"]["atm"] == 100.0
        assert row["strikes_used"]["skew_low"] == 95.0
        assert row["strikes_used"]["skew_high"] == 105.0
    summary = payload["summary"]
    assert summary["observation_id"] == payload["observation_id"]
    assert summary["published_at"] == payload["published_at"]


def test_text_lines_name_the_observation_and_time(tmp_path: Path) -> None:
    result = _implied(_db(tmp_path), PACK)

    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 4
    for line in lines:
        assert "id=options:ACME:2026-02-13T21:00:00+00:00" in line
        assert "published=2026-02-13T21:00:00+00:00" in line
    assert "atm_iv 32.0%" in lines[0]
    assert "skew_95_105 +6.0p" in lines[0]
    assert "term_slope +2.5p" in lines[-1]


# Snapshot selection --------------------------------------------------------


def test_as_of_before_the_first_snapshot_is_an_error_quoting_as_of(tmp_path: Path) -> None:
    result = _implied(_db(tmp_path), "2026-02-13T20:00:00+00:00")

    assert result.exit_code == 3
    assert "insufficient data — no option chain at or before" in result.stderr
    assert "2026-02-13T20:00:00+00:00" in result.stderr


def test_as_of_selects_the_newest_snapshot_by_published_at(tmp_path: Path) -> None:
    payload = _payload(
        _implied(_db(tmp_path, ["next_day.json", "complete.json"]), "2026-02-16T00:00:00+00:00", "--json")
    )

    assert payload["observation_id"] == "options:ACME:2026-02-15T21:00:00+00:00"
    assert payload["expiries"][0]["atm_iv"] == pytest.approx(0.330, abs=1e-9)


def test_insertion_order_cannot_change_the_choice(tmp_path: Path) -> None:
    forward = _db(tmp_path / "forward", ["complete.json", "next_day.json"])
    backward = _db(tmp_path / "backward", ["next_day.json", "complete.json"])
    ahead = _payload(_implied(forward, "2026-02-16T00:00:00+00:00", "--json"))
    behind = _payload(_implied(backward, "2026-02-16T00:00:00+00:00", "--json"))

    assert ahead["observation_id"] == behind["observation_id"]


def test_tie_on_published_at_breaks_on_id() -> None:
    stamp = datetime(2026, 2, 13, 21, tzinfo=timezone.utc)
    first = _fixture("complete.json").model_copy(
        update={"id": "options:ACME:a", "published_at": stamp}
    )
    second = _fixture("complete.json").model_copy(
        update={"id": "options:ACME:b", "published_at": stamp}
    )

    chosen = select_snapshot([first, second], stamp)

    assert chosen.id == "options:ACME:b"


# Staleness -----------------------------------------------------------------


def test_stale_chain_fails_closed_and_names_id_and_age(tmp_path: Path) -> None:
    db = _db(tmp_path, ["stale.json"])

    result = _implied(db, PACK, "--max-age-hours", "48")

    assert result.exit_code == 3
    assert "stale option chain options:ACME:2026-01-05T21:00:00+00:00" in result.stderr
    assert "963.00h" in result.stderr


def test_default_age_limit_passes_at_95h_and_fails_at_97h(tmp_path: Path) -> None:
    db = _db(tmp_path)
    published = datetime(2026, 2, 13, 21, tzinfo=timezone.utc)

    inside = _implied(db, (published + timedelta(hours=95)).isoformat(), "--json")
    outside = _implied(db, (published + timedelta(hours=97)).isoformat())

    assert inside.exit_code == 0, inside.output
    assert outside.exit_code == 3
    assert f"(max {DEFAULT_MAX_AGE_HOURS}h)" in outside.stderr


# Incomplete / malformed chains --------------------------------------------


def test_missing_atm_put_implied_vol_names_the_contract(tmp_path: Path) -> None:
    result = _implied(_db(tmp_path, ["incomplete.json"]), PACK)

    assert result.exit_code == 3
    assert (
        "insufficient data — no put implied_vol at strike 100.0 expiry 2026-03-20"
        in result.stderr
    )


def test_absent_moneyness_is_named_not_widened(tmp_path: Path) -> None:
    result = _implied(_db(tmp_path, ["wide_strikes.json"]), PACK)

    assert result.exit_code == 3
    assert "insufficient data — no call strike within 2.5% of 95.00" in result.stderr
    assert "expiry 2026-03-20" in result.stderr


def test_snapshot_without_any_implied_vol_is_insufficient(tmp_path: Path) -> None:
    result = _implied(_db(tmp_path, ["no_iv.json"]), PACK)

    assert result.exit_code == 3
    assert "insufficient data — snapshot carries no implied_vol" in result.stderr


def test_crossed_quote_names_right_strike_and_expiry(tmp_path: Path) -> None:
    result = _implied(_db(tmp_path, ["crossed.json"]), PACK)

    assert result.exit_code == 3
    assert result.stderr.strip() == (
        "crossed quote at call 100.0 expiry 2026-03-20: bid 3.1 > ask 2.9"
    )


def test_last_price_is_never_substituted_for_a_missing_bid(tmp_path: Path) -> None:
    result = _implied(_db(tmp_path, ["last_only.json"]), PACK)

    assert result.exit_code == 3
    assert "missing bid at call 100.0 expiry 2026-03-20" in result.stderr


def test_implied_vol_above_three_is_a_data_quality_error(tmp_path: Path) -> None:
    broken = _fixture("complete.json")
    value = json.loads(json.dumps(broken.value))
    value["expiries"][0]["contracts"][3]["implied_vol"] = 32.0
    broken = broken.model_copy(update={"value": value})
    path = tmp_path / "percent.db"
    store = open_store(str(path))
    try:
        store.insert_observation(broken)
    finally:
        store.close()

    result = _implied(path, PACK)

    assert result.exit_code == 3
    assert "outside [0, 3.0]" in result.stderr


# Determinism and tie-breaks ------------------------------------------------


def test_expiry_rows_are_ordered_and_atm_ties_choose_the_lower_strike() -> None:
    stamp = datetime(2026, 2, 13, 21, tzinfo=timezone.utc)
    contracts = []
    for strike in (90.0, 95.0, 105.0, 110.0):
        for right in ("call", "put"):
            contracts.append(
                {
                    "right": right,
                    "strike": strike,
                    "bid": 4.0,
                    "ask": 4.2,
                    "last": 4.1,
                    "volume": 10,
                    "open_interest": 10,
                    "implied_vol": 0.30,
                }
            )
    value = {
        "underlying_price": 100.0,
        "currency": "USD",
        "expiries": [
            {"expiry": "2026-09-18", "contracts": contracts},
            {"expiry": "2026-03-20", "contracts": contracts},
        ],
    }
    row = Observation(
        id="options:ACME:tie",
        entity_id="ACME",
        kind=ObservationKind.option_chain,
        source="fixture",
        published_at=stamp,
        observed_at=stamp,
        value=value,
        raw_hash="sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest(),
    )

    payload = options_module.implied_features(row)

    assert [item["expiry"] for item in payload["expiries"]] == ["2026-03-20", "2026-09-18"]
    assert payload["expiries"][0]["strikes_used"]["atm"] == 95.0
    assert payload["summary"]["term_slope"] == pytest.approx(0.0, abs=1e-12)


def test_two_hash_seeds_produce_byte_identical_json(tmp_path: Path) -> None:
    db = _db(tmp_path)
    command = [
        sys.executable,
        "-c",
        "from janus.cli import app; app()",
        "options",
        "implied",
        "--entity",
        "ACME",
        "--as-of",
        PACK,
        "--db",
        str(db),
        "--json",
    ]
    outputs = []
    for seed in ("0", "12345"):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "core") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONHASHSEED"] = seed
        completed = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)

    assert outputs[0] == outputs[1]
    assert len(json.loads(outputs[0])["expiries"]) == 3


# Contract and docs ---------------------------------------------------------


def test_option_chain_is_an_additive_contract_kind() -> None:
    schema = json.loads((ROOT / "schemas" / "janus.schema.json").read_text(encoding="utf-8"))

    assert schema["schema_version"] == SCHEMA_VERSION
    assert "option_chain" in schema["$defs"]["Observation"]["$defs"]["ObservationKind"]["enum"]
    assert ObservationKind.option_chain.value == "option_chain"
    ok, detail = check_schema(ROOT / "schemas" / "janus.schema.json")
    assert ok, detail


def test_no_pricer_or_extra_dependency_is_imported() -> None:
    tree = ast.parse(inspect.getsource(options_module))
    allowed = {"__future__", "dataclasses", "datetime", "math", "typing"}
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= allowed, roots
    assert "scipy" not in inspect.getsource(options_module)


def test_docs_define_the_metrics_and_the_limitations() -> None:
    analysis = (ROOT / "docs" / "ANALYSIS.md").read_text(encoding="utf-8")
    marker = "\n## Options-implied (v1)\n"
    assert marker in analysis
    section = analysis.split(marker, 1)[1].split("\n## ", 1)[0]
    for term in (
        "atm_iv",
        "skew_95_105",
        "term_slope",
        "put_call_oi",
        "implied_move_pct",
        "2.5%",
        "Black-Scholes",
        "options greeks",
        "European",
        "solved",
        "moneyness",
        "max_age_hours",
    ):
        assert term in section, term

    data_model = (ROOT / "docs" / "DATA_MODEL.md").read_text(encoding="utf-8")
    assert "option_chain" in data_model
    assert "underlying_price" in data_model


def test_insufficient_data_keeps_the_typed_message() -> None:
    with pytest.raises(InsufficientData):
        select_snapshot([], datetime(2026, 2, 15, tzinfo=timezone.utc))


def test_select_snapshot_rejects_unbounded_max_age_as_typed_error() -> None:
    chain = _chain("options:ACME:early", "2026-02-13T21:00:00+00:00")
    with pytest.raises(OptionsError, match="max_age_hours"):
        select_snapshot(
            [chain],
            datetime(2026, 2, 15, tzinfo=timezone.utc),
            MAX_MAX_AGE_HOURS + 1,
        )


# Solved IV and greeks ------------------------------------------------------

CALL_MID = 10.450583572185565
PUT_MID = 5.573526022256971


def _chain(
    snapshot_id: str,
    published: str,
    *,
    spot: float = 100.0,
    expiry: str = "2027-02-15",
    call_mid: float = CALL_MID,
    put_mid: float = PUT_MID,
    call_quote: dict[str, float] | None = None,
    put_quote: dict[str, float] | None = None,
) -> Observation:
    contracts = []
    for right, mid, quote in (
        ("call", call_mid, call_quote),
        ("put", put_mid, put_quote),
    ):
        row: dict[str, object] = {
            "right": right,
            "strike": 100.0,
            "implied_vol": 0.99,
            "last": 0.0,
            "open_interest": 1.0,
            **(quote if quote is not None else {"bid": mid, "ask": mid}),
        }
        contracts.append(row)
    value = {
        "underlying_price": spot,
        "currency": "USD",
        "expiries": [{"expiry": expiry, "contracts": contracts}],
    }
    stamp = datetime.fromisoformat(published)
    return Observation(
        id=snapshot_id,
        entity_id="ACME",
        kind=ObservationKind.option_chain,
        source="fixture",
        published_at=stamp,
        observed_at=stamp,
        value=value,
        raw_hash="sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest(),
    )


def _greeks_db(base: Path, *observations: Observation) -> Path:
    path = base / "greeks.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(str(path))
    try:
        for observation in observations:
            store.insert_observation(observation)
    finally:
        store.close()
    return path


def _greeks(db: Path, *extra: str):
    return runner.invoke(
        app,
        [
            "options",
            "greeks",
            "--entity",
            "ACME",
            "--as-of",
            PACK,
            "--db",
            str(db),
            *extra,
        ],
    )


def _greeks_payload(result) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_greeks_json_shape_selects_as_of_and_ignores_stored_iv(tmp_path: Path) -> None:
    db = _greeks_db(
        tmp_path,
        _chain("options:ACME:early", "2026-02-13T21:00:00+00:00"),
        _chain("options:ACME:later", "2026-02-16T00:00:00+00:00", spot=200.0),
    )

    payload = _greeks_payload(_greeks(db, "--json", "--rate", "0.05"))

    assert set(payload) == {
        "as_of",
        "entity_id",
        "snapshot_id",
        "observation_id",
        "published_at",
        "underlying_price",
        "rate",
        "dividend_yield",
        "expiries",
    }
    assert payload["as_of"] == PACK
    assert payload["snapshot_id"] == "options:ACME:early"
    assert payload["observation_id"] == "options:ACME:early"
    assert payload["underlying_price"] == 100.0
    assert payload["rate"] == 0.05
    assert payload["dividend_yield"] == 0.0
    row = payload["expiries"][0]
    assert set(row) == {"expiry", "time_to_expiry_years", "contracts"}
    assert row["expiry"] == "2027-02-15"
    assert row["time_to_expiry_years"] == pytest.approx(1.0, abs=1e-12)
    assert [contract["right"] for contract in row["contracts"]] == ["call", "put"]
    for contract in row["contracts"]:
        assert set(contract) == {
            "right",
            "strike",
            "mid",
            "solved_iv",
            "delta",
            "gamma",
            "vega",
            "theta",
            "rho",
        }
        assert contract["solved_iv"] == pytest.approx(0.20, abs=1e-8)
    assert row["contracts"][0]["mid"] == pytest.approx(CALL_MID, abs=1e-12)
    assert row["contracts"][0]["delta"] == pytest.approx(0.6368306511756191, abs=1e-9)


def test_greeks_json_is_byte_identical_across_hash_seeds(tmp_path: Path) -> None:
    db = _greeks_db(
        tmp_path, _chain("options:ACME:early", "2026-02-13T21:00:00+00:00")
    )
    command = [
        sys.executable,
        "-c",
        "from janus.cli import app; app()",
        "options",
        "greeks",
        "--entity",
        "ACME",
        "--as-of",
        PACK,
        "--db",
        str(db),
        "--json",
        "--rate",
        "0.05",
    ]
    outputs = []
    for seed in ("0", "12345"):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "core") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONHASHSEED"] = seed
        completed = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)

    assert outputs[0] == outputs[1]
    assert json.loads(outputs[0])["snapshot_id"] == "options:ACME:early"


def test_greeks_text_lines_name_contract_and_snapshot(tmp_path: Path) -> None:
    db = _greeks_db(
        tmp_path, _chain("options:ACME:early", "2026-02-13T21:00:00+00:00")
    )

    result = _greeks(db, "--rate", "0.05")

    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    assert "call" in lines[0] and "put" in lines[1]
    for line in lines:
        assert "2027-02-15" in line
        assert "strike=100" in line
        assert "iv=20.00%" in line
        assert "delta=" in line
        assert "vega=" in line
        assert "snapshot=options:ACME:early" in line
        assert "id=options:ACME:early" in line
        assert "published=2026-02-13T21:00:00+00:00" in line


@pytest.mark.parametrize(
    ("snapshot_id", "published", "chain", "needle"),
    [
        (
            "options:ACME:stale",
            "2026-02-10T00:00:00+00:00",
            {},
            "stale option chain options:ACME:stale",
        ),
        (
            "options:ACME:expired",
            "2026-02-13T21:00:00+00:00",
            {"expiry": "2026-02-15"},
            "2026-02-15",
        ),
        (
            "options:ACME:missing",
            "2026-02-13T21:00:00+00:00",
            {"call_quote": {"ask": CALL_MID}},
            "missing bid at call 100.0 expiry 2027-02-15",
        ),
        (
            "options:ACME:crossed",
            "2026-02-13T21:00:00+00:00",
            {"call_quote": {"bid": CALL_MID + 1.0, "ask": CALL_MID}},
            "crossed quote at call 100.0 expiry 2027-02-15",
        ),
        (
            "options:ACME:lower",
            "2026-02-13T21:00:00+00:00",
            {"call_mid": 0.0},
            "lower bound",
        ),
        (
            "options:ACME:high",
            "2026-02-13T21:00:00+00:00",
            {"call_mid": 99.0},
            "MAX_IMPLIED_VOL=3.0",
        ),
    ],
)
def test_greeks_fail_closed_exit_3_without_json(
    tmp_path: Path,
    snapshot_id: str,
    published: str,
    chain: dict[str, Any],
    needle: str,
) -> None:
    result = _greeks(
        _greeks_db(tmp_path, _chain(snapshot_id, published, **chain)), "--json"
    )

    assert result.exit_code == 3, result.output
    assert needle in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--rate", "nan"),
        ("--dividend-yield", "inf"),
        ("--max-age-hours", "-1"),
        ("--max-age-hours", str(MAX_MAX_AGE_HOURS + 1)),
    ],
)
def test_greeks_invalid_flags_exit_2_naming_flag(
    tmp_path: Path, flag: str, value: str
) -> None:
    db = _greeks_db(
        tmp_path, _chain("options:ACME:early", "2026-02-13T21:00:00+00:00")
    )

    result = _greeks(db, flag, value)

    assert result.exit_code == 2
    assert flag in _plain(result.stderr)


@pytest.mark.parametrize("command", ["implied", "greeks"])
def test_read_commands_refuse_missing_store_without_creating_it(
    tmp_path: Path, command: str
) -> None:
    db = tmp_path / "missing.db"
    result = runner.invoke(
        app,
        [
            "options",
            command,
            "--entity",
            "ACME",
            "--as-of",
            PACK,
            "--db",
            str(db),
            "--json",
        ],
    )

    assert result.exit_code == 1, result.output
    assert "store_unavailable" in result.output and "no store at" in result.output
    assert "Traceback" not in result.output
    assert not db.exists()


def test_implied_huge_max_age_exits_2_without_traceback(tmp_path: Path) -> None:
    result = _implied(
        _db(tmp_path), PACK, "--max-age-hours", str(MAX_MAX_AGE_HOURS + 1)
    )

    assert result.exit_code == 2, result.output
    assert "Traceback" not in result.output
    assert "--max-age-hours" in _plain(result.stderr)
