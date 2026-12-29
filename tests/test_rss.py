from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import httpx
import pytest

from janus.data.rss import RSSSource, canonical_url, url_equivalence_key
from janus.data.scheduler import IngestionScheduler
from janus.memory.store import JanusStore

RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title>ACME wins a contract</title>
    <link>https://example.com/a#section</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
    <description>ACME wins</description>
  </item>
  <item>
    <title>ACME wins a contract (duplicate)</title>
    <link>https://example.com/a</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Old story</title>
    <link>https://example.com/old</link>
    <pubDate>Thu, 01 Jan 2025 12:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""

ATOM = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>ACME atom</title>
    <link href="https://example.com/atom"/>
    <updated>2026-01-02T12:00:00Z</updated>
    <summary>Atom summary</summary>
  </entry>
</feed>
"""


RDF = """<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns="http://purl.org/rss/1.0/"
         xmlns:dc="http://purl.org/dc/elements/1.1/">
  <item rdf:about="https://example.com/rdf">
    <title>ACME rdf</title>
    <link>https://example.com/rdf</link>
    <dc:date>2026-01-02T12:00:00Z</dc:date>
  </item>
</rdf:RDF>
"""


def _handler(request: httpx.Request) -> httpx.Response:
    if str(request.url).endswith("/atom"):
        return httpx.Response(200, text=ATOM)
    if str(request.url).endswith("/rdf"):
        return httpx.Response(200, text=RDF)
    return httpx.Response(200, text=RSS)


def test_rss_and_atom_dedup_by_canonical_url() -> None:
    source = RSSSource(
        ["https://example.com/rss", "https://example.com/atom"],
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
    )
    rows = source.fetch(
        "ACME",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 3, tzinfo=timezone.utc),
    )

    assert len(rows) == 2
    urls = {row.value["url"] for row in rows}
    assert urls == {"https://example.com/a", "https://example.com/atom"}
    assert all(row.value["title"] for row in rows)


def test_canonical_url_strips_fragment_and_normalizes_host() -> None:
    assert canonical_url("HTTPS://Example.COM/a#frag") == "https://example.com/a"


def test_shared_feed_keeps_entities_separate() -> None:
    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
    )
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 3, tzinfo=timezone.utc)
    acme = source.fetch("ACME", start, end)
    beta = source.fetch("BETA", start, end)

    assert acme[0].id != beta[0].id
    assert acme[0].id.startswith("rss:ACME:")
    assert beta[0].id.startswith("rss:BETA:")

    store = JanusStore(":memory:")
    IngestionScheduler(store).run(source, ["ACME", "BETA"], start, end)
    assert store.get_observation(acme[0].id) is not None
    assert store.get_observation(beta[0].id) is not None


def test_rss_1_0_rdf_is_supported() -> None:
    source = RSSSource(
        ["https://example.com/rdf"],
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
    )
    rows = source.fetch(
        "ACME",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 3, tzinfo=timezone.utc),
    )
    assert [row.value["url"] for row in rows] == ["https://example.com/rdf"]
    assert rows[0].published_at == datetime(2026, 1, 2, 12, tzinfo=timezone.utc)


def _no_robots(handler):
    return lambda request: httpx.Response(404) if request.url.path == "/robots.txt" else handler(request)


def _conditional_handler(calls: list[httpx.Request], *, etag='"v1"', last_modified="Fri, 02 Jan 2026 12:00:00 GMT"):
    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.headers.get("if-none-match") == etag:
            return httpx.Response(304, headers={"ETag": etag})
        return httpx.Response(
            200,
            text=RSS,
            headers={"ETag": etag, "Last-Modified": last_modified},
        )

    return handler


def _fetch(source: RSSSource):
    return source.fetch(
        "ACME",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 3, tzinfo=timezone.utc),
    )


def test_conditional_get_sends_validators_and_reuses_a_304(tmp_path) -> None:
    from janus.data.cache import HttpCache

    calls: list[httpx.Request] = []
    handler = _conditional_handler(calls)
    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        cache=HttpCache(tmp_path / "cache", ttl_seconds=0),
    )

    first = _fetch(source)
    assert len(calls) == 1
    assert "if-none-match" not in calls[0].headers
    assert first

    second = _fetch(source)
    assert len(calls) == 2
    assert calls[1].headers["if-none-match"] == '"v1"'
    assert calls[1].headers["if-modified-since"] == "Fri, 02 Jan 2026 12:00:00 GMT"
    # The 304 carries an empty body; the cached bytes still parse to the same rows.
    assert [(row.id, row.value) for row in second] == [(row.id, row.value) for row in first]


def test_cache_control_no_cache_revalidates_after_a_304(tmp_path) -> None:
    from janus.data.cache import HttpCache

    calls: list[httpx.Request] = []

    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(200, text=RSS, headers={"ETag": '"v1"', "Cache-Control": "no-cache"})

    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        cache=HttpCache(tmp_path / "cache", ttl_seconds=86400),
    )

    first = _fetch(source)
    second = _fetch(source)
    third = _fetch(source)
    assert len(calls) == 3
    assert calls[1].headers["if-none-match"] == '"v1"'
    assert calls[2].headers["if-none-match"] == '"v1"'
    assert [(row.id, row.value) for row in second] == [(row.id, row.value) for row in first]
    assert [(row.id, row.value) for row in third] == [(row.id, row.value) for row in first]


def test_huge_cache_control_max_age_does_not_crash_a_cached_fetch(tmp_path) -> None:
    from janus.data.cache import HttpCache

    huge = "9" * 4301
    calls: list[httpx.Request] = []

    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            text=RSS,
            headers={"ETag": '"v1"', "Cache-Control": f"max-age={huge}"},
        )

    cache = HttpCache(tmp_path / "cache", ttl_seconds=86400)
    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        cache=cache,
    )

    assert _fetch(source)
    entry = cache.entry("https://example.com/rss")
    assert entry is not None and entry.max_age is None
    assert cache.get("https://example.com/rss") == RSS


def test_fresh_cache_hit_makes_no_request(tmp_path) -> None:
    from janus.data.cache import HttpCache

    calls: list[httpx.Request] = []
    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(_conditional_handler(calls))),
        cache=HttpCache(tmp_path / "cache", ttl_seconds=86400),
    )

    assert _fetch(source)
    assert _fetch(source)
    assert len(calls) == 1


def test_404_drops_the_cached_entry(tmp_path) -> None:
    import pytest

    from janus.data.base import DataUnavailable
    from janus.data.cache import HttpCache

    calls: list[httpx.Request] = []

    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, text=RSS, headers={"ETag": '"v1"'})
        return httpx.Response(404)

    cache = HttpCache(tmp_path / "cache", ttl_seconds=0)
    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        cache=cache,
    )

    assert _fetch(source)
    with pytest.raises(DataUnavailable, match="HTTP 404"):
        _fetch(source)
    assert cache.entry("https://example.com/rss") is None


def test_unsolicited_304_without_a_cached_body_is_explicit() -> None:
    import pytest

    from janus.data.base import DataUnavailable

    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(_no_robots(lambda request: httpx.Response(304)))),
    )
    with pytest.raises(DataUnavailable, match="304 without a cached body"):
        _fetch(source)


def test_an_entity_expansion_feed_is_refused_before_it_is_parsed() -> None:
    import pytest

    from janus.data.base import DataUnavailable

    bomb = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
        "<rss><channel><item><title>&lol2;</title></item></channel></rss>"
    )
    source = RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=bomb))
        ),
    )
    with pytest.raises(DataUnavailable, match="unsafe RSS/Atom feed"):
        _fetch(source)


def _retry_handler(
    status: int,
    headers: dict[str, str] | list[tuple[bytes, bytes]],
    calls: list[httpx.Request],
    *,
    succeed_on: int = 2,
):
    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) >= succeed_on:
            return httpx.Response(200, text=RSS)
        return httpx.Response(status, headers=headers)

    return handler


class _Clock:
    """Stands in for `time` inside the RSS module: records, never sleeps."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


def _delays_for(status: int, retry_after: str | None, monkeypatch) -> list[float]:
    import janus.data.rss as rss_module

    clock = _Clock()
    monkeypatch.setattr(rss_module, "time", clock)
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    calls: list[httpx.Request] = []
    source = rss_module.RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(_retry_handler(status, headers, calls))),
    )
    assert _fetch(source)
    return clock.delays


def _delays_for_raw_header(
    status: int,
    raw_headers: list[tuple[bytes, bytes]],
    monkeypatch,
) -> list[float]:
    """As ``_delays_for``, but the headers are wire bytes rather than ``str``."""

    import janus.data.rss as rss_module

    clock = _Clock()
    monkeypatch.setattr(rss_module, "time", clock)
    calls: list[httpx.Request] = []
    source = rss_module.RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(_retry_handler(status, raw_headers, calls))),
    )
    assert _fetch(source)
    return clock.delays


def test_retry_after_seconds_is_honoured_on_429_and_503(monkeypatch) -> None:
    """AC9: the server's delta-seconds wins over exponential backoff."""

    assert _delays_for(429, "7", monkeypatch) == [7.0]
    assert _delays_for(503, "2", monkeypatch) == [2.0]


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        (None, 0.5),          # missing
        ("abc", 0.5),         # not delta-seconds
        ("-3", 0.5),          # negative
        ("86400", 0.5),       # over the cap: a hostile value must not stall the CLI
        ("61", 0.5),          # one second over the cap
        ("Fri, 02 Jan 2026 12:00:00 GMT", 0.5),  # HTTP-date: treated as missing
        ("60", 60.0),         # the cap itself is allowed
    ],
)
def test_unusable_retry_after_falls_back_to_exponential_backoff(
    monkeypatch, retry_after, expected
) -> None:
    """AC9/AC10: bad shapes fall back; HTTP-date is 'missing', not parsed."""

    assert _delays_for(429, retry_after, monkeypatch) == [expected]


@pytest.mark.parametrize("raw", [b"\xb2", b"\xc2\xb2", b"\xd9\xa1\xd9\xa2"])
def test_non_ascii_retry_after_is_missing_and_never_crashes(monkeypatch, raw) -> None:
    """A header that decodes to a Unicode digit is 'missing', not a ValueError.

    ``str.isdigit()`` is true for characters ``int()`` refuses (``²``), and it is
    also true for non-ASCII digits ``int()`` accepts (``١٢``); both must fall
    back to the local backoff. The header is built from wire bytes because
    ``headers={"Retry-After": "²"}`` cannot be encoded.
    """

    assert _delays_for_raw_header(429, [(b"Retry-After", raw)], monkeypatch) == [0.5]


def test_non_ascii_retry_after_still_ends_as_data_unavailable(monkeypatch) -> None:
    """The typed-failure contract survives an untrusted header on every attempt."""

    import janus.data.rss as rss_module
    from janus.data.base import DataUnavailable

    clock = _Clock()
    monkeypatch.setattr(rss_module, "time", clock)

    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers=[(b"Retry-After", b"\xb2")])

    source = rss_module.RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(DataUnavailable, match="after retries"):
        _fetch(source)
    assert clock.delays == [0.5, 1.0, 2.0]


def test_retry_after_does_not_add_attempts(monkeypatch) -> None:
    """AC9: honouring the delay does not extend the existing three-attempt cap."""

    import janus.data.rss as rss_module
    from janus.data.base import DataUnavailable

    clock = _Clock()
    monkeypatch.setattr(rss_module, "time", clock)

    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "1"})

    source = rss_module.RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(DataUnavailable, match="after retries"):
        _fetch(source)
    assert clock.delays == [1.0, 1.0, 1.0]


def test_thousands_of_retry_after_digits_fall_back_instead_of_crashing(monkeypatch) -> None:
    """#477: a header longer than CPython's int() cap must stay 'missing'.

    ``int(str)`` raises ValueError above 4300 digits, so an unbounded parse once
    escaped the retry ladder on the first attempt. The length bound keeps the
    parse total and the documented 0.5/1.0/2.0 ladder runs.
    """

    import janus.data.rss as rss_module
    from janus.data.base import DataUnavailable

    clock = _Clock()
    monkeypatch.setattr(rss_module, "time", clock)

    @_no_robots
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "1" * 4301})

    source = rss_module.RSSSource(
        ["https://example.com/rss"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(DataUnavailable, match="after retries"):
        _fetch(source)
    assert clock.delays == [0.5, 1.0, 2.0]


def test_retry_after_length_bound_is_pinned() -> None:
    """#477: the bound is explicit, documented, and tolerates zero padding."""

    import janus.data.rss as rss_module

    def header(value: str) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": value})

    assert rss_module._retry_after_seconds(header("1" * 4301)) is None
    assert rss_module._retry_after_seconds(header("1" * 4300)) is None
    assert rss_module._retry_after_seconds(header("00000007")) == 7.0
    assert rss_module._retry_after_seconds(header("00000000")) == 0.0
    # Nine digits is one past the bound: missing, not a ValueError.
    assert rss_module._retry_after_seconds(header("000000007")) is None


WINDOW_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 1, 7, tzinfo=timezone.utc)


def _rss_item(title: str | None, link: str, published: str) -> str:
    title_xml = "" if title is None else f"<title>{escape(title)}</title>"
    return f"<item>{title_xml}<link>{escape(link)}</link><pubDate>{published}</pubDate></item>"


def _rss_feed(*items: str) -> str:
    return '<?xml version="1.0"?><rss version="2.0"><channel>' + "".join(items) + "</channel></rss>"


def _response_client(responses: dict[str, str]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(
        _no_robots(lambda r: httpx.Response(200, text=responses[str(r.url)]))))


def _feed_source(responses: dict[str, str]) -> RSSSource:
    return RSSSource(list(responses), client=_response_client(responses))


def _window_fetch(source, start=WINDOW_START, end=WINDOW_END):
    return source.fetch("ACME", start, end)


def test_near_duplicate_urls_fold_and_record_folded_items_in_anchor() -> None:
    import json

    feed_a = "https://alpha.example/rss"
    feed_b = "https://beta.example/rss"
    anchor_url = "https://www.example.com/news/story/?utm_source=alpha#frag"
    anchor_canonical = "https://www.example.com/news/story/?utm_source=alpha"
    responses = {
        feed_a: _rss_feed(_rss_item("Story one", anchor_url, "2026-01-02T12:00:00Z")),
        feed_b: _rss_feed(
            _rss_item("Story one (copy)", "http://example.com/news/story?fbclid=1", "2026-01-02T12:05:00Z"),
            _rss_item("Story one (copy 2)", "https://example.com:443/news/story/?gclid=2", "2026-01-02T12:10:00Z"),
            _rss_item("Other story", "https://example.com/news/story?id=2", "2026-01-02T12:15:00Z"),
            _rss_item("Story one (copy 3)", "http://www.example.com:80/news/story?mc_cid=3&mc_eid=4&ref=home", "2026-01-02T12:20:00Z"),
        ),
    }
    rows = _window_fetch(_feed_source(responses), end=datetime(2026, 1, 3, tzinfo=timezone.utc))
    assert [row.value["url"] for row in rows] == [anchor_canonical, "https://example.com/news/story?id=2"]
    anchor = rows[0]
    assert anchor.id == "rss:ACME:" + hashlib.sha256(anchor_canonical.encode()).hexdigest()[:24]
    own_value = {"title": "Story one", "url": anchor_canonical, "summary": "", "feed": feed_a, "author": ""}
    assert anchor.raw_hash == hashlib.sha256(json.dumps(own_value, sort_keys=True).encode()).hexdigest()
    assert anchor.value["syndicated_from"] == [
        {"feed": feed_b, "url": "http://example.com/news/story?fbclid=1"},
        {"feed": feed_b, "url": "http://www.example.com:80/news/story?mc_cid=3&mc_eid=4&ref=home"},
        {"feed": feed_b, "url": "https://example.com:443/news/story/?gclid=2"},
    ]
    assert rows[1].value["syndicated_from"] == []


@pytest.mark.parametrize(
    ("offsets", "expected_rows"),
    [([0, 23], 1), ([0, 24], 1), ([0, 25], 2), ([0, 12, 25], 2), ([0, 23, 46, 69], 3)],
)
def test_near_duplicate_headlines_fold_within_24_hours_of_first_anchor(offsets, expected_rows) -> None:
    feed_a = "https://alpha.example/rss"
    feed_b = "https://beta.example/rss"
    base = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)

    def stamp(hours: int) -> str:
        return (base + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    first = _rss_item("ACME wins a contract", "https://alpha.example/story", stamp(0))
    later = [
        _rss_item("  acme wins: a contract?! - Beta  ", f"https://beta.example/p/{i + 1}", stamp(hours))
        for i, hours in enumerate(offsets[1:])
    ]
    responses = {feed_a: _rss_feed(first)}
    if later:
        responses[feed_b] = _rss_feed(*later)
    rows = _window_fetch(_feed_source(responses))
    assert len(rows) == expected_rows
    assert rows[0].value["url"] == "https://alpha.example/story"
    assert sum(len(row.value["syndicated_from"]) for row in rows) == len(offsets) - expected_rows
    if offsets[1] <= 24:
        assert rows[0].value["syndicated_from"][0] == {"feed": feed_b, "url": "https://beta.example/p/1"}


def test_empty_missing_titles_meaningful_queries_and_meaningful_tails_stay_separate() -> None:
    feed = "https://market.example/rss"
    responses = {
        feed: _rss_feed(
            _rss_item("Company - down 5%", "https://alpha.example/down", "2026-01-02T12:00:00Z"),
            _rss_item("Company - up 5%", "https://beta.example/up", "2026-01-02T12:01:00Z"),
            _rss_item("", "https://alpha.example/empty", "2026-01-02T12:02:00Z"),
            _rss_item(None, "https://alpha.example/missing", "2026-01-02T12:03:00Z"),
            _rss_item("Ticket one", "https://alpha.example/t?id=1", "2026-01-02T12:04:00Z"),
            _rss_item("Ticket two", "https://alpha.example/t?id=2", "2026-01-02T12:05:00Z"),
            _rss_item("Acme earnings - Market reaction", "https://market.example/reaction", "2026-01-02T12:06:00Z"),
            _rss_item("Acme earnings - Market selloff", "https://market.example/selloff", "2026-01-02T12:07:00Z"),
            _rss_item("Broken link", "http://[bad", "2026-01-02T12:08:00Z"),
        )
    }
    rows = _window_fetch(_feed_source(responses))
    assert len(rows) == 8
    assert all(row.value["syndicated_from"] == [] for row in rows)
    assert {row.value["url"] for row in rows} == {
        "https://alpha.example/down", "https://beta.example/up", "https://alpha.example/empty",
        "https://alpha.example/missing", "https://alpha.example/t?id=1", "https://alpha.example/t?id=2",
        "https://market.example/reaction", "https://market.example/selloff",
    }


def test_proxy_feed_outlet_comes_from_item_url_host() -> None:
    alpha = "https://alpha.example/rss"
    proxy = "https://feeds.feedburner.com/BetaWire/rss"
    responses = {
        alpha: _rss_feed(_rss_item("Acme wins contract", "https://alpha.example/w", "2026-01-02T12:00:00Z")),
        proxy: _rss_feed(_rss_item("Acme wins contract - Beta", "https://beta.example/p", "2026-01-02T12:05:00Z")),
    }
    rows = _window_fetch(_feed_source(responses))
    assert [row.value["url"] for row in rows] == ["https://alpha.example/w"]
    assert rows[0].value["syndicated_from"] == [{"feed": proxy, "url": "https://beta.example/p"}]


def test_out_of_window_duplicates_are_ignored_before_grouping() -> None:
    feed = "https://alpha.example/rss"
    responses = {feed: _rss_feed(
        _rss_item("Breaking story", "https://alpha.example/s", "2026-01-01T23:00:00Z"),
        _rss_item("Breaking story", "https://alpha.example/s", "2026-01-02T01:00:00Z"),
        _rss_item("Breaking story", "https://alpha.example/s", "2026-01-03T01:00:00Z"),
    )}
    rows = _window_fetch(
        _feed_source(responses), datetime(2026, 1, 2, tzinfo=timezone.utc), datetime(2026, 1, 3, tzinfo=timezone.utc)
    )
    assert len(rows) == 1
    assert rows[0].published_at == datetime(2026, 1, 2, 1, tzinfo=timezone.utc)
    assert rows[0].value["syndicated_from"] == []


def test_anchor_is_earliest_time_then_id_and_fetches_are_deterministic() -> None:
    feed_a = "https://alpha.example/rss"
    feed_b = "https://beta.example/rss"
    story = "Same story across two outlets"
    responses = {
        feed_a: _rss_feed(_rss_item(story, "https://alpha.example/p", "2026-01-02T12:00:00Z")),
        feed_b: _rss_feed(_rss_item(story, "https://beta.example/p", "2026-01-02T12:00:00Z")),
    }
    forward = _feed_source(responses)
    reverse = RSSSource(
        [feed_b, feed_a],
        client=_response_client(responses),
    )
    first = _window_fetch(forward)
    second = _window_fetch(forward)
    backwards = _window_fetch(reverse)
    expected_id = min(
        "rss:ACME:" + hashlib.sha256(canonical_url(url).encode()).hexdigest()[:24]
        for url in ("https://alpha.example/p", "https://beta.example/p")
    )
    assert [row.id for row in first] == [expected_id]
    assert [(row.id, row.published_at, row.value, row.raw_hash) for row in first] == [
        (row.id, row.published_at, row.value, row.raw_hash) for row in second
    ]
    assert [(row.id, row.value) for row in backwards] == [(row.id, row.value) for row in first]


def test_equal_id_and_time_anchor_tie_breaks_on_feed_not_feed_order() -> None:
    alpha = "https://alpha.example/rss"
    beta = "https://beta.example/rss"
    item = _rss_item("Exact duplicate", "https://alpha.example/p", "2026-01-02T12:00:00Z")
    responses = {alpha: _rss_feed(item), beta: _rss_feed(item)}
    forward = _window_fetch(_feed_source(responses))
    reverse = _window_fetch(
        RSSSource(
            [beta, alpha],
            client=_response_client(responses),
        )
    )
    assert [row.value for row in forward] == [row.value for row in reverse]
    assert forward[0].value["feed"] == alpha
    assert forward[0].value["syndicated_from"] == [{"feed": beta, "url": "https://alpha.example/p"}]


def test_url_key_keeps_userinfo_distinct() -> None:
    assert url_equivalence_key("https://alice@example.com/x") != url_equivalence_key(
        "https://bob@example.com/x"
    )


def _atom_entry(title: str, links: str, updated: str) -> str:
    return f"<entry><title>{escape(title)}</title>{links}<updated>{updated}</updated></entry>"


def _atom_feed(*entries: str) -> str:
    return '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">' + "".join(entries) + "</feed>"


def test_atom_link_prefers_alternate_and_falls_back_to_first_href() -> None:
    feed = "https://feeds.example.com/news/atom.xml"
    responses = {feed: _atom_feed(
        _atom_entry("Alternate after non-alt rels",
            '<link rel="self" href="https://example.com/s1-self"/>'
            '<link rel="enclosure" href="https://example.com/s1-enc"/>'
            '<link rel="related" href="https://example.com/s1-rel"/>'
            '<link rel="via" href="https://example.com/s1-via"/>'
            '<link rel="alternate" href="https://example.com/story-1"/>', "2026-01-02T12:00:00Z"),
        _atom_entry("Alternate before no-rel",
            '<link rel="alternate" href="https://example.com/s2-alt"/><link href="https://example.com/s2-norel"/>',
            "2026-01-02T12:01:00Z"),
        _atom_entry("No-rel before alternate",
            '<link href="https://example.com/s3"/><link rel="alternate" href="https://example.com/s3-alt"/>',
            "2026-01-02T12:02:00Z"),
        _atom_entry("No alternate uses first href",
            '<link rel="self" href="https://example.com/s4-self"/><link rel="enclosure" href="https://example.com/s4-enc"/>',
            "2026-01-02T12:03:00Z"),
    )}
    rows = _window_fetch(_feed_source(responses))
    assert [row.value["url"] for row in rows] == [
        "https://example.com/story-1", "https://example.com/s2-alt",
        "https://example.com/s3", "https://example.com/s4-self",
    ]


def test_relative_links_resolve_against_each_feed_url() -> None:
    atom = "https://feeds.example.com/news/atom.xml"
    rss = "https://example.com/rss"
    responses = {
        atom: _atom_feed(
            _atom_entry("Atom parent", '<link rel="alternate" href="../stories/1"/>', "2026-01-02T12:00:00Z"),
            _atom_entry("Atom root", '<link href="/news/2"/>', "2026-01-02T12:01:00Z"),
        ),
        rss: _rss_feed(
            _rss_item("RSS root", "/a", "2026-01-02T12:02:00Z"),
            _rss_item("RSS sibling", "b", "2026-01-02T12:03:00Z"),
        ),
    }
    rows = _window_fetch(_feed_source(responses))
    assert {row.value["title"]: row.value["url"] for row in rows} == {
        "Atom parent": "https://feeds.example.com/stories/1",
        "Atom root": "https://feeds.example.com/news/2",
        "RSS root": "https://example.com/a",
        "RSS sibling": "https://example.com/b",
    }
    for row in rows:
        assert row.raw_uri == row.value["url"]
        assert row.id == "rss:ACME:" + hashlib.sha256(row.value["url"].encode()).hexdigest()[:24]


@pytest.mark.parametrize("link", [
    "javascript:alert(1)", "data:text/html,hi", "file:///etc/passwd", "ftp://example.com/a",
    "http://", "https://", "http:///no-host", "http://[bad", "http://exa mple.com/x",
    "not a url", "", "   ",
])
def test_refused_and_malformed_links_are_skipped_while_siblings_return(link: str) -> None:
    feed = "https://example.com/rss"
    responses = {feed: _rss_feed(
        _rss_item("Refused", link, "2026-01-02T12:00:00Z"),
        _rss_item("Sibling", "/ok", "2026-01-02T12:01:00Z"),
    )}
    rows = _window_fetch(_feed_source(responses))
    assert [row.value["url"] for row in rows] == ["https://example.com/ok"]


def test_missing_link_is_skipped_without_raising() -> None:
    feed = "https://example.com/rss"
    responses = {feed: _rss_feed(
        "<item><title>Missing</title><pubDate>2026-01-02T12:00:00Z</pubDate></item>",
        _rss_item("Sibling", "/ok", "2026-01-02T12:01:00Z"),
    )}
    rows = _window_fetch(_feed_source(responses))
    assert [row.value["url"] for row in rows] == ["https://example.com/ok"]


def test_resolved_links_drive_id_raw_uri_and_exact_dedup() -> None:
    feed = "https://example.com/rss"
    canonical = "https://example.com/news/1"
    responses = {feed: _rss_feed(
        _rss_item("Relative story", "/news/1#section", "2026-01-02T12:00:00Z"),
        _rss_item("Absolute duplicate", canonical, "2026-01-02T12:05:00Z"),
    )}
    rows = _window_fetch(_feed_source(responses))
    assert len(rows) == 1
    assert rows[0].value["url"] == canonical
    assert rows[0].raw_uri == canonical
    assert rows[0].id == "rss:ACME:" + hashlib.sha256(canonical.encode()).hexdigest()[:24]
    assert rows[0].value["syndicated_from"] == [{"feed": feed, "url": canonical}]

def _fetch_xml(xml: str):
    source = RSSSource(
        ["https://example.com/feed"],
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, text=xml)
            )
        ),
    )
    return source.fetch(
        "ACME",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 3, tzinfo=timezone.utc),
    )


def test_atom_xhtml_content_collects_descendant_text() -> None:
    atom = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>ACME <b>bold</b> title</title>
    <link href="https://example.com/atom-xhtml"/>
    <updated>2026-01-02T12:00:00Z</updated>
    <author>ACME <b>News</b></author>
    <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">Hello <b>world</b></div></content>
  </entry>
</feed>
"""
    rows = _fetch_xml(atom)

    assert len(rows) == 1
    assert rows[0].value["title"] == "ACME bold title"
    assert rows[0].value["summary"] == "Hello world"
    assert rows[0].value["author"] == "ACME News"


def test_rss_nested_description_no_longer_truncates() -> None:
    rss = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title>Nested description</title>
    <link>https://example.com/nested</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
    <description><p>ACME</p><p>wins</p></description>
  </item>
</channel></rss>
"""
    rows = _fetch_xml(rss)

    assert rows[0].value["summary"] == "ACME wins"


def test_cdata_and_escaped_html_stay_literal() -> None:
    rss = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title>CDATA</title>
    <link>https://example.com/cdata</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
    <description><![CDATA[<p>ACME</p>]]></description>
  </item>
  <item>
    <title>Escaped</title>
    <link>https://example.com/escaped</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
    <description>&lt;p&gt;ACME &lt;b&gt;wins&lt;/b&gt;&lt;/p&gt;</description>
  </item>
</channel></rss>
"""
    rows = _fetch_xml(rss)
    by_url = {row.value["url"]: row.value for row in rows}

    assert by_url["https://example.com/cdata"]["summary"] == "<p>ACME</p>"
    assert by_url["https://example.com/escaped"]["summary"] == "<p>ACME <b>wins</b></p>"


def test_empty_and_missing_text_fields_yield_empty_strings() -> None:
    rss = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title/>
    <link>https://example.com/empty</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
    <description><p/><b> </b></description>
  </item>
  <item>
    <title>   </title>
    <link>https://example.com/blank</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""
    rows = _fetch_xml(rss)
    by_url = {row.value["url"]: row.value for row in rows}

    for url in ("https://example.com/empty", "https://example.com/blank"):
        assert by_url[url]["title"] == ""
        assert by_url[url]["summary"] == ""
        assert by_url[url]["author"] == ""


def test_empty_titles_still_dedup_by_canonical_url() -> None:
    rss = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title/>
    <link>https://example.com/same</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
  </item>
  <item>
    <title/>
    <link>https://example.com/same#fragment</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""
    rows = _fetch_xml(rss)

    assert len(rows) == 1
    assert rows[0].value["title"] == ""


def test_whitespace_runs_and_newlines_collapse_to_one_space() -> None:
    rss = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title>  ACME \n\t  wins  </title>
    <link>https://example.com/space</link>
    <pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate>
    <description>line1\n\tline2</description>
  </item>
</channel></rss>
"""
    rows = _fetch_xml(rss)

    assert rows[0].value["title"] == "ACME wins"
    assert rows[0].value["summary"] == "line1 line2"
