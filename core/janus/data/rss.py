from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Iterable, Optional
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urljoin,
    urlparse,
    urlsplit,
    urlunparse,
    urlunsplit,
)
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

import httpx
from defusedxml import ElementTree as DefusedElementTree
from defusedxml.common import DefusedXmlException

from ..logging import redact
from ..memory.entities import normalize_text
from ..memory.models import Observation, ObservationKind
from .base import DataSource, DataUnavailable
from .cache import HttpCache
from .gdelt_enrich import normalize_headline


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, "")
    )


_TRACKING_QUERY_KEYS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_HEADLINE_WINDOW = timedelta(hours=24)
_OUTLET_SUFFIX_RE = re.compile(r"\s+-\s+([^-]{1,40})$")


def _is_tracking_query_key(key: str) -> bool:
    folded = key.casefold()
    return folded.startswith("utm_") or folded in _TRACKING_QUERY_KEYS


def url_equivalence_key(
    url: str,
) -> tuple[str, str, Optional[int], str, tuple[tuple[str, str], ...]]:
    """The deterministic key shared by near-equivalent story URLs.

    Scheme (http/https), a leading ``www.``, the default port for the URL's
    scheme, a trailing path slash, the fragment and tracking query parameters
    are ignored; meaningful query parameters stay, in order. Userinfo is kept
    so two accounts on one host stay distinct. A malformed URL keeps a
    lowercased raw shape instead of raising out of ingestion.
    """

    raw = url.strip()
    try:
        parts = urlsplit(raw)
        hostname = parts.hostname or ""
        port = parts.port
    except ValueError:
        return ("invalid", raw.casefold(), None, "", ())
    scheme = parts.scheme.casefold()
    if scheme in ("http", "https"):
        scheme = "https"
    host = hostname.casefold()
    if host.startswith("www."):
        host = host[4:]
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parts.username:
        host = f"{parts.username.casefold()}@{host}"
    if port == _DEFAULT_PORTS.get(parts.scheme.casefold()):
        port = None
    query = tuple(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_query_key(key)
    )
    return (scheme, host, port, parts.path.rstrip("/"), query)


def _feed_outlets(observations: Iterable[Observation]) -> frozenset[str]:
    """Known outlet names: feed and item hosts plus their first labels."""

    outlets: set[str] = set()
    for observation in observations:
        value = observation.value or {}
        for candidate in (value.get("feed"), value.get("url") or observation.raw_uri):
            try:
                host = (urlsplit(str(candidate or "").strip()).hostname or "").casefold()
            except ValueError:
                continue
            if host.startswith("www."):
                host = host[4:]
            if host:
                outlets.add(normalize_text(host))
                outlets.add(normalize_text(host.split(".")[0]))
    outlets.discard("")
    return frozenset(outlets)


def _headline_key(title: str, outlets: frozenset[str]) -> str:
    """Normalize a title, stripping only an exact outlet-name suffix."""

    text = str(title or "")
    match = _OUTLET_SUFFIX_RE.search(text)
    if match is not None and normalize_text(match.group(1)) in outlets:
        text = text[: match.start()]
    return normalize_headline(text)


def _collapse_near_duplicates(
    observations: Iterable[Observation],
) -> list[Observation]:
    """Fold near-duplicate observations into their earliest anchor.

    URL-equivalent observations form one group regardless of time. Non-empty
    headline-equivalent observations fold only while each member stays within
    24 hours of its group's earliest anchor member; a suffix is dropped only
    when it names exactly a feed or item host (or its first label). Each group
    keeps its earliest ``(published_at, id, feed, url, title)`` member
    unchanged as the anchor (its id, url and raw_hash) and records every folded
    member in ``value["syndicated_from"]`` sorted by ``(feed, url)``; singleton
    anchors get an empty list.
    """

    ordered = sorted(
        observations,
        key=lambda item: (
            item.published_at,
            item.id,
            str((item.value or {}).get("feed") or ""),
            str((item.value or {}).get("url") or item.raw_uri or ""),
            str((item.value or {}).get("title") or ""),
        ),
    )
    if not ordered:
        return []

    parent = list(range(len(ordered)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[max(left_root, right_root)] = min(left_root, right_root)

    url_groups: dict[tuple, list[int]] = {}
    for index, observation in enumerate(ordered):
        value = observation.value or {}
        url = str(value.get("url") or observation.raw_uri or "")
        url_groups.setdefault(url_equivalence_key(url), []).append(index)
    for indexes in url_groups.values():
        for index in indexes[1:]:
            union(indexes[0], index)

    outlets = _feed_outlets(ordered)
    headline_groups: dict[str, list[int]] = {}
    for index, observation in enumerate(ordered):
        title = str((observation.value or {}).get("title") or "")
        headline = _headline_key(title, outlets)
        if headline:
            headline_groups.setdefault(headline, []).append(index)
    for indexes in headline_groups.values():
        anchor = find(indexes[0])
        anchor_time = ordered[anchor].published_at
        for index in indexes[1:]:
            root = find(index)
            if root != anchor and ordered[index].published_at - anchor_time <= _HEADLINE_WINDOW:
                union(anchor, root)
                anchor = find(anchor)
                anchor_time = ordered[anchor].published_at

    groups: dict[int, list[Observation]] = {}
    for index, observation in enumerate(ordered):
        groups.setdefault(find(index), []).append(observation)
    collapsed: list[Observation] = []
    for members in groups.values():
        anchor_observation = members[0]
        value = dict(anchor_observation.value or {})
        value["syndicated_from"] = sorted(
            (
                {
                    "feed": str((member.value or {}).get("feed") or ""),
                    "url": str(
                        (member.value or {}).get("url") or member.raw_uri or ""
                    ),
                }
                for member in members[1:]
            ),
            key=lambda item: (item["feed"], item["url"]),
        )
        collapsed.append(anchor_observation.model_copy(update={"value": value}))
    return sorted(collapsed, key=lambda item: (item.published_at, item.id))


# Longest server-requested pause, in seconds. A feed that answers
# ``Retry-After: 86400`` must not park a CLI for a day, so a value above this
# falls back to the local backoff instead of being honoured.
RETRY_AFTER_LIMIT = 60

# Longest digit run read from ``Retry-After``. Any value this module honours is
# at most two significant digits (``RETRY_AFTER_LIMIT``), and the extra room
# only tolerates zero padding; eight digits stays far below CPython's 4300-digit
# limit for ``int(str)``, so the parse is total for every header a server can
# send. Without the bound a 4301-digit header raises ``ValueError`` inside
# ``_retry_wait`` and escapes the retry ladder.
RETRY_AFTER_MAX_DIGITS = 8


def _retry_after_seconds(response: httpx.Response) -> Optional[float]:
    """The server's delta-seconds pause, or ``None`` when the value is unusable.

    Only the delta-seconds form is read: an HTTP-date is a valid ABNF form but
    needs the client clock to interpret, so it is treated as missing and the
    caller keeps its exponential backoff. Anything that is not a plain run of
    ASCII digits (``-3``, ``abc``, ``1.5``, ``+7``, and the non-ASCII digits
    ``str.isdigit`` also admits) is likewise missing, as is a digit run longer
    than ``RETRY_AFTER_MAX_DIGITS`` (``int()`` refuses very long strings).
    """

    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    text = raw.strip()
    if not (text.isascii() and text.isdigit()):
        return None
    if len(text) > RETRY_AFTER_MAX_DIGITS:
        return None
    seconds = int(text)
    if seconds > RETRY_AFTER_LIMIT:
        return None
    return float(seconds)


def _retry_wait(response: httpx.Response, attempt: int) -> float:
    """Honour a usable ``Retry-After``; otherwise keep the local backoff."""

    honoured = _retry_after_seconds(response)
    if honoured is None:
        return 0.5 * (2**attempt)
    return honoured


def _element_text(element: ElementTree.Element) -> str:
    """All descendant text in document order, whitespace-normalized.

    Runs are joined with a space before collapsing so block markup such as
    ``<p>ACME</p><p>wins</p>`` reads as ``ACME wins`` instead of gluing words.
    Escaped or CDATA markup stays literal: no HTML tag stripping happens here.
    """

    return " ".join(" ".join(element.itertext()).split())


def _child_text(element: ElementTree.Element, names: tuple[str, ...]) -> str:
    for child in element:
        tag = child.tag.split("}")[-1].lower()
        if tag in names:
            return _element_text(child)
    return ""


def _link(element: ElementTree.Element) -> str:
    href_links: list[tuple[str, str]] = []
    text_link = ""
    for child in element:
        tag = child.tag.split("}")[-1].lower()
        if tag != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        text = (child.text or "").strip()
        if href:
            rel = (child.attrib.get("rel") or "").strip().casefold()
            href_links.append((rel, href))
        if text and not text_link:
            text_link = text
    for rel, href in href_links:
        if rel in ("", "alternate"):
            return href
    if href_links:
        return href_links[0][1]
    return text_link


_ALLOWED_LINK_SCHEMES = frozenset({"http", "https"})


def _resolved_link(link: str, feed: str) -> Optional[str]:
    raw = link.strip()
    if not raw or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw
    ):
        return None
    try:
        raw_parts = urlsplit(raw)
        if (
            raw_parts.scheme.casefold() in _ALLOWED_LINK_SCHEMES
            and not raw_parts.hostname
        ):
            return None
        if raw.startswith("//") and not raw_parts.hostname:
            return None
        absolute = urljoin(feed, raw)
        parts = urlsplit(absolute)
        if parts.scheme.casefold() not in _ALLOWED_LINK_SCHEMES:
            return None
        if not parts.hostname:
            return None
        _ = parts.port
        return canonical_url(absolute)
    except ValueError:
        return None


def _parse_date(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        stamp = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


# robots.txt user agent: names the client so a publisher can grant a group.
ROBOTS_USER_AGENT = "Janus"
_URL_USERINFO = re.compile(r"(?i)\b(https?://)[^\s/?#]+@")


def _strip_userinfo(text: str) -> str:
    """Drop all URL userinfo (including username-only) before redaction."""
    return _URL_USERINFO.sub(r"\1", text)


def _origin(url: str) -> Optional[str]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    host = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def _robots_allows(parser: RobotFileParser, url: str) -> bool:
    """Longest-match Allow/Disallow (RobotFileParser groups; Allow wins ties)."""
    parsed = urlparse(unquote(url))
    filename = quote(urlunparse(("", "", parsed.path, parsed.params, parsed.query, parsed.fragment))) or "/"
    entries = [e for e in getattr(parser, "entries", []) if e.applies_to(ROBOTS_USER_AGENT)]
    entry = entries[0] if entries else getattr(parser, "default_entry", None)
    matches = [line for line in entry.rulelines if line.applies_to(filename)] if entry else []
    if not matches:
        return True
    longest = max(len(line.path) for line in matches)
    return any(line.allowance for line in matches if len(line.path) == longest)


class RSSSource(DataSource):
    """RSS 2.0 and Atom ingestion with exact and near-duplicate dedup.

    Atom links prefer the first ``rel="alternate"`` (or rel-less) ``href`` and
    otherwise fall back to the first ``href``; RSS text links are also read.
    Relative links resolve against the feed URL, and only http(s) links with a
    host survive canonicalization. Exact canonical URLs keep the existing
    ``rss:<entity>:<digest>`` id. In-window observations are also collapsed
    deterministically: URLs that differ only by
    scheme (http/https), leading ``www.``, default port, a trailing path slash,
    fragment or tracking query parameter are one story, and items sharing a
    non-empty normalized headline within 24 hours of their earliest anchor
    (exact feed/item outlet suffix stripped) fold even across URLs. Malformed
    links are skipped. The earliest ``(published_at, id, feed, url, title)``
    item is the anchor and keeps its own id, url and raw_hash; each folded item's feed and
    URL is recorded in the anchor's ``value["syndicated_from"]`` sorted by
    ``(feed, url)`` (empty when none). Only items inside the inclusive
    ``start <= published_at <= end`` window take part in grouping.

    Fetches revalidate instead of re-downloading: a stored ``ETag`` /
    ``Last-Modified`` is sent as ``If-None-Match`` / ``If-Modified-Since`` and a
    ``304`` reuses the cached body. A fresh TTL hit still makes no request.

    Before the first network request for a feed on an origin, canonical
    ``<scheme>://<host>[:port]/robots.txt`` is checked for ``Janus`` (``*`` fallback,
    cached per instance); failures raise ``DataUnavailable``; fresh cache hits skip it.

    Per-feed failures do not abort healthy feeds. ``failures`` maps each failed
    feed's redacted display URL to its stable reason and is reset at the start of
    every ``fetch``; when every feed fails, one ``DataUnavailable`` lists those
    sorted URL/reason pairs.
    """

    name = "rss"

    def __init__(
        self,
        feeds: list[str],
        *,
        client: Optional[httpx.Client] = None,
        cache: Optional[HttpCache] = None,
        min_interval: float = 0.0,
    ) -> None:
        self.feeds = feeds
        self._client = client
        self._owns_client = client is None
        self.cache = cache
        self.min_interval = min_interval
        self._last_request = 0.0
        self._robots: dict[str, RobotFileParser] = {}
        self.failures: dict[str, str] = {}

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=30.0)
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()

    def health(self) -> dict[str, str]:
        return {
            "name": self.name,
            "status": "configured" if self.feeds else "unconfigured",
        }

    def fetch(self, entity_id: str, start: datetime, end: datetime) -> list[Observation]:
        self.failures = {}
        if not self.feeds:
            raise DataUnavailable("RSSSource requires at least one feed")
        observations: list[Observation] = []
        failed = 0
        for feed in self.feeds:
            display = str(redact(_strip_userinfo(feed)))
            try:
                text = self._get_text(feed)
            except DataUnavailable as exc:
                failed += 1
                self.failures[display] = str(redact(_strip_userinfo(str(exc))))
                continue
            try:
                root = DefusedElementTree.fromstring(text)
            except ElementTree.ParseError:
                failed += 1
                self.failures[display] = f"invalid RSS/Atom feed: {display}"
                continue
            except DefusedXmlException:
                failed += 1
                self.failures[display] = f"unsafe RSS/Atom feed: {display}"
                continue
            feed_observations: list[Observation] = []
            for item in self._items(root):
                url = _link(item)
                if not url:
                    continue
                canonical = _resolved_link(url, feed)
                if canonical is None:
                    continue
                published_at = _parse_date(
                    _child_text(item, ("pubdate", "published", "updated", "date"))
                )
                if published_at is None or not start <= published_at <= end:
                    continue
                digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                observation_id = f"rss:{entity_id}:{digest[:24]}"
                value = {
                    "title": _child_text(item, ("title",)),
                    "url": canonical,
                    "summary": _child_text(item, ("description", "summary", "content")),
                    "feed": feed,
                    "author": _child_text(item, ("author", "creator")),
                }
                observation = Observation(
                    id=observation_id,
                    entity_id=entity_id,
                    kind=ObservationKind.news,
                    source=self.name,
                    published_at=published_at,
                    observed_at=datetime.now(timezone.utc),
                    value=value,
                    confidence=0.7,
                    raw_hash=hashlib.sha256(
                        json.dumps(value, sort_keys=True).encode("utf-8")
                    ).hexdigest(),
                    raw_uri=canonical,
                )
                feed_observations.append(observation)
            observations.extend(feed_observations)
        if failed == len(self.feeds):
            details = "; ".join(
                f"{feed}: {reason}" for feed, reason in sorted(self.failures.items())
            )
            raise DataUnavailable(f"RSS feeds failed: {details}")
        return _collapse_near_duplicates(observations)

    @staticmethod
    def _items(root: ElementTree.Element) -> list[ElementTree.Element]:
        items = [element for element in root.iter() if element.tag.split("}")[-1].lower() == "item"]
        if items:
            return items
        return [
            element for element in root.iter() if element.tag.split("}")[-1].lower() == "entry"
        ]

    def _wait(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_request = time.monotonic()

    def _check_robots(self, feed: str) -> None:
        origin = _origin(feed)
        if origin is None:
            return
        robots_url = f"{origin}/robots.txt"
        display_feed = _strip_userinfo(feed)
        rules = self._robots.get(origin)
        if rules is None:
            parser = RobotFileParser()
            try:
                self._wait()
                response = self.client.get(robots_url, headers={"User-Agent": ROBOTS_USER_AGENT})
            except httpx.HTTPError as exc:
                raise DataUnavailable(
                    f"robots.txt unavailable for RSS feed {display_feed} ({robots_url}): {exc}"
                ) from exc
            if response.status_code not in (200, 404, 410):
                raise DataUnavailable(
                    f"robots.txt unavailable for RSS feed {display_feed} ({robots_url}): "
                    f"HTTP {response.status_code}"
                )
            parser.parse([] if response.status_code in (404, 410) else response.text.splitlines())
            rules = self._robots[origin] = parser
        if not _robots_allows(rules, feed):
            raise DataUnavailable(f"robots.txt disallows RSS feed {display_feed} ({robots_url})")

    def _validators(self, url: str) -> tuple[dict[str, str], Optional[str]]:
        """Headers for one revalidation, plus the cached body a 304 reuses."""

        if self.cache is None:
            return {}, None
        entry = self.cache.entry(url)
        if entry is None:
            return {}, None
        headers: dict[str, str] = {}
        if entry.etag:
            headers["If-None-Match"] = entry.etag
        if entry.last_modified:
            headers["If-Modified-Since"] = entry.last_modified
        body = entry.value if isinstance(entry.value, str) else None
        return headers, body

    def _get_text(self, url: str) -> str:
        if self.cache is not None:
            cached = self.cache.get(url)
            if cached is not None:
                return str(cached)
        self._check_robots(url)
        headers, cached_body = self._validators(url)
        last_error = ""
        for attempt in range(3):
            self._wait()
            response = self.client.get(url, headers=headers)
            if response.status_code == 304:
                if cached_body is None:
                    raise DataUnavailable(
                        f"RSS request returned 304 without a cached body: {url}"
                    )
                # The bytes are still valid; only the freshness stamp moves.
                if self.cache is not None:
                    self.cache.touch(url)
                return cached_body
            if response.status_code == 429 or 500 <= response.status_code < 600:
                last_error = f"HTTP {response.status_code}"
                time.sleep(_retry_wait(response, attempt))
                continue
            if response.status_code in (404, 410):
                if self.cache is not None:
                    self.cache.delete(url)
                raise DataUnavailable(f"RSS request failed: HTTP {response.status_code}")
            if response.status_code >= 400:
                raise DataUnavailable(f"RSS request failed: HTTP {response.status_code}")
            text = response.text
            if self.cache is not None:
                self.cache.set(
                    url,
                    text,
                    etag=response.headers.get("etag"),
                    last_modified=response.headers.get("last-modified"),
                    cache_control=response.headers.get("cache-control"),
                )
            return text
        raise DataUnavailable(f"RSS request failed after retries: {last_error}")
