from __future__ import annotations

import json
import os
import time

from janus.data.cache import HttpCache, parse_cache_control

URL = "https://example.com/feed"


def _age(cache: HttpCache, seconds: int) -> None:
    stamp = time.time() - seconds
    os.utime(cache._path(URL), (stamp, stamp))


def test_malformed_or_missing_max_age_falls_back_to_the_global_ttl(tmp_path) -> None:
    for index, header in enumerate((None, "max-age=abc", "max-age=-1", "max-age=1.5")):
        cache = HttpCache(tmp_path / f"fallback-{index}", ttl_seconds=86400)
        cache.set(URL, "body", cache_control=header)
        assert cache.get(URL) == "body"
    cache = HttpCache(tmp_path / "expired-fallback", ttl_seconds=0)
    cache.set(URL, "body", cache_control="max-age=oops")
    assert cache.get(URL) is None


def test_oversized_max_age_falls_back_without_raising() -> None:
    huge = "9" * 4301

    assert parse_cache_control(f"max-age={huge}").max_age is None


def test_public_max_age_controls_freshness_and_keeps_validators(tmp_path) -> None:
    cache = HttpCache(tmp_path, ttl_seconds=86400)
    cache.set(URL, "body", etag='"v1"', cache_control="public, max-age=60")
    assert cache.get(URL) == "body"
    _age(cache, 61)
    assert cache.get(URL) is None
    entry = cache.entry(URL)
    assert entry is not None and entry.etag == '"v1"'


def test_max_age_zero_is_immediately_stale(tmp_path) -> None:
    cache = HttpCache(tmp_path, ttl_seconds=86400)
    cache.set(URL, "body", cache_control='PUBLIC, MAX-AGE="0"')
    assert cache.get(URL) is None
    assert cache.entry(URL) is not None


def test_no_cache_keeps_validators_but_never_returns_a_fresh_hit(tmp_path) -> None:
    cache = HttpCache(tmp_path, ttl_seconds=86400)
    cache.set(URL, "body", etag='"v1"', cache_control="no-cache, max-age=60")
    assert cache.get(URL) is None
    entry = cache.entry(URL)
    assert entry is not None and entry.etag == '"v1"'
    cache.touch(URL)
    assert cache.get(URL) is None


def test_no_store_deletes_an_existing_entry_and_writes_nothing(tmp_path) -> None:
    cache = HttpCache(tmp_path, ttl_seconds=86400)
    cache.set(URL, "old", cache_control="max-age=60")
    cache.set(URL, "new", cache_control="no-cache, max-age=60, no-store")
    assert cache.get(URL) is None
    assert cache.entry(URL) is None
    assert not cache._path(URL).exists()


def test_legacy_envelope_without_freshness_fields_uses_the_global_ttl(tmp_path) -> None:
    cache = HttpCache(tmp_path, ttl_seconds=86400)
    cache.set(URL, "legacy", etag='"v1"')
    path = cache._path(URL)
    payload = json.loads(path.read_text())
    payload.pop("max_age", None)
    path.write_text(json.dumps(payload))
    assert cache.get(URL) == "legacy"
