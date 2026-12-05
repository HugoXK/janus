from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from janus.data.rss import RSSSource, canonical_url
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


def _conditional_handler(calls: list[httpx.Request], *, etag='"v1"', last_modified="Fri, 02 Jan 2026 12:00:00 GMT"):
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
        client=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(304))),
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
