"""Build a shipped ingestion adapter from its command-line name.

The adapters are useful only when an operator can reach them, and the pieces a
caller must remember — which provider key belongs to which source, where the
HTTP cache lives, whether RSS needs feeds — are exactly the pieces a registry
can own in one place. It constructs an adapter and nothing else: fetching and
persistence stay with ``IngestionScheduler``, so the licence gate still runs
before a request.
"""

from __future__ import annotations

from typing import Optional, Sequence

from ..config import PROVIDER_ENV, Settings
from .base import DataSource, DataUnavailable
from .cache import HttpCache
from .china import AkShareSource, BaoStockSource, TushareSource
from .fred import FREDSource
from .gdelt import GDELTSource
from .rss import RSSSource
from .sec_edgar import SECEdgarSource
from .tiingo import TiingoSource
from .yfinance_source import YFinanceSource

#: Command-line names, in the order ``janus ingest --help`` presents them.
SOURCE_NAMES: tuple[str, ...] = (
    "tiingo",
    "yfinance",
    "akshare",
    "tushare",
    "baostock",
    "fred",
    "sec_edgar",
    "gdelt",
    "rss",
)

#: Provider keys the CLI must look up in ``Settings.providers``. The tuple is
#: ``(settings key, environment name)`` so the refusal can name the variable an
#: operator already exports instead of a config-file spelling.
PROVIDER_KEYS: dict[str, tuple[str, str]] = {
    "tiingo": ("tiingo_api_key", PROVIDER_ENV["tiingo_api_key"]),
    "tushare": ("tushare_token", PROVIDER_ENV["tushare_token"]),
    "fred": ("fred_api_key", PROVIDER_ENV["fred_api_key"]),
    "sec_edgar": ("sec_user_agent", PROVIDER_ENV["sec_user_agent"]),
}


class SourceUnavailable(ValueError):
    """A source cannot be constructed from the current settings."""


def _provider(settings: Settings, name: str) -> Optional[str]:
    key, _ = PROVIDER_KEYS[name]
    value = settings.providers.get(key)
    return value or None


def _required_provider(settings: Settings, name: str) -> str:
    value = _provider(settings, name)
    if value:
        return value
    _, env_name = PROVIDER_KEYS[name]
    raise SourceUnavailable(
        f"source {name!r} needs {env_name}; set it in the environment or in "
        f"[providers] {PROVIDER_KEYS[name][0]}"
    )


def _cache(settings: Settings) -> HttpCache:
    """One file-backed cache per home directory, shared by every source."""

    return HttpCache(settings.home / "cache" / "http")


def build_source(
    name: str,
    settings: Settings,
    *,
    feeds: Optional[Sequence[str]] = None,
    vintage: Optional[str] = None,
    interval: Optional[str] = None,
) -> DataSource:
    """Construct the adapter named ``name`` or refuse with a typed error.

    ``ValueError`` here is a usage error (exit 2), not an empty ingest: a typo
    in a source name or a missing provider key must not look like "no rows
    today".
    """

    key = name.strip().lower()
    if key not in SOURCE_NAMES:
        raise SourceUnavailable(
            f"unknown source {name!r}; choose from {', '.join(SOURCE_NAMES)}"
        )

    if interval not in (None, "1d") and key != "yfinance":
        raise SourceUnavailable(
            f"source {key!r} does not support --interval; only yfinance does"
        )
    cache = _cache(settings)
    if key == "tiingo":
        return TiingoSource(api_key=_required_provider(settings, key), cache=cache)
    if key == "yfinance":
        try:
            return YFinanceSource(interval=interval or "1d")
        except DataUnavailable as exc:
            raise SourceUnavailable(str(exc)) from exc
    if key == "akshare":
        return AkShareSource()
    if key == "tushare":
        return TushareSource(token=_required_provider(settings, key))
    if key == "baostock":
        return BaoStockSource()
    if key == "fred":
        return FREDSource(
            api_key=_required_provider(settings, key),
            vintage=vintage,
            cache=cache,
        )
    if key == "sec_edgar":
        return SECEdgarSource(
            user_agent=_provider(settings, key), cache=cache
        )
    if key == "gdelt":
        return GDELTSource(cache=cache)
    # RSS is the only adapter whose target is data the operator supplies.
    if not feeds:
        raise SourceUnavailable("source 'rss' needs at least one --feed URL")
    return RSSSource(list(feeds), cache=cache)
