"""The grain guard shared by every daily projection of stored price rows.

An intraday bar is stored as an ordinary ``kind=price`` observation with its
``interval`` recorded in ``value`` (``1m``, ``5m``, ...). The readers that build
a *daily* series collapse rows by UTC date and keep one bar per date, which is
correct only for daily bars: an intraday-only store would silently become a
one-bar-per-day series carrying the last bar's OHLCV.

So the daily projections refuse an intraday row by name instead of picking a
winner. A store that holds minute bars is a different question (a minute frame)
and must be read as such; the refusal tells the operator which way to go.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

#: The one interval a daily projection may read. Matches the yfinance adapter's
#: ``DAILY_INTERVAL``; kept here so the analysis layer does not import a data
#: adapter just for a constant.
DAILY_INTERVAL = "1d"


class IntradayGrainError(ValueError):
    """A daily projection was asked to read intraday price bars."""


def require_daily_bar(
    value: Optional[Mapping[str, Any]], *, entity_id: str, source: str = ""
) -> None:
    """Refuse an intraday price row with a named error.

    A row without an ``interval`` key predates the intraday adapter and is daily
    by construction; ``1d`` is the adapter's explicit daily marker. Everything
    else is a minute bar and cannot feed a daily frame.
    """

    interval = (value or {}).get("interval")
    if interval is None:
        return
    text = str(interval).strip().lower()
    if text == DAILY_INTERVAL:
        return
    origin = f" from {source}" if source else ""
    raise IntradayGrainError(
        f"entity {entity_id!r} holds {interval!r} intraday bars{origin}; "
        "the daily price frame and its daily readers are not defined over "
        "intraday bars — ingest daily bars (--interval 1d) into a store the "
        "daily panel reads, or read the intraday rows directly"
    )
