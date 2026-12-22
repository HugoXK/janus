from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

from janus.analysis.feature_store import FeatureStore
from janus import cli as cli_module
from janus.cli import _serve_api_token
from janus.mcp.team_auth import TeamAuth
from janus.memory.models import Observation, ObservationKind, Outcome, Prediction, Thesis
from janus.memory.store import JanusStore
from janus.server import (
    METRICS_OVERFLOW_KEY,
    METRICS_PATH_CAP,
    _Metrics,
    make_server,
    serve,
)


@pytest.fixture()
def base_url():
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 2, tzinfo=timezone.utc)
    FeatureStore(store).materialize(
        "ACME",
        as_of,
        {"close": 101.5, "rsi_14": 61.0, "feature_version": "v1"},
    )
    store.insert_observation(
        Observation(
            id="news-1",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=as_of,
            value={"title": "ACME wins"},
            raw_hash="hash-1",
        )
    )
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def empty_base_url():
    server = make_server(JanusStore(":memory:"), port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _get(url: str, token: str | None = None) -> dict:
    request = urllib.request.Request(url)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode())


def test_health(base_url) -> None:
    payload = _get(f"{base_url}/health")
    assert payload["status"] == "ok"
    assert payload["schema_version"] >= 1
    # The fixture has a stored RSS row but no completed ingestion run, so the
    # only honest freshness state is "insufficient", never a green score.
    assert payload["freshness"]["status"] == "unknown"
    assert payload["freshness"]["sources"] == [
        {
            "source": "rss",
            "state": "insufficient",
            "target_hours": 24.0,
            "last_success_age_hours": None,
        }
    ]


def test_diagnosis_reports_the_cut_and_keeps_the_store_path_private(base_url) -> None:
    payload = _get(
        f"{base_url}/api/diagnosis?as_of=2026-01-02T00%3A00%3A00%2B00%3A00"
    )

    assert payload["version"]
    assert payload["schema_version"] >= 1
    assert payload["as_of"] == "2026-01-02T00:00:00+00:00"
    assert payload["observations"] == 1
    assert payload["visible_observations"] == 1
    assert payload["entities"] == 1
    assert payload["latest_observation"] == "2026-01-02T00:00:00+00:00"
    assert payload["panels"]["panel:market"] is None
    assert payload["freshness"]["status"] == "unknown"
    # The browser needs counts, not the filesystem or a credential.
    assert "database" not in payload
    text = json.dumps(payload).lower()
    assert "authorization" not in text
    assert "bearer" not in text


def test_diagnosis_refuses_a_naive_cut(base_url) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(f"{base_url}/api/diagnosis?as_of=2026-01-02T00:00:00")
    assert excinfo.value.code == 400


def test_narrate_returns_cited_template_sentences(base_url) -> None:
    payload = _get(
        f"{base_url}/api/narrate?entity_id=ACME&as_of=2026-01-02T00%3A00%3A00%2B00%3A00"
    )

    assert payload["entity_id"] == "ACME"
    assert payload["provider"] == "template"
    # One of the four facts rests on a stored row (the ACME news item); the
    # other three say there is no data, so the coverage number must say 0.25,
    # not a constant that would contradict the sentences below it.
    assert payload["coverage"] == 0.25
    assert payload["refused"] == []
    assert payload["sentences"]
    assert all(sentence["citations"] for sentence in payload["sentences"])
    # The route narrates the brief; it does not return the brief or a path.
    assert "sections" not in payload
    assert "database" not in json.dumps(payload).lower()


def test_narrate_reports_zero_coverage_when_the_store_holds_nothing(
    empty_base_url,
) -> None:
    payload = _get(f"{empty_base_url}/api/narrate?entity_id=NODATA")

    assert payload["provider"] == "template"
    # Every sentence says there is no data; a full coverage number beside them
    # would be the card contradicting itself.
    assert payload["coverage"] == 0.0
    assert payload["sentences"]
    assert all(
        sentence["text"].startswith("Data is insufficient: ")
        for sentence in payload["sentences"]
    )

    # An empty store has no coverage to be "before", so an explicit cut still
    # answers with the sentences rather than a 400 — the same answer the CLI
    # gives (docs/BRIEF.md, "As-of before coverage").
    before = _get(
        f"{empty_base_url}/api/narrate"
        "?entity_id=NODATA&as_of=1990-01-01T00%3A00%3A00%2B00%3A00"
    )
    assert before["coverage"] == 0.0
    assert before["sentences"]


def test_narrate_requires_an_entity_and_an_aware_cut(base_url) -> None:
    with pytest.raises(urllib.error.HTTPError) as missing:
        _get(f"{base_url}/api/narrate")
    assert missing.value.code == 400
    with pytest.raises(urllib.error.HTTPError) as naive:
        _get(f"{base_url}/api/narrate?entity_id=ACME&as_of=2026-01-02T00:00:00")
    assert naive.value.code == 400


def test_as_of_query(base_url) -> None:
    rows = _get(
        f"{base_url}/api/as_of?entity_id=ACME&as_of=2026-01-03T00:00:00%2B00:00"
    )
    assert [row["id"] for row in rows] == ["news-1"]


def test_as_of_newest_first_before_limit() -> None:
    store = JanusStore(":memory:")
    for day in (1, 2, 3):
        store.insert_observation(Observation(
            id=f"price-{day}", entity_id="ACME", kind=ObservationKind.price,
            published_at=datetime(2026, 1, day, tzinfo=timezone.utc),
            value={"close": day}, source="test", raw_hash=f"hash-{day}",
        ))
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/as_of"
        url += "?entity_id=ACME&as_of=2026-01-02T00:00:00Z&kind=price&limit=1"
        assert _get(url)[0]["id"] == "price-1"
        assert _get(url + "&newest_first=true")[0]["id"] == "price-2"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_brief(base_url) -> None:
    payload = _get(f"{base_url}/api/brief?entity_id=ACME")
    assert payload["entity_id"] == "ACME"
    assert payload["observations"][0]["id"] == "news-1"
    assert "calibration" in payload
    assert payload["sector"]["status"] == "not_materialized"


def test_brief_limit_bounds_the_observation_page(base_url) -> None:
    payload = _get(f"{base_url}/api/brief?entity_id=ACME&limit=1")
    assert len(payload["observations"]) <= 1


def test_entity_index_lists_entities_with_stored_rows(base_url) -> None:
    payload = _get(f"{base_url}/api/entities")
    assert payload["as_of"].endswith("+00:00") or payload["as_of"].endswith("Z")
    row = next(item for item in payload["entities"] if item["entity_id"] == "ACME")
    assert row["observations"] >= 1
    assert "theses" in row and "forecasts" in row and "settled" in row
    assert row["last_published_at"]


def test_entity_index_unions_thesis_only_entities(cut_base_url) -> None:
    cut = _get(f"{cut_base_url}/api/entities?as_of={CUT}")
    row = next(item for item in cut["entities"] if item["entity_id"] == "ACME")
    assert row["theses"] == 1
    assert row["forecasts"] == 1
    # The outcome was realized before the cut, so it is settled inside it.
    assert row["settled"] == 1
    uncut = next(
        item
        for item in _get(f"{cut_base_url}/api/entities")["entities"]
        if item["entity_id"] == "ACME"
    )
    assert uncut["theses"] == 2
    assert uncut["forecasts"] == 2


def test_panel_index(base_url) -> None:
    payload = _get(f"{base_url}/api/panels")
    assert {row["id"] for row in payload} == {"market", "sector", "stock"}


def test_market_and_sector_are_explicitly_not_materialized(base_url) -> None:
    market = _get(f"{base_url}/api/panels/market")
    sector = _get(f"{base_url}/api/panels/sector")
    assert market["status"] == "not_materialized"
    assert market["panel"] == "market"
    assert sector["status"] == "not_materialized"
    assert "hint" in sector


def test_panel_fixtures_match_contracts(base_url) -> None:
    market = _get(f"{base_url}/api/panels/market?fixture=1")
    sector = _get(f"{base_url}/api/panels/sector?fixture=1")
    stock = _get(f"{base_url}/api/panels/stock?fixture=1")
    assert market["regime"] == "risk-on"
    assert market["features_hash"] == "fixture-market"
    assert market["drift"]["status"] == "ok"
    assert set(market["drift"]["by_horizon"]) == {"1M"}
    # The fixture carries the documented shape, not a hand-written subset.
    assert set(market["drift"]["window"]) == {
        "recent_days",
        "baseline_days",
        "recent_from",
        "baseline_from",
    }
    assert market["drift"]["thresholds"]["brier"] == 0.05
    assert market["drift"]["digest"]
    # The desk reads these two beyond the base contract: a probability split
    # for the regime bar and a full cross-section for the rotation map.
    assert market["regime_probabilities"] == {
        "risk-on": 0.58,
        "neutral": 0.29,
        "risk-off": 0.13,
    }
    assert sector["benchmark"] == "SPX"
    assert len(sector["sectors"]) == 11
    assert sector["sectors"][0]["quadrant"] == "leading"
    assert {row["quadrant"] for row in sector["sectors"]} == {
        "leading",
        "improving",
        "weakening",
        "lagging",
    }
    assert stock["entity_id"] == "AAPL"
    assert stock["features_hash"] == "fixture-stock"


def test_panel_fixture_answers_at_the_requested_instant(base_url) -> None:
    payload = _get(
        f"{base_url}/api/panels/sector?fixture=1"
        "&as_of=2026-03-04T05:06:07%2B00:00"
    )
    assert payload["as_of"].startswith("2026-03-04T05:06:07")
    assert payload["features_hash"] == "fixture-sector"


def test_panel_fixture_rejects_a_naive_instant(base_url) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(f"{base_url}/api/panels/market?fixture=1&as_of=2026-03-04T05:06:07")
    assert excinfo.value.code == 400


def test_stock_panel_uses_materialized_features(base_url) -> None:
    payload = _get(
        f"{base_url}/api/panels/stock?entity_id=ACME"
        "&as_of=2026-01-03T00:00:00%2B00:00"
    )
    assert payload["entity_id"] == "ACME"
    assert payload["close"] == 101.5
    assert payload["features"]["rsi_14"] == 61.0
    assert payload["as_of"].startswith("2026-01-02")


def test_stock_panel_reports_missing_features(base_url) -> None:
    payload = _get(
        f"{base_url}/api/panels/stock?entity_id=MISSING"
        "&as_of=2026-01-03T00:00:00%2B00:00"
    )
    assert payload["status"] == "not_materialized"
    assert payload["entity_id"] == "MISSING"


def test_market_and_sector_panels_use_materialized_features() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 2, tzinfo=timezone.utc)
    features = FeatureStore(store)
    features.materialize(
        "panel:market",
        as_of,
        {
            "regime": "risk-on",
            "breadth": {"percent_above_ma": 0.62, "mcclellan": 12.4},
            "volatility": {"percentile": 0.41, "vix": 16.8},
            "indices": {"SPX": 6025.0},
            "regime_probabilities": {"risk-on": 0.58, "neutral": 0.29},
            "regime_stability": 0.76,
        },
    )
    features.materialize(
        "panel:sector",
        as_of,
        {
            "benchmark": "SPX",
            "sectors": [
                {
                    "sector": "Technology",
                    "relative_return_63d": 0.081,
                    "rs_ratio": 104.2,
                    "rs_momentum": 101.8,
                    "quadrant": "leading",
                    "breadth": 0.68,
                }
            ],
        },
    )
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    cut = "2026-01-03T00:00:00%2B00:00"
    try:
        market = _get(f"{url}/api/panels/market?as_of={cut}")
        assert market["regime"] == "risk-on"
        assert market["regime_probabilities"]["risk-on"] == 0.58
        assert market["as_of"].startswith("2026-01-02")
        assert market["requested_as_of"].startswith("2026-01-03")

        sector = _get(f"{url}/api/panels/sector?as_of={cut}")
        assert sector["benchmark"] == "SPX"
        assert sector["sectors"][0]["sector"] == "Technology"
        assert sector["sectors"][0]["quadrant"] == "leading"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stock_panel_requires_entity(base_url) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(f"{base_url}/api/panels/stock")
    assert excinfo.value.code == 400


def test_unknown_panel_is_404(base_url) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(f"{base_url}/api/panels/nope")
    assert excinfo.value.code == 404


def test_openapi_contract_lists_panel_routes(base_url) -> None:
    payload = _get(f"{base_url}/openapi.json")
    assert payload["openapi"] == "3.1.0"
    assert "/api/panels/stock" in payload["paths"]
    assert "bearerAuth" in payload["components"]["securitySchemes"]
    assert payload["paths"]["/api/panels/stock"]["get"]["security"] == [
        {"bearerAuth": []}
    ]


def test_openapi_contract_lists_metrics_route(base_url) -> None:
    metrics = _get(f"{base_url}/openapi.json")["paths"]["/metrics"]["get"]
    assert metrics.get("security", []) == [] and "bearerAuth" not in json.dumps(metrics)
    assert all(part in metrics["summary"] for part in ("Request counters", "percentile", "slo_target"))
    params = {item["name"]: item for item in metrics["parameters"]}
    assert set(params) == {"percentile", "slo_target"} and all(item["in"] == "query" for item in params.values())
    assert params["percentile"]["schema"] == {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1}
    assert params["slo_target"]["schema"] == {"type": "number", "exclusiveMinimum": 0, "maximum": 1}
    assert set(metrics["responses"]) >= {"200", "400"} and "invalid_query" in metrics["responses"]["400"]["description"]


def test_openapi_contract_lists_entity_index_route(base_url) -> None:
    operation = _get(f"{base_url}/openapi.json")["paths"]["/api/entities"]["get"]
    assert operation["security"] == [{"bearerAuth": []}]
    assert "Entity coverage index" in operation["summary"]
    assert "as_of" in operation["summary"]
    params = {item["name"]: item for item in operation["parameters"]}
    assert set(params) == {"as_of"}
    assert params["as_of"]["in"] == "query"
    assert params["as_of"]["schema"] == {"type": "string", "format": "date-time"}
    assert "200" in operation["responses"]


def _assert_token_contract(token: str) -> None:
    store = JanusStore(":memory:")
    server = make_server(store, port=0, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert _get(f"{url}/health")["status"] == "ok"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(f"{url}/api/theses")
        assert excinfo.value.code == 401
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(f"{url}/api/diagnosis")
        assert excinfo.value.code == 401
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(f"{url}/api/narrate?entity_id=ACME")
        assert excinfo.value.code == 401
        assert _get(f"{url}/api/theses", token=token) == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_token_protects_api_but_not_health(monkeypatch) -> None:
    # Changed deliberately for #319: the credential is now the CLI's default (a
    # generated token) rather than a caller-supplied option, so this pins both
    # the explicit token and the generated default on the same contract.
    monkeypatch.delenv("JANUS_API_TOKEN", raising=False)
    generated, mode = _serve_api_token(None)
    assert mode == "generated"
    assert generated is not None and len(generated) >= 32

    _assert_token_contract("secret")
    _assert_token_contract(generated)


def test_serve_auth_mode_is_named(monkeypatch) -> None:
    monkeypatch.setenv("JANUS_API_TOKEN", "from-env")
    assert _serve_api_token(None) == ("from-env", "env")

    marker = object()  # team mode needs no shared token
    assert _serve_api_token(marker) == (None, "team")


def test_metrics_and_request_id(base_url) -> None:
    _get(f"{base_url}/health")
    request = urllib.request.Request(f"{base_url}/metrics")
    request.add_header("X-Request-ID", "req-123")
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = json.loads(response.read().decode())
        assert response.headers["X-Request-ID"] == "req-123"
    assert payload["requests"] >= 1
    assert payload["by_path"]["/metrics"] >= 1
    assert payload["uptime_seconds"] >= 0
    assert payload["latency_ms"]["samples"] >= 1
    assert payload["latency_ms"]["p50"] is not None
    assert payload["latency_ms"]["p95"] >= payload["latency_ms"]["p50"]


def _get_text(url: str, token: str | None = None) -> tuple[int, str, bytes, dict]:
    request = urllib.request.Request(url)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=5) as response:
        return (
            response.status,
            response.headers.get("Content-Type", ""),
            response.read(),
            dict(response.headers),
        )


def test_web_console_and_assets_are_served(base_url) -> None:
    status, content_type, body, headers = _get_text(f"{base_url}/")
    assert status == 200
    assert content_type.startswith("text/html")
    assert b"JANUS" in body
    assert b"/assets/app.js" in body
    assert "Content-Security-Policy" in headers
    assert headers["X-Content-Type-Options"] == "nosniff"

    for name, expected in (
        ("app.css", "text/css"),
        ("app.js", "text/javascript"),
        ("chart.js", "text/javascript"),
        ("chart-reliability.js", "text/javascript"),
        ("i18n.js", "text/javascript"),
        ("theme.js", "text/javascript"),
        ("favicon.svg", "image/svg+xml"),
    ):
        status, content_type, body, _ = _get_text(f"{base_url}/assets/{name}")
        assert status == 200
        assert content_type.startswith(expected)
        assert body

    # The console is split at the chart seams; a missing static entry must fail
    # here rather than as a blank figure in a browser.
    _, _, app_js, _ = _get_text(f"{base_url}/assets/app.js")
    assert b'from "./chart.js"' in app_js
    assert b'from "./chart-reliability.js"' in app_js
    assert b'from "./i18n.js"' in app_js
    assert b"rotationChart" in app_js
    assert b"priceSparkline" in app_js
    assert b"setChartLocale" in app_js
    # The reliability drawing carries the masthead instant, not the wall clock.
    assert b"reliabilityChart(data.asOf" in app_js
    assert b"reliabilityChart(selectedAsOf()" in app_js
    # The calibration report is cut at the same instant the diagram names.
    assert b"/api/calibrate?as_of=" in app_js

    # The desk is the landing view, and its chart module is wired by name.
    _, _, index_html, _ = _get_text(f"{base_url}/")
    assert b'id="view-overview"' in index_html
    assert b'data-view="overview"' in index_html
    assert b'id="view-entities"' in index_html
    assert b'id="view-entity"' in index_html
    assert b'id="view-thesis"' in index_html
    assert b'id="palette"' in index_html
    assert b'id="ledger-search"' in index_html

    # Both readings travel with the markup, and the theme is resolved before
    # the stylesheet paints so a dark reader never sees a light first frame.
    assert b"data-locale-btn=\"zh\"" in index_html
    assert b'data-zh=' in index_html
    assert index_html.index(b"/assets/theme.js") < index_html.index(b"/assets/app.css")

    status, content_type, body, _ = _get_text(f"{base_url}/favicon.svg")
    assert status == 200
    assert content_type.startswith("image/svg+xml")


def test_unknown_asset_is_404(base_url) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get_text(f"{base_url}/assets/nope.js")
    assert excinfo.value.code == 404


def test_static_assets_do_not_require_the_api_token() -> None:
    store = JanusStore(":memory:")
    server = make_server(store, port=0, token="secret")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, _, body, _ = _get_text(f"{url}/")
        assert status == 200
        assert b"secret" not in body
        assert _get_text(f"{url}/assets/app.js")[0] == 200
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(f"{url}/api/theses")
        assert excinfo.value.code == 401
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _options(url: str, origin: str) -> tuple[int, dict]:
    request = urllib.request.Request(url, method="OPTIONS")
    request.add_header("Origin", origin)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers)


def _get_with_origin(url: str, origin: str) -> dict:
    request = urllib.request.Request(url)
    request.add_header("Origin", origin)
    with urllib.request.urlopen(request, timeout=5) as response:
        return dict(response.headers)


def test_cors_answers_only_loopback_origins_and_never_a_wildcard(base_url) -> None:
    status, headers = _options(f"{base_url}/api/theses", "http://127.0.0.1:3080")
    assert status == 204
    assert headers["Access-Control-Allow-Origin"] == "http://127.0.0.1:3080"
    assert headers["Access-Control-Allow-Methods"] == "GET, OPTIONS"
    assert "Authorization" in headers["Access-Control-Allow-Headers"]
    assert headers["Vary"] == "Origin"

    status, headers = _options(f"{base_url}/api/theses", "http://localhost:3080")
    assert status == 204
    assert headers["Access-Control-Allow-Origin"] == "http://localhost:3080"

    for origin in ("https://evil.example", "http://127.0.0.1.evil.example"):
        status, headers = _options(f"{base_url}/api/theses", origin)
        assert status == 204
        assert "Access-Control-Allow-Origin" not in headers
        assert "Access-Control-Allow-Headers" not in headers

    headers = _get_with_origin(f"{base_url}/health", "https://evil.example")
    assert "Access-Control-Allow-Origin" not in headers
    headers = _get_with_origin(f"{base_url}/health", "http://127.0.0.1:3080")
    assert headers["Access-Control-Allow-Origin"] == "http://127.0.0.1:3080"
    assert headers["Access-Control-Allow-Origin"] != "*"


def test_metrics_key_space_stays_bounded() -> None:
    """#319: `/metrics` is public and its keys are client-controlled.

    The old map grew with every distinct path a client sent and `/metrics`
    reflected it back. The cap keeps the reported key count bounded; the
    overflow bucket still counts the traffic without naming it.
    """

    store = JanusStore(":memory:")
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        for index in range(METRICS_PATH_CAP * 4):
            with pytest.raises(urllib.error.HTTPError):
                _get(f"{url}/nope/{index}")
        payload = _get(f"{url}/metrics")

        # The cap plus the single overflow bucket, never one key per path.
        assert len(payload["by_path"]) <= METRICS_PATH_CAP + 1
        assert METRICS_OVERFLOW_KEY in payload["by_path"]
        assert payload["requests"] >= METRICS_PATH_CAP * 4
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_METRICS_KEYS = {"requests", "errors", "by_path", "uptime_seconds", "latency_ms"}


def _http_error_json(url: str) -> tuple[int, dict]:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(url)
    error = excinfo.value
    return error.code, json.loads(error.read().decode())


def test_metrics_snapshot_linear_quantile_and_empty_bounds() -> None:
    metrics = _Metrics()
    for value in (1.0, 2.0, 3.0, 4.0):
        metrics.record_duration(value)
    plain = metrics.snapshot()
    assert set(plain) == _METRICS_KEYS
    with_q = metrics.snapshot(percentile=0.9)
    assert with_q["percentile"] == {"q": 0.9, "value_ms": 3.7}
    assert with_q["latency_ms"] == plain["latency_ms"]
    with_slo = metrics.snapshot(slo_target=0.9)
    assert with_slo["slo"] == {
        "target": 0.9,
        "observed": None,
        "met": None,
        "requests": 0,
        "errors": 0,
    }
    empty = _Metrics()
    assert empty.snapshot(percentile=0.5)["percentile"] == {
        "q": 0.5,
        "value_ms": None,
    }


def test_metrics_query_parameters(base_url) -> None:
    first = _get(f"{base_url}/metrics")
    assert set(first) == _METRICS_KEYS
    _get(f"{base_url}/health")
    both = _get(f"{base_url}/metrics?percentile=0.9&slo_target=0.5")
    assert set(both) == _METRICS_KEYS | {"percentile", "slo"}
    assert both["percentile"]["q"] == 0.9
    assert isinstance(both["percentile"]["value_ms"], float)
    assert both["slo"]["target"] == 0.5
    assert both["slo"]["requests"] == both["requests"]
    assert both["slo"]["errors"] == both["errors"]
    assert both["slo"]["observed"] == (
        both["requests"] - both["errors"]
    ) / both["requests"]
    assert both["slo"]["met"] == (both["slo"]["observed"] >= 0.5)
    # Repeating a query param must not reset counters or samples.
    again = _get(f"{base_url}/metrics?percentile=0.5")
    assert again["requests"] > both["requests"]
    assert again["latency_ms"]["samples"] >= both["latency_ms"]["samples"]
    assert again["by_path"]["/metrics"] > both["by_path"]["/metrics"]


def test_metrics_empty_samples_return_null(empty_base_url) -> None:
    payload = _get(f"{empty_base_url}/metrics?percentile=0.9")
    assert payload["latency_ms"]["samples"] == 0
    assert payload["percentile"] == {"q": 0.9, "value_ms": None}


def test_metrics_invalid_query_returns_400(base_url) -> None:
    cases = [
        ("percentile", ""),
        ("percentile", "nan"),
        ("percentile", "inf"),
        ("percentile", "-0.1"),
        ("percentile", "0"),
        ("percentile", "1"),
        ("percentile", "1.5"),
        ("percentile", "true"),
        ("percentile", "abc"),
        ("slo_target", ""),
        ("slo_target", "nan"),
        ("slo_target", "0"),
        ("slo_target", "-0.5"),
        ("slo_target", "1.01"),
        ("slo_target", "false"),
    ]
    for key, bad in cases:
        code, body = _http_error_json(f"{base_url}/metrics?{key}={bad}")
        assert code == 400
        assert body == {"error": "invalid_query", "parameter": key}
        assert "Traceback" not in json.dumps(body)
    code, body = _http_error_json(
        f"{base_url}/metrics?percentile=0.5&slo_target=bogus"
    )
    assert code == 400
    assert body == {"error": "invalid_query", "parameter": "slo_target"}


def test_400_carries_a_stable_code_and_request_id_not_exception_text(base_url) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(f"{base_url}/api/as_of?limit=not-a-number")
    error = excinfo.value
    assert error.code == 400
    body = json.loads(error.read().decode())

    assert body["error"] == "invalid_request"
    assert body["request_id"]
    assert body["request_id"] == error.headers["X-Request-ID"]
    rendered = json.dumps(body)
    assert "invalid literal" not in rendered
    assert "Traceback" not in rendered


def test_a_filesystem_error_does_not_leak_its_path(monkeypatch) -> None:
    store = JanusStore(":memory:")
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        service = server.RequestHandlerClass.service

        def boom(**_: object) -> list:
            raise OSError("/tmp/private/ledger.db: unable to open database file")

        # The panel route keeps its full read by asking the store (#492), so the
        # failure is planted there; the redaction path is what this pins.
        monkeypatch.setattr(service.store, "list_theses", boom)
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(f"{url}/api/theses")
        error = excinfo.value
        assert error.code == 400
        body = json.loads(error.read().decode())

        assert body["error"] == "request_failed"
        rendered = json.dumps(body)
        assert "/tmp/private" not in rendered
        assert "unable to open" not in rendered
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_a_json_reply_never_grants_a_non_loopback_origin() -> None:
    store = JanusStore(":memory:")
    server = make_server(store, port=0, token="secret")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        request = urllib.request.Request(f"{url}/api/theses")
        request.add_header("Authorization", "Bearer secret")
        request.add_header("Origin", "https://evil.example")
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
            assert "Access-Control-Allow-Origin" not in response.headers

        request = urllib.request.Request(f"{url}/api/theses")
        request.add_header("Authorization", "Bearer secret")
        request.add_header("Origin", "http://127.0.0.1:3080")
        with urllib.request.urlopen(request, timeout=5) as response:
            assert (
                response.headers["Access-Control-Allow-Origin"]
                == "http://127.0.0.1:3080"
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_serve_prints_the_auth_mode_and_the_generated_token_once(
    monkeypatch, capsys
) -> None:
    captured: dict = {}

    class FakeServer:
        server_address = ("127.0.0.1", 12345)

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return None

    def fake_make_server(store, **kwargs):
        captured.update(kwargs)
        return FakeServer()

    monkeypatch.setattr("janus.server.make_server", fake_make_server)
    monkeypatch.setattr(cli_module, "_open_store", lambda db: JanusStore(":memory:"))
    monkeypatch.delenv("JANUS_API_TOKEN", raising=False)

    cli_module.serve(
        host="127.0.0.1", port=0, db=None, team_tokens=None, audit_log=None
    )

    out = capsys.readouterr().out
    assert "janus api auth: generated token for this run (shown once)" in out
    assert captured["token"] in out
    assert captured["token"] is not None

    # An explicit token is never echoed: only the generated one is printed.
    monkeypatch.setenv("JANUS_API_TOKEN", "env-secret-value")
    cli_module.serve(
        host="127.0.0.1", port=0, db=None, team_tokens=None, audit_log=None
    )
    out = capsys.readouterr().out
    assert "janus api auth: token from JANUS_API_TOKEN" in out
    assert "env-secret-value" not in out
    assert captured["token"] == "env-secret-value"


CUT = "2026-02-01T00:00:00Z"
BEFORE_CUT = datetime(2026, 1, 1, tzinfo=timezone.utc)
AFTER_CUT = datetime(2026, 3, 1, tzinfo=timezone.utc)


@pytest.fixture()
def cut_base_url():
    """Two theses and two predictions on either side of ``CUT`` (#593)."""

    store = JanusStore(":memory:")
    store.insert_thesis(
        Thesis(
            id="th-early",
            entity_id="ACME",
            horizon="1M",
            statement="early thesis",
            created_at=BEFORE_CUT,
            as_of=BEFORE_CUT,
        )
    )
    store.insert_thesis(
        Thesis(
            id="th-late",
            entity_id="ACME",
            horizon="1M",
            statement="late thesis",
            created_at=AFTER_CUT,
            as_of=AFTER_CUT,
        )
    )
    for prediction_id, thesis_id, probability, stamp in (
        ("pred-early", "th-early", 0.8, BEFORE_CUT),
        ("pred-late", "th-late", 0.2, AFTER_CUT),
    ):
        store.insert_prediction(
            Prediction(
                id=prediction_id,
                thesis_id=thesis_id,
                target="direction",
                horizon="1M",
                probability=probability,
                model_version="logit-v1",
                features_hash=f"features-{prediction_id}",
                created_at=stamp,
                as_of=stamp,
            )
        )
    for outcome_id, prediction_id, realized_at, score in (
        ("out-early", "pred-early", datetime(2026, 1, 15, tzinfo=timezone.utc), 1.0),
        ("out-late", "pred-late", datetime(2026, 3, 15, tzinfo=timezone.utc), 0.0),
    ):
        store.insert_outcome(
            Outcome(
                id=outcome_id,
                prediction_id=prediction_id,
                realized_value={"direction": "up"},
                realized_at=realized_at,
                source="fixture",
                score=score,
            )
        )
        store.attach_outcome(prediction_id, outcome_id)
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_theses_route_honours_the_as_of_cut(cut_base_url) -> None:
    assert [row["id"] for row in _get(f"{cut_base_url}/api/theses")] == [
        "th-late",
        "th-early",
    ]
    cut = _get(f"{cut_base_url}/api/theses?as_of={CUT}")
    assert [row["id"] for row in cut] == ["th-early"]


def test_forecasts_route_honours_the_as_of_cut_and_keeps_thesis_filter(
    cut_base_url,
) -> None:
    assert [row["id"] for row in _get(f"{cut_base_url}/api/forecasts")] == [
        "pred-late",
        "pred-early",
    ]
    assert [
        row["id"] for row in _get(f"{cut_base_url}/api/forecasts?as_of={CUT}")
    ] == ["pred-early"]
    both = _get(f"{cut_base_url}/api/forecasts?thesis_id=th-early&as_of={CUT}")
    assert [row["id"] for row in both] == ["pred-early"]
    assert _get(f"{cut_base_url}/api/forecasts?thesis_id=th-late&as_of={CUT}") == []


def test_calibrate_route_honours_the_as_of_cut(cut_base_url) -> None:
    uncut = _get(f"{cut_base_url}/api/calibrate")
    assert uncut["n"] == 2
    cut = _get(f"{cut_base_url}/api/calibrate?as_of={CUT}")
    assert cut["n"] == 1
    assert cut["brier"] == pytest.approx(0.04)


@pytest.mark.parametrize(
    "path", ["/api/theses", "/api/forecasts", "/api/calibrate"]
)
@pytest.mark.parametrize("raw", ["2026-02-01", "not-a-time"])
def test_a_bad_as_of_fails_closed(cut_base_url, path: str, raw: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(f"{cut_base_url}{path}?as_of={raw}")
    assert excinfo.value.code == 400
    body = json.loads(excinfo.value.read().decode())
    assert body["error"] == "invalid_request"
    assert set(body) <= {"error", "request_id"}


def test_openapi_contract_lists_the_as_of_cut_on_the_three_routes(
    cut_base_url,
) -> None:
    document = _get(f"{cut_base_url}/openapi.json")
    for path in ("/api/theses", "/api/forecasts", "/api/calibrate"):
        parameters = document["paths"][path]["get"].get("parameters", [])
        as_of = next(item for item in parameters if item["name"] == "as_of")
        assert as_of["in"] == "query"
        assert as_of["schema"] == {"type": "string", "format": "date-time"}


@pytest.fixture()
def late_settlement_base_url():
    """A prediction visible before ``CUT`` whose outcome lands after it."""

    store = JanusStore(":memory:")
    store.insert_thesis(
        Thesis(
            id="th-open",
            entity_id="ACME",
            horizon="1M",
            statement="open at the cut",
            created_at=BEFORE_CUT,
            as_of=BEFORE_CUT,
        )
    )
    store.insert_prediction(
        Prediction(
            id="pred-open",
            thesis_id="th-open",
            target="direction",
            horizon="1M",
            probability=0.6,
            model_version="logit-v1",
            features_hash="features-open",
            created_at=BEFORE_CUT,
            as_of=BEFORE_CUT,
        )
    )
    store.insert_outcome(
        Outcome(
            id="out-open",
            prediction_id="pred-open",
            realized_value={"direction": "up"},
            realized_at=AFTER_CUT,
            source="fixture",
            score=1.0,
        )
    )
    store.attach_outcome("pred-open", "out-open")
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_a_later_settlement_is_not_visible_at_the_cut(late_settlement_base_url) -> None:
    cut = _get(f"{late_settlement_base_url}/api/forecasts?as_of={CUT}")
    assert [row["id"] for row in cut] == ["pred-open"]
    assert cut[0]["outcome_id"] is None
    assert "settled_at" not in cut[0]

    now = _get(f"{late_settlement_base_url}/api/forecasts")
    assert now[0]["outcome_id"] == "out-open"
    assert now[0]["settled_at"].startswith("2026-03-01")

    brief = _get(f"{late_settlement_base_url}/api/brief?entity_id=ACME&as_of={CUT}")
    assert brief["forecasts"][0]["outcome_id"] is None
    assert "settled_at" not in brief["forecasts"][0]


TEAM_TOKEN = "team-token-" + "0123456789abcdef" * 2


def _team_auth() -> TeamAuth:
    return TeamAuth.from_config(
        {"tokens": {"ops": {"token": TEAM_TOKEN, "scopes": ["read"]}}}
    )


def test_make_server_refuses_tokenless_without_opt_in(monkeypatch) -> None:
    bound: list[tuple] = []
    monkeypatch.setattr(
        "janus.server.ThreadingHTTPServer",
        lambda *args, **kwargs: bound.append((args, kwargs)),
    )
    with pytest.raises(
        ValueError, match="refusing to serve without authentication"
    ):
        make_server(JanusStore(":memory:"), port=0)
    assert bound == []


def test_credentials_still_work_and_token_mode_still_challenges() -> None:
    server = make_server(JanusStore(":memory:"), port=0, token="t")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(f"{url}/api/as_of")
        assert excinfo.value.code == 401
        assert _get(f"{url}/api/as_of", token="t") == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    make_server(JanusStore(":memory:"), port=0, team_auth=_team_auth()).server_close()


def test_allow_unauthenticated_serves_api_on_loopback() -> None:
    store = JanusStore(":memory:")
    server = make_server(store, port=0, allow_unauthenticated=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert _get(f"{url}/api/as_of") == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "example.com"])
def test_allow_unauthenticated_refuses_non_loopback_hosts(host: str) -> None:
    with pytest.raises(ValueError, match=host.replace(".", r"\.")):
        make_server(
            JanusStore(":memory:"),
            host=host,
            port=0,
            allow_unauthenticated=True,
        )


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_allow_unauthenticated_accepts_loopback_hosts(host: str) -> None:
    server = make_server(
        JanusStore(":memory:"),
        host=host,
        port=0,
        allow_unauthenticated=True,
    )
    server.server_close()


def test_allow_unauthenticated_conflicts_with_any_credential() -> None:
    store = JanusStore(":memory:")
    with pytest.raises(ValueError, match="allow_unauthenticated"):
        make_server(store, port=0, token="t", allow_unauthenticated=True)
    with pytest.raises(ValueError, match="allow_unauthenticated"):
        make_server(store, port=0, team_auth=_team_auth(), allow_unauthenticated=True)


def test_serve_refuses_tokenless_and_forwards_allow_unauthenticated(
    monkeypatch,
) -> None:
    store = JanusStore(":memory:")
    with pytest.raises(
        ValueError, match="refusing to serve without authentication"
    ):
        serve(store, port=0)

    captured: dict = {}

    class FakeServer:
        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            return None

    def fake_make_server(store_arg, **kwargs):
        captured["store"] = store_arg
        captured.update(kwargs)
        return FakeServer()

    monkeypatch.setattr("janus.server.make_server", fake_make_server)
    serve(store, host="127.0.0.1", port=0, allow_unauthenticated=True)
    assert captured["store"] is store
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 0
    assert captured["token"] is None
    assert captured["team_auth"] is None
    assert captured["allow_unauthenticated"] is True


# -- #895: a blank token is no token ------------------------------------------


@pytest.mark.parametrize("token", ["", " ", "   ", "\t", "\n", " \t\n "])
def test_make_server_refuses_blank_token_without_binding(monkeypatch, token) -> None:
    bound: list[tuple] = []
    monkeypatch.setattr(
        "janus.server.ThreadingHTTPServer",
        lambda *args, **kwargs: bound.append((args, kwargs)),
    )
    with pytest.raises(
        ValueError, match="refusing to serve without authentication"
    ):
        make_server(JanusStore(":memory:"), port=0, token=token)
    assert bound == []


def test_make_server_blank_token_matches_none_for_allow_unauthenticated() -> None:
    with pytest.raises(ValueError, match=r"0\.0\.0\.0"):
        make_server(
            JanusStore(":memory:"),
            host="0.0.0.0",
            port=0,
            token="",
            allow_unauthenticated=True,
        )
    server = make_server(
        JanusStore(":memory:"), port=0, token="", allow_unauthenticated=True
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert _get(f"{url}/api/as_of") == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_make_server_blank_token_matches_none_for_team_auth() -> None:
    server = make_server(
        JanusStore(":memory:"), port=0, token=" ", team_auth=_team_auth()
    )
    server.server_close()


def test_blank_bearer_header_is_rejected_with_a_real_token() -> None:
    server = make_server(JanusStore(":memory:"), port=0, token="t")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(f"{url}/api/as_of", token="")
        assert excinfo.value.code == 401
        assert _get(f"{url}/api/as_of", token="t") == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("blank", ["", " ", "\t\n"])
def test_serve_api_token_treats_blank_env_as_unset(monkeypatch, blank) -> None:
    monkeypatch.setenv("JANUS_API_TOKEN", blank)
    generated, mode = _serve_api_token(None)
    assert mode == "generated"
    assert generated is not None and len(generated) >= 32


def test_serve_api_token_keeps_non_blank_env_verbatim(monkeypatch) -> None:
    monkeypatch.setenv("JANUS_API_TOKEN", "  from-env  ")
    assert _serve_api_token(None) == ("  from-env  ", "env")


def test_serve_treats_a_blank_env_token_as_generated(monkeypatch, capsys) -> None:
    captured: dict = {}

    class FakeServer:
        server_address = ("127.0.0.1", 12345)

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return None

    def fake_make_server(store, **kwargs):
        captured.update(kwargs)
        return FakeServer()

    monkeypatch.setattr("janus.server.make_server", fake_make_server)
    monkeypatch.setattr(cli_module, "_open_store", lambda db: JanusStore(":memory:"))
    monkeypatch.setenv("JANUS_API_TOKEN", " ")

    cli_module.serve(
        host="127.0.0.1", port=0, db=None, team_tokens=None, audit_log=None
    )

    out = capsys.readouterr().out
    assert "janus api auth: generated token for this run (shown once)" in out
    assert "token from JANUS_API_TOKEN" not in out
    assert captured["token"] is not None and captured["token"].strip() != ""
    assert captured["token"] in out
