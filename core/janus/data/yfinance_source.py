from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..memory.entities import check_entity_id
from ..memory.models import Observation, ObservationKind
from .base import DataSource, DataUnavailable

if TYPE_CHECKING:
    from ..markets import Market

HistoryFetcher = Callable[..., Any]

#: Intervals the adapter accepts. Intraday values are the vendor's minute forms;
#: ``1d`` keeps the daily bar every existing caller expects.
DAILY_INTERVAL = "1d"
INTRADAY_INTERVALS: tuple[str, ...] = (
    "1m",
    "2m",
    "5m",
    "15m",
    "30m",
    "60m",
    "90m",
    "1h",
)
VALID_INTERVALS = (DAILY_INTERVAL, *INTRADAY_INTERVALS)
#: Minutes one intraday bar covers, used to stamp the bar at its close.
_INTERVAL_MINUTES = {
    "1m": 1,
    "2m": 2,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "90m": 90,
    "1h": 60,
}


def _market_for_suffix(suffix: str) -> "Market":
    """The registered market that owns ``suffix``, or a named refusal.

    The accepted list is read from :data:`MARKETS`, never hard-coded, so adding
    a market cannot leave this message out of date.
    """

    from ..markets import MARKETS

    for market in MARKETS.values():
        if market.yahoo_suffix and market.yahoo_suffix.casefold() == suffix.casefold():
            return market
    accepted = ", ".join(
        sorted(market.yahoo_suffix for market in MARKETS.values() if market.yahoo_suffix)
    )
    raise ValueError(
        f"unknown ticker suffix {suffix!r}; accepted suffixes: {accepted}"
    )


def resolve_ticker_market(ticker: str) -> "Market":
    """Resolve a Yahoo ticker (``0700.HK``) or a market code (``XHKG``).

    A dotted ticker is matched by its registered suffix, then resolved through
    :func:`resolve_market` so the returned row is the registry's. A bare ticker
    that is not a market code is a US listing, which is the only default and is
    explicit here. An unknown suffix is refused rather than labelled USD.
    """

    from ..markets import resolve_market

    text = str(ticker).strip()
    if "." in text:
        return resolve_market(_market_for_suffix("." + text.rsplit(".", 1)[1]).mic)
    try:
        return resolve_market(text)
    except ValueError:
        return resolve_market("XNYS")


class YFinanceSource(DataSource):
    """Unofficial Yahoo Finance fallback.

    ``yfinance`` is an optional dependency (``janus-market[data]``). Tests and
    callers can inject a ``history_fetcher`` so the adapter stays usable without
    the package.

    ``interval`` selects a daily or intraday series. An intraday bar is stamped
    at its **close** in UTC, not at the time the file was read: the vendor index
    is the bar's start, and a bar's information only exists once it has closed.
    A naive vendor index is interpreted in the exchange zone
    (``America/New_York``) before conversion, so a host in another zone cannot
    shift the bar.
    """

    name = "yfinance"

    def __init__(
        self,
        history_fetcher: Optional[HistoryFetcher] = None,
        *,
        interval: str = DAILY_INTERVAL,
        market_zone: str = "America/New_York",
    ) -> None:
        normalised = interval.strip()
        if normalised not in VALID_INTERVALS:
            raise DataUnavailable(
                f"unsupported interval {interval!r}; choose from "
                f"{', '.join(VALID_INTERVALS)}"
            )
        try:
            ZoneInfo(market_zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise DataUnavailable(
                f"unknown market_zone {market_zone!r}; expected an IANA zone "
                f"such as 'America/New_York'"
            ) from exc
        self._history_fetcher = history_fetcher
        self.interval = normalised
        self.market_zone = market_zone

    @property
    def intraday(self) -> bool:
        return self.interval != DAILY_INTERVAL

    def fetch(self, entity_id: str, start: datetime, end: datetime) -> list[Observation]:
        entity_id = check_entity_id(entity_id)
        market = resolve_ticker_market(entity_id)
        frame = self._history(entity_id, start, end)
        if frame is None or bool(getattr(frame, "empty", False)):
            return []

        observations: list[Observation] = []
        for index, row in frame.iterrows():
            published_at = self._published_at(index)
            if published_at < start.astimezone(timezone.utc):
                continue
            if published_at > end.astimezone(timezone.utc):
                continue
            stamp = published_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            value = {
                "date": published_at.date().isoformat(),
                "timestamp": stamp,
                "interval": self.interval,
                "open": self._number(row.get("Open")),
                "high": self._number(row.get("High")),
                "low": self._number(row.get("Low")),
                "close": self._number(row.get("Close")),
                "adj_close": self._number(row.get("Adj Close")),
                "volume": self._number(row.get("Volume")),
            }
            raw_hash = hashlib.sha256(
                json.dumps(value, sort_keys=True).encode("utf-8")
            ).hexdigest()
            suffix = stamp if self.intraday else published_at.date().isoformat()
            observations.append(
                Observation(
                    id=f"yfinance:price:{entity_id}:{suffix}",
                    entity_id=entity_id,
                    kind=ObservationKind.price,
                    source=self.name,
                    published_at=published_at,
                    observed_at=datetime.now(timezone.utc),
                    value=value,
                    unit=market.currency,
                    confidence=0.7,
                    raw_hash=raw_hash,
                    raw_uri=f"yfinance:{entity_id}",
                )
            )
        return sorted(observations, key=lambda item: (item.published_at, item.id))

    def _history(self, entity_id: str, start: datetime, end: datetime) -> Any:
        if self._history_fetcher is not None:
            return self._history_fetcher(entity_id, start, end)

        try:
            import yfinance as yf
        except ImportError as exc:
            raise DataUnavailable(
                "yfinance is not installed; install janus-market[data]"
            ) from exc

        ticker = yf.Ticker(entity_id)
        # yfinance treats ``end`` as exclusive while every other adapter and
        # the CLI window treat the named day as included, so ask for the day
        # after the caller's end date.
        return ticker.history(
            start=start.date(),
            end=(end.date() + timedelta(days=1)).isoformat(),
            interval=self.interval,
            auto_adjust=False,
            prepost=False,
        )

    def _published_at(self, index: Any) -> datetime:
        value = index
        if hasattr(value, "to_pydatetime"):
            value = value.to_pydatetime()
        if isinstance(value, datetime):
            stamp = value
        elif isinstance(value, date):
            stamp = datetime.combine(value, dt_time.min)
        else:
            text = str(value)
            try:
                stamp = datetime.fromisoformat(text)
            except ValueError:
                stamp = datetime.combine(
                    date.fromisoformat(text[:10]), dt_time.min
                )
        if not self.intraday:
            # The daily business date is the fact; every daily adapter stamps it
            # at the end of the UTC day so a later fetch in another zone cannot
            # move it to the previous day.
            return datetime.combine(stamp.date(), dt_time(23, 59, 59), tzinfo=timezone.utc)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo(self.market_zone))
        stamp = stamp.astimezone(timezone.utc)
        return stamp + timedelta(minutes=_INTERVAL_MINUTES[self.interval])

    @staticmethod
    def _number(value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
