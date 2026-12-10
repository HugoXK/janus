"""China and Hong Kong end-of-day price adapters (#729).

The shipped US adapters speak one vendor each. This module adds the three
common China/HK entry points behind the same ``DataSource`` contract:

- ``AkShareSource`` uses the optional ``akshare`` package;
- ``TushareSource`` uses the optional ``tushare`` package and an explicit token;
- ``BaoStockSource`` uses the optional ``baostock`` package as the fallback.

Every adapter accepts an injected ``rows_fetcher`` so tests and offline callers
can normalize a fixture without installing any of the packages. The packages
are imported lazily and their absence is a typed ``DataUnavailable``, not an
ImportError out of the scheduler.

Point-in-time semantics: the daily bar is stamped at the exchange close in the
exchange's own zone, converted to UTC. A row dated after ``end`` is dropped even
if a vendor returns it, and a future bar is never dated at the request time.

Adjustment posture: these adapters request unadjusted bars (AkShare ``adjust=""``,
Tushare ``pro.daily``, BaoStock ``adjustflag="3"``), so ``adj_close`` is ``None``
and no ``split_factor`` is written. A corporate action surfaces as an
``unadjusted_split`` warning from the quality layer until an operator declares
the split factor; ``docs/DATA_SOURCES.md`` states the same next to the China
table, and ``tests/test_china_sources.py`` pins the posture.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time as dt_time, timezone
from typing import Any, Callable, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from ..memory.entities import check_entity_id
from ..memory.models import Observation, ObservationKind
from .base import DataSource, DataUnavailable

RowsFetcher = Callable[[str, datetime, datetime], Iterable[Any]]

#: Exchange mapping for the two-suffix and bare-ticker forms the vendors use.
MARKETS: dict[str, tuple[str, str, str, int]] = {
    # suffix: (MIC, currency, timezone, close hour)
    "SH": ("XSHG", "CNY", "Asia/Shanghai", 15),
    "SS": ("XSHG", "CNY", "Asia/Shanghai", 15),
    "SZ": ("XSHE", "CNY", "Asia/Shanghai", 15),
    "HK": ("XHKG", "HKD", "Asia/Hong_Kong", 16),
}

DATE_KEYS = ("date", "日期", "trade_date", "time")
OPEN_KEYS = ("open", "开盘")
HIGH_KEYS = ("high", "最高")
LOW_KEYS = ("low", "最低")
CLOSE_KEYS = ("close", "收盘")
ADJ_KEYS = ("adj_close", "复权收盘", "adjust")
VOLUME_KEYS = ("volume", "成交量", "vol")
AMOUNT_KEYS = ("amount", "成交额")


def market_for(entity_id: str) -> tuple[str, str, str, int]:
    """MIC, currency, zone and close hour for an A-share or HK id.

    ``600519.SH`` and ``600519`` both resolve to XSHG; ``000001.SZ`` to XSHE;
    ``00700.HK`` to XHKG. A bare six-digit id uses the Shanghai rule for 5/6/9
    and Shenzhen for 0/1/2/3, which is the convention the exchanges publish.
    """

    symbol = entity_id.strip().upper()
    suffix = symbol.rsplit(".", 1)[-1] if "." in symbol else ""
    if suffix in MARKETS:
        return MARKETS[suffix]
    digits = symbol.split(".", 1)[0]
    if digits.isdigit() and len(digits) == 6:
        if digits[0] in "569":
            return MARKETS["SH"]
        if digits[0] in "0123":
            return MARKETS["SZ"]
    # Hong Kong ids are commonly five digits but some vendors pad them; without
    # a suffix there is no safe way to tell them from A-shares.
    raise DataUnavailable(
        f"cannot infer a China/HK market for {entity_id!r}; use a .SH, .SZ or .HK suffix"
    )


def _suffix_of(entity_id: str) -> str:
    symbol = entity_id.strip().upper()
    return symbol.rsplit(".", 1)[-1] if "." in symbol else ""


def _bare_code(entity_id: str) -> str:
    return entity_id.strip().upper().split(".", 1)[0]


#: BaoStock prefixes the code with the exchange instead of suffixing it.
BAOSTOCK_PREFIXES = {"SH": "sh.", "SS": "sh.", "SZ": "sz."}


def _baostock_code(entity_id: str) -> str:
    """``600519.SH`` -> ``sh.600519``; BaoStock has no Hong Kong series."""

    suffix = _suffix_of(entity_id)
    prefix = BAOSTOCK_PREFIXES.get(suffix)
    if prefix is None:
        raise DataUnavailable(
            f"baostock does not serve Hong Kong or unknown ids: {entity_id!r}; "
            "use akshare or tushare for .HK, or pass a .SH/.SZ id"
        )
    return prefix + _bare_code(entity_id)


def _pick(row: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def _scaled(value: Optional[float], factor: float) -> Optional[float]:
    """Apply a vendor-unit factor, keeping an absent value absent."""

    return None if value is None else value * factor


def _number(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # drop NaN


def _date(value: Any) -> Optional[date]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for form in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], form).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


class _ChinaPriceSource(DataSource):
    """Shared normalization; subclasses only talk to their vendor.

    The currency and MIC of a row come from :func:`market_for`, never from a
    class attribute: one class emits both ``CNY`` and ``HKD`` rows.
    """

    def __init__(self, rows_fetcher: Optional[RowsFetcher] = None) -> None:
        self._rows_fetcher = rows_fetcher

    def fetch(self, entity_id: str, start: datetime, end: datetime) -> list[Observation]:
        entity_id = check_entity_id(entity_id)
        mic, currency, zone, close_hour = market_for(entity_id)
        if start.tzinfo is None or end.tzinfo is None:
            raise DataUnavailable("fetch window must be timezone-aware")
        if start > end:
            raise DataUnavailable("fetch start is after end")
        rows = self._fetch_rows(entity_id, start, end)
        volume_factor, amount_factor = self._unit_factors(entity_id)
        if hasattr(rows, "to_dict") or not isinstance(rows, list):
            rows = self._frame_rows(rows)
        observations: list[Observation] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            trading_date = _date(_pick(row, DATE_KEYS))
            close = _number(_pick(row, CLOSE_KEYS))
            if trading_date is None or close is None:
                continue
            if not start.date() <= trading_date <= end.date():
                continue
            local_close = datetime.combine(
                trading_date, dt_time(close_hour, 0), tzinfo=ZoneInfo(zone)
            )
            published_at = local_close.astimezone(timezone.utc)
            value = {
                "date": trading_date.isoformat(),
                "open": _number(_pick(row, OPEN_KEYS)),
                "high": _number(_pick(row, HIGH_KEYS)),
                "low": _number(_pick(row, LOW_KEYS)),
                "close": close,
                "adj_close": _number(_pick(row, ADJ_KEYS)),
                "volume": _scaled(_number(_pick(row, VOLUME_KEYS)), volume_factor),
                "amount": _scaled(_number(_pick(row, AMOUNT_KEYS)), amount_factor),
                "volume_unit": "shares",
                "amount_unit": currency,
                "mic": mic,
                "currency": currency,
            }
            raw_hash = hashlib.sha256(
                json.dumps(value, sort_keys=True).encode("utf-8")
            ).hexdigest()
            observations.append(
                Observation(
                    id=f"{self.name}:price:{entity_id}:{trading_date.isoformat()}",
                    entity_id=entity_id,
                    kind=ObservationKind.price,
                    source=self.name,
                    published_at=published_at,
                    value=value,
                    unit=currency,
                    confidence=0.7,
                    raw_hash=raw_hash,
                    raw_uri=f"{self.name}:{entity_id}",
                )
            )
        return sorted(observations, key=lambda item: (item.published_at, item.id))

    def _fetch_rows(
        self, entity_id: str, start: datetime, end: datetime
    ) -> Iterable[Any]:
        if self._rows_fetcher is not None:
            return self._rows_fetcher(entity_id, start, end)
        raise NotImplementedError

    def _unit_factors(self, entity_id: str) -> tuple[float, float]:
        """Multipliers from the vendor's volume/amount units to shares and CNY.

        The same column name means different things per vendor: AkShare
        ``成交量`` is 手 (100 shares) and ``成交额`` 元; Tushare ``vol`` is 手
        and ``amount`` 千元; BaoStock reports 股 and 元. The Hong Kong endpoints
        report shares in the market's own currency, so they need no factor.
        A row therefore carries canonical ``volume`` (shares) and ``amount``
        (the market currency) plus ``volume_unit``/``amount_unit``.
        """

        return (1.0, 1.0)

    @staticmethod
    def _frame_rows(frame: Any) -> list[Mapping[str, Any]]:
        """Turn a pandas-like frame into row mappings without importing pandas."""

        if frame is None:
            return []
        if hasattr(frame, "to_dict"):
            try:
                records = frame.to_dict(orient="records")
                return [row for row in records if isinstance(row, Mapping)]
            except TypeError:
                pass
        return [row for row in frame if isinstance(row, Mapping)]


class AkShareSource(_ChinaPriceSource):
    """AkShare daily bars (optional ``akshare`` extra)."""

    name = "akshare"

    def _unit_factors(self, entity_id: str) -> tuple[float, float]:
        if _suffix_of(entity_id) == "HK":
            return (1.0, 1.0)
        return (100.0, 1.0)  # 成交量 手 -> shares; 成交额 already 元

    def _fetch_rows(
        self, entity_id: str, start: datetime, end: datetime
    ) -> Iterable[Any]:
        if self._rows_fetcher is not None:
            return self._rows_fetcher(entity_id, start, end)
        try:
            import akshare as ak
        except ImportError as exc:
            raise DataUnavailable(
                "akshare is not installed; install akshare (optional, lazy-imported)"
            ) from exc
        # Both AkShare history endpoints take the bare code; the HK series is a
        # different endpoint, not the A-share one with a different symbol.
        symbol = _bare_code(entity_id)
        if _suffix_of(entity_id) == "HK":
            frame = ak.stock_hk_hist(
                symbol=symbol,
                period="daily",
                start_date=start.date().strftime("%Y%m%d"),
                end_date=end.date().strftime("%Y%m%d"),
                adjust="",
            )
        else:
            frame = ak.stock_zh_a_hist(
                symbol=symbol,
                period="daily",
                start_date=start.date().strftime("%Y%m%d"),
                end_date=end.date().strftime("%Y%m%d"),
                adjust="",
            )
        return self._frame_rows(frame)


class TushareSource(_ChinaPriceSource):
    """Tushare Pro daily bars (optional token and package)."""

    name = "tushare"

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        rows_fetcher: Optional[RowsFetcher] = None,
    ) -> None:
        super().__init__(rows_fetcher=rows_fetcher)
        self.token = token

    def health(self) -> dict[str, str]:
        return {
            "name": self.name,
            "status": "configured" if self.token else "unconfigured",
        }

    def _unit_factors(self, entity_id: str) -> tuple[float, float]:
        if _suffix_of(entity_id) == "HK":
            return (1.0, 1.0)
        return (100.0, 1000.0)  # vol 手 -> shares; amount 千元 -> 元

    def _fetch_rows(
        self, entity_id: str, start: datetime, end: datetime
    ) -> Iterable[Any]:
        if self._rows_fetcher is not None:
            return self._rows_fetcher(entity_id, start, end)
        if not self.token:
            raise DataUnavailable("TUSHARE_TOKEN is not configured")
        try:
            import tushare as ts
        except ImportError as exc:
            raise DataUnavailable(
                "tushare is not installed; install tushare (optional, lazy-imported)"
            ) from exc
        pro = ts.pro_api(self.token)
        # ``pro.daily`` is the A-share series; Hong Kong has its own endpoint.
        if _suffix_of(entity_id) == "HK":
            frame = pro.hk_daily(
                ts_code=entity_id.upper(),
                start_date=start.date().strftime("%Y%m%d"),
                end_date=end.date().strftime("%Y%m%d"),
            )
        else:
            frame = pro.daily(
                ts_code=entity_id.upper(),
                start_date=start.date().strftime("%Y%m%d"),
                end_date=end.date().strftime("%Y%m%d"),
            )
        return self._frame_rows(frame)


class BaoStockSource(_ChinaPriceSource):
    """BaoStock daily bars as the no-token fallback."""

    name = "baostock"

    def _unit_factors(self, entity_id: str) -> tuple[float, float]:
        return (1.0, 1.0)  # volume already 股, amount already 元

    def _fetch_rows(
        self, entity_id: str, start: datetime, end: datetime
    ) -> Iterable[Any]:
        # BaoStock is A-share only; refuse .HK before logging in, so a Hong Kong
        # id fails as a typed unavailable instead of an empty frame.
        code = _baostock_code(entity_id)
        if self._rows_fetcher is not None:
            return self._rows_fetcher(entity_id, start, end)
        try:
            import baostock as bs
        except ImportError as exc:
            raise DataUnavailable(
                "baostock is not installed; install baostock (optional, lazy-imported)"
            ) from exc
        login = bs.login()
        if getattr(login, "error_code", "0") != "0":
            raise DataUnavailable(
                f"baostock login failed: {getattr(login, 'error_msg', 'unknown')}"
            )
        try:
            result = bs.query_history_k_data_plus(
                code,
                "date,open,high,low,close,volume,amount",
                start_date=start.date().isoformat(),
                end_date=end.date().isoformat(),
                frequency="d",
                adjustflag="3",
            )
            rows = []
            while getattr(result, "error_code", "0") == "0" and result.next():
                rows.append(dict(zip(result.fields, result.get_row_data())))
            if getattr(result, "error_code", "0") != "0":
                raise DataUnavailable(
                    f"baostock query failed: {getattr(result, 'error_msg', 'unknown')}"
                )
            return rows
        finally:
            bs.logout()
