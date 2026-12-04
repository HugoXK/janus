"""One addressable form for an entity id (#445).

Before this card the write side accepted any string while `janus://stock/{entity}`
read back only `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`, so `^GSPC` and `BRK/B` could
be stored and never resolved. These tests pin "storable == addressable", and they
pin it on both sides of the same constant: the write-side checker and the read-side
`_PANEL_ENTITY` must accept and refuse the same matrix.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.data.yfinance_source import YFinanceSource
from janus.memory.entities import (
    ENTITY_ID_PATTERN,
    Entity,
    EntityGraph,
    EntityIdError,
    check_entity_id,
)
from janus.memory.security_master import Security, SecurityMaster
from janus.memory.store import JanusStore

ACCEPTED = ["NVDA", "panel:market", "panel:sector", "BRK-B", "A.B_c-d", "a" * 64]
REFUSED = [
    "",  # empty
    "^GSPC",  # an index is not a stock entity
    "BRK/B",  # a share class separator, not a path segment
    " NVDA",  # no stripping: a leading space is a second id waiting to happen
    "NVDA\n",
    "a" * 65,  # one past the maximum
    ".NVDA",  # must start alphanumeric
    "NV DA",
    "%5EGSPC",  # no percent decoding
    None,
    123,
    b"NVDA",
]

_AS_OF = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _store(path: Path) -> JanusStore:
    return JanusStore(str(path / "janus.db"))


@pytest.mark.parametrize("value", ACCEPTED)
def test_an_addressable_id_is_returned_unchanged(value: str) -> None:
    assert check_entity_id(value) == value


@pytest.mark.parametrize("value", REFUSED)
def test_an_unaddressable_id_is_refused_with_the_pattern(value: object) -> None:
    with pytest.raises(EntityIdError) as excinfo:
        check_entity_id(value)

    assert ENTITY_ID_PATTERN in str(excinfo.value)
    assert issubclass(EntityIdError, ValueError)


def test_the_index_refusal_points_at_the_market_panel() -> None:
    with pytest.raises(EntityIdError) as excinfo:
        check_entity_id("^GSPC")

    message = str(excinfo.value)
    assert "panel:market" in message
    assert "^" in message


def test_the_share_class_refusal_names_the_data_source_form() -> None:
    with pytest.raises(EntityIdError) as excinfo:
        check_entity_id("BRK/B")

    assert "BRK-B" in str(excinfo.value)


def test_the_label_names_the_caller() -> None:
    with pytest.raises(EntityIdError) as excinfo:
        check_entity_id("^IXIC", label="features.entity_id")

    assert str(excinfo.value).startswith("features.entity_id must match")


def test_both_sides_agree_on_the_same_matrix() -> None:
    """The read side is the contract; a drift here is the bug this card closes."""

    from janus.mcp.service import _PANEL_ENTITY

    assert _PANEL_ENTITY.pattern == ENTITY_ID_PATTERN

    for value in ACCEPTED:
        assert _PANEL_ENTITY.fullmatch(value) is not None
        assert check_entity_id(value) == value

    for value in REFUSED:
        accepted_by_read = isinstance(value, str) and _PANEL_ENTITY.fullmatch(value)
        assert not accepted_by_read
        with pytest.raises(EntityIdError):
            check_entity_id(value)


def _count(store: JanusStore, table: str) -> int:
    row = store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0])


@pytest.mark.parametrize("entity_id", ["^GSPC", "BRK/B", None])
def test_materialize_refuses_before_writing(tmp_path: Path, entity_id: object) -> None:
    store = _store(tmp_path)
    before = _count(store, "feature_value")

    with pytest.raises(EntityIdError):
        FeatureStore(store).materialize(entity_id, _AS_OF, {"close": 1.0})

    assert _count(store, "feature_value") == before


def test_materialize_accepts_a_panel_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    digest = FeatureStore(store).materialize("panel:sector", _AS_OF, {"close": 1.0})

    assert digest
    assert _count(store, "feature_value") == 1


def test_add_security_refuses_before_writing(tmp_path: Path) -> None:
    master = SecurityMaster(_store(tmp_path))
    before = master.store.connection.execute("SELECT COUNT(*) FROM security").fetchone()[0]

    with pytest.raises(EntityIdError):
        master.add_security(
            Security(id="s-1", entity_id="BRK/B", symbol="BRK/B", valid_from=_AS_OF)
        )

    after = master.store.connection.execute("SELECT COUNT(*) FROM security").fetchone()[0]
    assert after == before


def test_a_share_class_keeps_its_display_symbol(tmp_path: Path) -> None:
    master = SecurityMaster(_store(tmp_path))
    master.add_security(
        Security(id="s-1", entity_id="BRK-B", symbol="BRK/B", valid_from=_AS_OF)
    )

    row = master.store.connection.execute(
        "SELECT entity_id, symbol FROM security WHERE id = 's-1'"
    ).fetchone()
    assert tuple(row) == ("BRK-B", "BRK/B")


def test_entity_graph_refuses_both_entries(tmp_path: Path) -> None:
    graph = EntityGraph(_store(tmp_path))
    entities = _count(graph.store, "entity")
    aliases = _count(graph.store, "entity_alias")

    with pytest.raises(EntityIdError):
        graph.upsert(Entity(id="^GSPC", name="S&P 500"))

    with pytest.raises(EntityIdError):
        graph.add_alias("S&P 500", "^GSPC")

    assert _count(graph.store, "entity") == entities
    assert _count(graph.store, "entity_alias") == aliases


def test_entity_graph_accepts_a_plain_ticker(tmp_path: Path) -> None:
    graph = EntityGraph(_store(tmp_path))
    graph.upsert(Entity(id="NVDA", name="NVIDIA"))
    graph.add_alias("NVIDIA Corp", "NVDA")

    assert graph.get("NVDA") is not None


def _frame() -> pd.DataFrame:
    index = pd.to_datetime(["2026-01-02"])
    return pd.DataFrame(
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


def test_the_provider_is_never_asked_about_an_unaddressable_id() -> None:
    calls: list[str] = []

    def fetcher(ticker: str, start: datetime, end: datetime) -> pd.DataFrame:
        calls.append(ticker)
        return _frame()

    source = YFinanceSource(history_fetcher=fetcher)
    with pytest.raises(EntityIdError):
        source.fetch(
            "^GSPC",
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 4, tzinfo=timezone.utc),
        )

    assert calls == []


def test_a_good_id_still_produces_the_same_observation() -> None:
    source = YFinanceSource(history_fetcher=lambda ticker, start, end: _frame())
    rows = source.fetch(
        "AAPL",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 4, tzinfo=timezone.utc),
    )

    assert [row.id for row in rows] == ["yfinance:price:AAPL:2026-01-02"]
    assert rows[0].raw_uri == "yfinance:AAPL"


def test_the_cli_refuses_an_index_without_a_traceback(tmp_path: Path) -> None:
    store_path = tmp_path / "cli.db"
    features = tmp_path / "f.json"
    features.write_text('{"close": 1.0}', encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "features",
            "materialize",
            "--entity-id",
            "^GSPC",
            "--as-of",
            "2026-12-01T00:00:00Z",
            "--features",
            str(features),
            "--db",
            str(store_path),
        ],
    )

    assert result.exit_code == 1
    assert "entity id" in result.output
    assert ENTITY_ID_PATTERN in result.output
    assert "Traceback" not in result.output
    store = JanusStore(str(store_path))
    assert _count(store, "feature_value") == 0


def test_the_cli_still_writes_an_addressable_id(tmp_path: Path) -> None:
    store_path = tmp_path / "cli.db"
    features = tmp_path / "f.json"
    features.write_text('{"close": 1.0}', encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "features",
            "materialize",
            "--entity-id",
            "NVDA",
            "--as-of",
            "2026-12-01T00:00:00Z",
            "--features",
            str(features),
            "--db",
            str(store_path),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    store = JanusStore(str(store_path))
    assert _count(store, "feature_value") == 1


def test_the_docs_publish_the_same_pattern() -> None:
    text = Path("docs/MCP.md").read_text(encoding="utf-8")
    section = re.search(r"^## Resources$(.*?)^## ", text, re.S | re.M)
    assert section is not None
    body = section.group(1)

    assert body.count(ENTITY_ID_PATTERN.replace("^", "^").replace("$", "$")) >= 2
    assert "%5E" in body
    assert "BRK-B" in body
    assert "panel:market" in body
