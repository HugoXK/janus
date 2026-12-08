from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from janus.data.base import DataUnavailable
from janus.data.china import (
    AkShareSource,
    BaoStockSource,
    TushareSource,
    market_for,
)
from janus.data.licensing import SHIPPED_SOURCES, load_postures
from janus.data.registry import SOURCE_NAMES, build_source
from janus.config import Settings
from janus.memory.models import ObservationKind

START = datetime(2026, 2, 2, tzinfo=timezone.utc)
END = datetime(2026, 2, 6, tzinfo=timezone.utc)


class _Frame:
    def __init__(self, rows):
        self._rows = rows

    def to_dict(self, orient="records"):
        assert orient == "records"
        return self._rows


def _ak_rows(entity_id, start, end):
    return _Frame(
        [
            {
                "日期": "2026-02-02",
                "开盘": "10.0",
                "最高": "11.0",
                "最低": "9.5",
                "收盘": "10.5",
                "成交量": "1000",
                "成交额": "10500",
            },
            # A row after the requested end must be dropped, not dated at now.
            {"日期": "2026-02-08", "收盘": "12.0"},
            # A row before the requested start is not in the window either.
            {"日期": "2026-01-30", "收盘": "9.0"},
        ]
    )


def test_akshare_normalizes_to_point_in_time_observations() -> None:
    source = AkShareSource(rows_fetcher=_ak_rows)

    observations = source.fetch("600519.SH", START, END)

    assert len(observations) == 1
    item = observations[0]
    assert item.entity_id == "600519.SH"
    assert item.kind is ObservationKind.price
    assert item.value["close"] == 10.5
    assert item.value["mic"] == "XSHG"
    assert item.unit == "CNY"
    # 15:00 Asia/Shanghai on 2026-02-02 is 07:00 UTC.
    assert item.published_at == datetime(2026, 2, 2, 7, 0, tzinfo=timezone.utc)


def test_hong_kong_bar_is_stamped_at_the_hk_close() -> None:
    source = AkShareSource(rows_fetcher=_ak_rows)

    item = source.fetch("00700.HK", START, END)[0]

    assert item.value["mic"] == "XHKG"
    assert item.unit == "HKD"
    # 16:00 Asia/Hong_Kong is 08:00 UTC.
    assert item.published_at == datetime(2026, 2, 2, 8, 0, tzinfo=timezone.utc)


def test_a_missing_vendor_package_is_a_typed_unavailable() -> None:
    with pytest.raises(DataUnavailable, match="akshare"):
        AkShareSource().fetch("600519.SH", START, END)


def test_tushare_without_a_token_refuses_before_any_request() -> None:
    with pytest.raises(DataUnavailable, match="TUSHARE_TOKEN"):
        TushareSource().fetch("600519.SH", START, END)


def test_tushare_with_an_injected_fetcher_does_not_needs_the_package() -> None:
    source = TushareSource(rows_fetcher=_ak_rows)

    assert source.fetch("600519.SH", START, END)[0].source == "tushare"


def test_baostock_falls_back_to_the_injected_rows() -> None:
    source = BaoStockSource(rows_fetcher=_ak_rows)

    assert source.fetch("000001.SZ", START, END)[0].value["mic"] == "XSHE"


def test_market_is_inferred_only_for_a_known_suffix_or_six_digit_rule() -> None:
    assert market_for("600519.SH")[0] == "XSHG"
    assert market_for("000001.SZ")[0] == "XSHE"
    assert market_for("00700.HK")[0] == "XHKG"
    assert market_for("600519")[0] == "XSHG"
    with pytest.raises(DataUnavailable, match="suffix"):
        market_for("AAPL")


def test_registry_and_licence_postures_know_the_china_sources() -> None:
    assert {"akshare", "tushare", "baostock"} <= set(SOURCE_NAMES)
    assert {"akshare", "tushare", "baostock"} <= set(SHIPPED_SOURCES)

    postures = load_postures(Settings(home=Path("/tmp/janus-china-test")))
    for name in ("akshare", "tushare", "baostock"):
        assert postures[name].storage.value == "allowed"
        assert postures[name].export.value == "denied"


def test_build_source_requires_the_tushare_token() -> None:
    settings = Settings(home=Path("/tmp/janus-china-test"))
    with pytest.raises(Exception, match="TUSHARE_TOKEN"):
        build_source("tushare", settings)
