"""One addressable form for entity ids (#445).

``janus://stock/{entity}`` reads an id only when it matches the closed charset
``^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$``. Before this card the write side accepted
anything, so ``^GSPC`` (an index) and ``BRK/B`` (a share class) could be stored
and would then never be readable. These tests pin the single pattern, the three
write entries, the market-panel pointer for indices, the data-source form for
share classes, and the one place the pattern is repeated (the MCP resource doc)
so the two sides cannot drift apart silently.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.feature_store import FeatureStore
from janus.analysis.features import features_hash
from janus.cli import app
from janus.data.yfinance_source import YFinanceSource
from janus.mcp.service import _PANEL_ENTITY, _panel_entity
from janus.memory.entities import (
    ENTITY_ID_PATTERN,
    Entity,
    EntityGraph,
    EntityIdError,
    check_entity_id,
)
from janus.memory.security_master import Security, SecurityMaster
from janus.memory.store import JanusStore

AS_OF = datetime(2026, 12, 1, tzinfo=timezone.utc)
AS_OF_ISO = "2026-12-01T00:00:00+00:00"

ACCEPTED = [
    "NVDA",
    "panel:market",
    "panel:sector",
    "BRK-B",
    "A.B_c-d",
    "A" + "a" * 63,
]

REJECTED = [
    "A" + "a" * 64,
    "^GSPC",
    "^IXIC",
    "^DJI",
    "BRK/B",
    "%5EGSPC",
    "",
    "   ",
    "NVDA ",
    "NVDA\n",
    "-NVDA",
    ".NVDA",
    "_NVDA",
    "NVDA;rm -rf /",
    "NVDA$(id)",
    "NVDA|x",
    "NVDA\u00e9",
    "NVDA\x00",
]

NOT_STRINGS: list[object] = [None, 123, b"NVDA"]

runner = CliRunner()


def _count(store: JanusStore, table: str) -> int:
    return store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _security(security_id: str, entity_id: str, symbol: str) -> Security:
    return Security(
        id=security_id,
        entity_id=entity_id,
        symbol=symbol,
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


# --------------------------------------------------------------------------
# AC1: one pattern, one exception, one checker
# --------------------------------------------------------------------------


def test_pattern_is_the_addressable_form_and_the_message_carries_it() -> None:
    assert ENTITY_ID_PATTERN == r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
    assert issubclass(EntityIdError, ValueError)

    # The checker returns the original value: no strip, no case fold.
    assert check_entity_id("NVDA") == "NVDA"
    assert check_entity_id("nvda") == "nvda"

    with pytest.raises(EntityIdError) as caught:
        check_entity_id("NVDA ")
    message = str(caught.value)
    assert message.startswith("entity id must match ")
    assert ENTITY_ID_PATTERN in message
    assert "got 'NVDA '" in message

    with pytest.raises(EntityIdError) as labelled:
        check_entity_id("^GSPC", label="entity_id")
    assert str(labelled.value).startswith("entity_id must match ")


@pytest.mark.parametrize("value", ACCEPTED)
def test_matrix_accepts(value: str) -> None:
    assert check_entity_id(value) == value


@pytest.mark.parametrize("value", REJECTED)
def test_matrix_rejects(value: str) -> None:
    with pytest.raises(EntityIdError) as caught:
        check_entity_id(value)

    message = str(caught.value)
    assert ENTITY_ID_PATTERN in message
    # One line, whatever the value held: a newline in an id is a hint-injection
    # surface and must not survive into the refusal.
    assert "\n" not in message


@pytest.mark.parametrize("value", NOT_STRINGS)
def test_non_string_input_is_rejected(value: object) -> None:
    with pytest.raises(EntityIdError) as caught:
        check_entity_id(value)

    message = str(caught.value)
    assert ENTITY_ID_PATTERN in message
    assert repr(value) in message


def test_a_long_value_is_truncated_in_the_message() -> None:
    with pytest.raises(EntityIdError) as caught:
        check_entity_id("a" * 1000)

    echoed = str(caught.value).split("got ", 1)[1]
    assert len(echoed) <= 80


# --------------------------------------------------------------------------
# AC2: the three write entries, each accepting one and refusing one
# --------------------------------------------------------------------------


def test_feature_store_materialize_refuses_before_it_writes() -> None:
    store = JanusStore(":memory:")
    features = FeatureStore(store)

    digest = features.materialize("NVDA", AS_OF, {"close": 100.0})
    before = _count(store, "feature_value")
    assert before > 0

    with pytest.raises(EntityIdError) as caught:
        features.materialize("^GSPC", AS_OF, {"close": 4200.0})
    assert ENTITY_ID_PATTERN in str(caught.value)
    assert _count(store, "feature_value") == before
    assert digest == features_hash({"close": 100.0})


def test_feature_store_validates_the_id_before_the_as_of() -> None:
    store = JanusStore(":memory:")

    with pytest.raises(EntityIdError):
        FeatureStore(store).materialize("^GSPC", datetime(2026, 12, 1), {"close": 1.0})

    assert _count(store, "feature_value") == 0


def test_security_master_refuses_before_it_writes() -> None:
    store = JanusStore(":memory:")
    master = SecurityMaster(store)

    master.add_security(_security("s-nvda", "NVDA", "NVDA"))
    before = _count(store, "security")
    assert before == 1

    with pytest.raises(EntityIdError) as caught:
        master.add_security(_security("s-brk", "BRK/B", "BRK/B"))
    message = str(caught.value)
    assert ENTITY_ID_PATTERN in message
    assert "BRK-B" in message
    assert _count(store, "security") == before


def test_entity_graph_upsert_and_alias_refuse_before_they_write() -> None:
    store = JanusStore(":memory:")
    graph = EntityGraph(store)

    graph.upsert(Entity(id="NVDA", name="NVIDIA"))
    entities_before = _count(store, "entity")
    with pytest.raises(EntityIdError):
        graph.upsert(Entity(id="^GSPC", name="S&P 500"))
    assert _count(store, "entity") == entities_before

    graph.add_alias("NVDA", "NVDA")
    aliases_before = _count(store, "entity_alias")
    with pytest.raises(EntityIdError) as caught:
        graph.add_alias("S&P 500", "^GSPC")
    assert ENTITY_ID_PATTERN in str(caught.value)
    assert _count(store, "entity_alias") == aliases_before


# --------------------------------------------------------------------------
# AC3: an index is not a stock entity
# --------------------------------------------------------------------------


@pytest.mark.parametrize("index_id", ["^GSPC", "^IXIC", "^DJI"])
def test_index_ids_point_at_the_market_panel(index_id: str) -> None:
    with pytest.raises(EntityIdError) as caught:
        check_entity_id(index_id)
    assert "panel:market" in str(caught.value)

    store = JanusStore(":memory:")
    with pytest.raises(EntityIdError) as from_features:
        FeatureStore(store).materialize(index_id, AS_OF, {"close": 1.0})
    assert "panel:market" in str(from_features.value)

    with pytest.raises(EntityIdError) as from_security:
        SecurityMaster(store).add_security(_security("s", index_id, index_id))
    assert "panel:market" in str(from_security.value)

    with pytest.raises(EntityIdError) as from_graph:
        EntityGraph(store).upsert(Entity(id=index_id, name="index"))
    assert "panel:market" in str(from_graph.value)


def test_panel_entities_stay_addressable() -> None:
    store = JanusStore(":memory:")
    features = FeatureStore(store)

    assert check_entity_id("panel:market") == "panel:market"
    assert check_entity_id("panel:sector") == "panel:sector"
    features.materialize("panel:market", AS_OF, {"regime": "up"})
    features.materialize("panel:sector", AS_OF, {"benchmark": "SPY"})
    assert _count(store, "feature_value") == 2


# --------------------------------------------------------------------------
# AC4: the id is constrained, the display symbol is not
# --------------------------------------------------------------------------


def test_share_class_keeps_the_display_symbol_separate() -> None:
    with pytest.raises(EntityIdError) as caught:
        check_entity_id("BRK/B")
    assert "BRK-B" in str(caught.value)

    store = JanusStore(":memory:")
    SecurityMaster(store).add_security(_security("s-brk", "BRK-B", "BRK/B"))
    row = store.connection.execute(
        "SELECT entity_id, symbol FROM security WHERE id = ?", ("s-brk",)
    ).fetchone()
    assert (row["entity_id"], row["symbol"]) == ("BRK-B", "BRK/B")


# --------------------------------------------------------------------------
# AC5: the adapter never hands a bad id to the provider
# --------------------------------------------------------------------------


def test_yfinance_refuses_before_it_calls_the_provider() -> None:
    calls: list[str] = []

    def fetcher(ticker: str, start: datetime, end: datetime):
        calls.append(ticker)
        return None

    source = YFinanceSource(history_fetcher=fetcher)

    with pytest.raises(EntityIdError):
        source.fetch(
            "^GSPC",
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 4, tzinfo=timezone.utc),
        )
    assert calls == []


def test_yfinance_good_id_keeps_ids_and_raw_uri() -> None:
    import pandas as pd

    index = pd.to_datetime(["2026-01-02"])
    frame = pd.DataFrame(
        {
            "Open": [99.0],
            "High": [102.0],
            "Low": [98.0],
            "Close": [100.0],
            "Adj Close": [99.0],
            "Volume": [1000.0],
        },
        index=index,
    )
    source = YFinanceSource(history_fetcher=lambda ticker, start, end: frame)
    rows = source.fetch(
        "AAPL",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 4, tzinfo=timezone.utc),
    )
    assert [row.id for row in rows] == ["yfinance:price:AAPL:2026-01-02"]
    assert rows[0].raw_uri == "yfinance:AAPL"


# --------------------------------------------------------------------------
# AC6: the read side and the write side are one charset
# --------------------------------------------------------------------------


def test_read_side_and_write_side_share_one_charset() -> None:
    assert _PANEL_ENTITY.pattern == ENTITY_ID_PATTERN

    for value in ACCEPTED:
        assert check_entity_id(value) == _panel_entity(value, label="entity id")
    for value in REJECTED + NOT_STRINGS:  # type: ignore[operator]
        with pytest.raises(ValueError):
            check_entity_id(value)
        with pytest.raises(ValueError):
            _panel_entity(value, label="entity id")  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# AC7: the CLI error path
# --------------------------------------------------------------------------


def _features_file(tmp_path: Path) -> Path:
    path = tmp_path / "features.json"
    path.write_text(json.dumps({"close": 100.0}), encoding="utf-8")
    return path


def _row_count(db: str) -> int:
    store = JanusStore(db)
    return _count(store, "feature_value")


def test_cli_refuses_a_bad_id_with_one_clean_line(tmp_path: Path) -> None:
    db = str(tmp_path / "janus.db")
    result = runner.invoke(
        app,
        [
            "features", "materialize",
            "--entity-id", "^GSPC",
            "--as-of", AS_OF_ISO,
            "--features", str(_features_file(tmp_path)),
            "--db", db,
        ],
    )

    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "entity id" in lines[0]
    assert ENTITY_ID_PATTERN in lines[0]
    assert _row_count(db) == 0


def test_cli_good_id_output_does_not_depend_on_the_id(tmp_path: Path) -> None:
    db = str(tmp_path / "janus.db")
    payload = _features_file(tmp_path)
    seen: dict[str, str] = {}

    for entity_id in ("NVDA", "ACME"):
        result = runner.invoke(
            app,
            [
                "features", "materialize",
                "--entity-id", entity_id,
                "--as-of", AS_OF_ISO,
                "--features", str(payload),
                "--db", db,
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        body = json.loads(result.stdout)
        seen[entity_id] = body["features_hash"]
        assert body["as_of"] == AS_OF_ISO

    assert seen["NVDA"] == seen["ACME"] == features_hash({"close": 100.0})


# --------------------------------------------------------------------------
# AC8: the doc is locked by a test, not by a reader
# --------------------------------------------------------------------------


def _resources_section() -> str:
    text = Path("docs/MCP.md").read_text(encoding="utf-8")
    start = text.index("## Resources")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def test_resources_section_documents_the_one_id_form() -> None:
    section = _resources_section()

    assert section.count(ENTITY_ID_PATTERN) >= 2
    assert "%5E" in section
    assert "BRK-B" in section
    assert "EntityIdError" in section


def test_cli_conflict_still_reports_a_conflict(tmp_path: Path) -> None:
    db = str(tmp_path / "janus.db")
    payload = _features_file(tmp_path)
    first = runner.invoke(
        app,
        [
            "features", "materialize",
            "--entity-id", "NVDA",
            "--as-of", AS_OF_ISO,
            "--features", str(payload),
            "--db", db,
        ],
    )
    assert first.exit_code == 0, first.output

    payload.write_text(json.dumps({"close": 101.0}), encoding="utf-8")
    second = runner.invoke(
        app,
        [
            "features", "materialize",
            "--entity-id", "NVDA",
            "--as-of", AS_OF_ISO,
            "--features", str(payload),
            "--db", db,
        ],
    )
    assert second.exit_code == 1, second.output
    assert "error [conflict]" in second.output
