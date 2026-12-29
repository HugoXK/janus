from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from janus.data.base import DataUnavailable
from janus.data.rss import RSSSource
from janus.data.scheduler import IngestionScheduler
from janus.memory.store import JanusStore

RSS = (
    '<?xml version="1.0"?><rss version="2.0"><channel><item><title>Fresh story</title>'
    "<link>https://example.com/story</link>"
    "<pubDate>Fri, 02 Jan 2026 12:00:00 GMT</pubDate></item></channel></rss>"
)

BAD = "https://user:pass@example.com/bad?token=secret-token"
USERNAME_ONLY = "https://only-credential@example.com/bad?token=secret-token"
REDACTED_BAD = "https://example.com/bad?token=***"

WINDOW = (datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 3, tzinfo=timezone.utc))


def _fetch(source: RSSSource, entity: str = "ACME"):
    return source.fetch(entity, *WINDOW)


def _handler(bad_response):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/bad":
            return bad_response
        return httpx.Response(200, text=RSS)

    return handler


def _source(handler, feeds=None) -> RSSSource:
    return RSSSource(
        feeds or [BAD, "https://example.com/good"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_partial_failures_keep_healthy_items_and_redact(monkeypatch) -> None:
    """404, invalid XML, unsafe XML, and exhausted retries stay per feed."""

    import janus.data.rss as rss_module

    monkeypatch.setattr(rss_module.time, "sleep", lambda _: None)
    bomb = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
        "<rss><channel><item><title>&lol2;</title></item></channel></rss>"
    )
    cases = [
        (httpx.Response(404), "HTTP 404"),
        (httpx.Response(200, text="<not-xml>"), "invalid RSS/Atom feed"),
        (httpx.Response(200, text=bomb), "unsafe RSS/Atom feed"),
        (httpx.Response(503), "after retries"),
    ]
    expected_key = REDACTED_BAD
    for response, reason in cases:
        source = _source(_handler(response))
        rows = _fetch(source)

        assert [row.value["url"] for row in rows] == ["https://example.com/story"]
        assert list(source.failures) == [expected_key]
        assert reason in source.failures[expected_key]
        assert "user:pass" not in expected_key
        assert "user:pass" not in source.failures[expected_key] and "secret-token" not in source.failures[expected_key]


def test_username_only_userinfo_is_stripped_from_failures_and_all_fail_message() -> None:
    expected = "https://example.com/bad?token=***"
    cases = [
        (httpx.Response(404), "RSS request failed: HTTP 404"),
        (httpx.Response(200, text="<not-xml>"), f"invalid RSS/Atom feed: {expected}"),
    ]
    for response, reason in cases:
        source = _source(_handler(response), [USERNAME_ONLY])

        with pytest.raises(DataUnavailable) as caught:
            _fetch(source)

        message = str(caught.value)
        assert source.failures == {expected: reason}
        assert expected in message
        assert "only-credential" not in message
        assert "only-credential" not in "".join(source.failures)
        assert "only-credential" not in "".join(source.failures.values())
        assert "secret-token" not in message and "secret-token" not in source.failures[expected]


def test_all_feeds_failing_lists_sorted_redacted_urls_and_reasons() -> None:
    first = "https://b.example.com/bad"
    second = "https://u:secret-a@a.example.com/bad?token=secret-a"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    source = _source(handler, [first, second])
    with pytest.raises(DataUnavailable) as caught:
        _fetch(source)

    message = str(caught.value)
    expected_second = "https://a.example.com/bad?token=***"
    assert message.index(expected_second) < message.index(first)
    assert "HTTP 404" in message
    assert source.failures == {expected_second: "RSS request failed: HTTP 404", first: "RSS request failed: HTTP 404"}
    assert "secret-a" not in message and "secret-b" not in message and first in message


def test_healthy_empty_feed_is_not_a_failure() -> None:
    empty = RSS.replace("Fri, 02 Jan 2026", "Thu, 01 Jan 2025")
    source = _source(lambda request: httpx.Response(200, text=empty))

    assert _fetch(source) == []
    assert source.failures == {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/bad":
            return httpx.Response(404)
        return httpx.Response(200, text=empty)

    source = _source(handler)
    assert _fetch(source) == []
    assert list(source.failures) == [REDACTED_BAD]


def test_failure_state_resets_and_shared_source_keeps_entities_separate() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/bad" and calls == 0:
            calls += 1
            return httpx.Response(404)
        return httpx.Response(200, text=RSS)

    source = _source(handler, [BAD])
    with pytest.raises(DataUnavailable):
        _fetch(source)
    assert list(source.failures) == [REDACTED_BAD]

    acme = _fetch(source, "ACME")
    beta = _fetch(source, "BETA")
    assert source.failures == {}
    assert acme[0].id.startswith("rss:ACME:") and beta[0].id.startswith("rss:BETA:")


def test_credentials_stay_out_of_dead_letters_and_logs(caplog) -> None:
    store = JanusStore(":memory:")
    source = _source(_handler(httpx.Response(200, text="<not-xml>")), [BAD])

    with caplog.at_level("DEBUG"):
        result = IngestionScheduler(store, retries=0).run(source, ["ACME"], *WINDOW)

    row = store.connection.execute("SELECT error FROM ingestion_dead_letter").fetchone()
    assert result.dead_letters == 1
    assert row is not None
    assert "user:pass" not in row["error"]
    assert "secret-token" not in row["error"]
    janus_logs = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("janus")
    )
    assert "secret-token" not in janus_logs
    assert "user:pass" not in janus_logs
    assert list(source.failures) == [REDACTED_BAD]
