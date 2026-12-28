from __future__ import annotations
from datetime import datetime, timezone
import httpx
import pytest
from janus.data.base import DataUnavailable
from janus.data.cache import HttpCache
from janus.data.rss import RSSSource
FEED_URL, ROBOTS_URL = "https://example.com/rss", "https://example.com/robots.txt"
START, END = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 3, tzinfo=timezone.utc)
RSS = '<?xml version="1.0"?><rss version="2.0"><channel><item><title>ACME wins</title><link>https://example.com/a</link><pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate></item></channel></rss>'
def _fetch(source: RSSSource):
    return source.fetch("ACME", START, END)
def _source(handler, feeds=None, cache=None) -> RSSSource:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return RSSSource(list(feeds or [FEED_URL]), client=client, cache=cache)
def _handler(calls, robots_body, *, status=200):
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(status, text=robots_body)
        return httpx.Response(200, text=RSS)
    return handle
def test_allowed_feed_is_fetched_after_robots_with_janus_agent() -> None:
    cases = [
        ("User-agent: *\nDisallow: /\n\nUser-agent: Janus\nAllow: /\n", FEED_URL),
        ("User-agent: Janus\nDisallow: /news\nAllow: /news/public\n", "https://example.com/news/public/feed"),
    ]
    for body, feed in cases:
        calls: list[httpx.Request] = []
        rows = _fetch(_source(_handler(calls, body), feeds=[feed]))
        assert [row.value["url"] for row in rows] == ["https://example.com/a"]
        assert [str(call.url) for call in calls] == [ROBOTS_URL, feed]
        assert "Janus" in calls[0].headers["user-agent"]
def test_disallowed_feed_is_refused_before_get_and_not_cached(tmp_path) -> None:
    bodies = [
        "User-agent: *\nDisallow: /rss\n",
        "User-agent: *\nAllow: /\n\nUser-agent: Janus\nDisallow: /rss\n",
        "User-agent: Janus\nDisallow: /rss\nAllow: /rss/public\n",
    ]
    for body in bodies:
        calls: list[httpx.Request] = []
        cache = HttpCache(tmp_path / "cache")
        with pytest.raises(DataUnavailable) as error:
            _fetch(_source(_handler(calls, body), cache=cache))
        assert FEED_URL in str(error.value) and ROBOTS_URL in str(error.value)
        assert [str(call.url) for call in calls] == [ROBOTS_URL] and cache.entry(FEED_URL) is None
def test_missing_or_unparseable_robots_allows_feed() -> None:
    for status in (404, 410):
        calls: list[httpx.Request] = []
        rows = _fetch(_source(_handler(calls, "", status=status)))
        assert [row.value["url"] for row in rows] == ["https://example.com/a"]
        assert [str(call.url) for call in calls] == [ROBOTS_URL, FEED_URL]
    for body in ("", "garbage without colon\n\x00\x01\nUser-agent: *\nDisallow: /private\n"):
        calls = []
        assert [row.value["url"] for row in _fetch(_source(_handler(calls, body)))] == ["https://example.com/a"]
def test_unevaluable_robots_fails_closed_without_fetching_feed() -> None:
    for status in (429, 500, 503, 403, 301, 204):
        calls: list[httpx.Request] = []
        with pytest.raises(DataUnavailable) as error:
            _fetch(_source(_handler(calls, "", status=status)))
        assert FEED_URL in str(error.value) and ROBOTS_URL in str(error.value)
        assert [str(call.url) for call in calls] == [ROBOTS_URL]
    calls = []
    def fail(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ConnectError("boom", request=request)
    with pytest.raises(DataUnavailable, match="robots.txt unavailable"):
        _fetch(_source(fail))
    assert [str(call.url) for call in calls] == [ROBOTS_URL]
def test_robots_rules_cache_per_origin_per_instance_and_keep_port() -> None:
    calls: list[httpx.Request] = []
    source = _source(_handler(calls, "User-agent: *\nDisallow: /private\n"),
                     feeds=["https://example.com/a", "https://example.com/b"])
    _fetch(source)
    _fetch(source)
    assert [str(c.url) for c in calls if c.url.path == "/robots.txt"] == [ROBOTS_URL] and len(calls) == 5
    _fetch(_source(_handler(calls, ""), feeds=["https://example.com:8443/rss"]))
    assert str(calls[-2].url) == "https://example.com:8443/robots.txt"
    assert str(calls[-1].url) == "https://example.com:8443/rss"
def test_fresh_cache_hit_skips_robots_with_new_instance(tmp_path) -> None:
    cache_dir = tmp_path / "cache"
    calls: list[httpx.Request] = []
    _fetch(_source(_handler(calls, ""), cache=HttpCache(cache_dir)))
    calls.clear()
    rows = _fetch(_source(_handler(calls, "", status=503), cache=HttpCache(cache_dir)))
    assert [row.value["url"] for row in rows] == ["https://example.com/a"] and calls == []
def test_origin_normalizes_userinfo_and_default_port() -> None:
    calls: list[httpx.Request] = []
    _fetch(_source(_handler(calls, ""), feeds=["https://alice:pw@example.com/a",
                                              "https://bob:pw@example.com:443/b"]))
    robots = [c for c in calls if c.url.path == "/robots.txt"]
    assert [str(c.url) for c in robots] == [ROBOTS_URL] and "authorization" not in robots[0].headers
    calls.clear()
    with pytest.raises(DataUnavailable) as error:
        _fetch(_source(_handler(calls, "", status=500), feeds=["https://alice:s3cret@example.com/rss"]))
    assert "s3cret" not in str(error.value) and "https://example.com/rss" in str(error.value) and ROBOTS_URL in str(error.value)
