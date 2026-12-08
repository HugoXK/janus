from __future__ import annotations

import hmac
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Optional, cast
from urllib.parse import parse_qs, urlparse, urlsplit
from uuid import uuid4

from . import __version__
from .api_schema import openapi_document
from .config import load_settings
from .contracts import SCHEMA_VERSION
from .data.health import source_freshness
from .mcp.auth import (
    Authorizer,
    AuthorizationError,
    TokenRegistry,
    authorizer_for_token,
    authorizer_from_env,
)
from .mcp.service import JanusService, _strict_time
from .mcp.team_auth import AuthError, TeamAuth
from .memory.store import JanusStore, open_store

WEB_DIR = Path(__file__).resolve().with_name("web")
STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "chart.js": "text/javascript; charset=utf-8",
    "chart-reliability.js": "text/javascript; charset=utf-8",
    "i18n.js": "text/javascript; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}
WEB_CSP = (
    "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "style-src 'self'; script-src 'self'; base-uri 'none'; form-action 'none'"
)

CORS_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _cors_origin(origin: Optional[str]) -> Optional[str]:
    """Return a loopback ``Origin`` to echo, or ``None`` for anything else.

    The API binds localhost and the bundled page is same-origin, so the only
    legitimate cross-origin callers are local tools (the DSH plugin on another
    loopback port). Echoing just those origins keeps a wildcard off every reply
    while leaving a plain browser client working.
    """

    if not origin:
        return None
    parsed = urlsplit(origin)
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.hostname not in CORS_ALLOWED_HOSTS:
        return None
    return origin


PANEL_HINTS = {
    "market": "materialize market features and build the market dashboard",
    "sector": "materialize sector features and build the sector dashboard",
    "stock": "materialize stock features and build the stock dashboard",
}


def _as_of(params: dict[str, str]) -> str:
    return params.get("as_of") or datetime.now(timezone.utc).isoformat()


def _strict_as_of(params: dict[str, str]) -> Optional[datetime]:
    """An explicit ``as_of`` cut, refused when it is naive or unparseable.

    The list routes that were left behind by #529/#530 take a cut the store
    already supports. An absent parameter stays "the current view"; a present
    one must name an instant, because a naive stamp silently answers a
    different question (#593 AC4).
    """

    raw = params.get("as_of")
    if raw is None or raw == "":
        return None
    return _strict_time(raw)


def _not_materialized(panel: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": "not_materialized",
        "panel": panel,
        "hint": PANEL_HINTS[panel],
        **extra,
    }


def _fixture_drift(as_of: datetime) -> dict[str, Any]:
    """Build the market fixture's `drift` block from settled fixture points.

    The block is produced by `build_dashboard_drift` rather than hand-written so
    the fixture carries the documented shape (`window`, `thresholds`, `digest`)
    and cannot drift from the contract. Twenty recent and twenty baseline
    outcomes at probability 0.5 give both cohorts a Brier score of 0.25, so the
    delta is zero and the fixture panel reads `ok` deterministically.
    """

    from .forecast.drift import SettledPoint
    from .forecast.drift_dashboard import build_dashboard_drift

    days = list(range(1, 21)) + list(range(31, 51))
    points = [
        SettledPoint(
            prediction_id=f"fixture-{index:02d}",
            outcome_id=f"fixture-outcome-{index:02d}",
            probability=0.5,
            outcome=0.0 if index % 2 == 0 else 1.0,
            realized_at=as_of - timedelta(days=offset),
            source="fixture",
            horizon="1M",
            regime="risk-on",
        )
        for index, offset in enumerate(days)
    ]
    return build_dashboard_drift(points, as_of=as_of)


def _fixture(panel: str, requested_as_of: Optional[str] = None) -> dict[str, Any]:
    """Return contract-shaped sample payloads for UI development.

    A fixture answers at the instant the reader selected, so the console can
    draw a sample chart without pretending the sample is stored data.
    """

    from .analysis.dashboards import (
        build_market_dashboard,
        build_sector_dashboard,
        build_stock_dashboard,
    )

    as_of = datetime(2026, 1, 2, tzinfo=timezone.utc)
    if requested_as_of:
        stamp = datetime.fromisoformat(requested_as_of.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("as_of must include a timezone offset")
        as_of = stamp.astimezone(timezone.utc)
    dashboard: Any
    if panel == "market":
        dashboard = build_market_dashboard(
            as_of=as_of,
            regime="risk-on",
            breadth={"percent_above_ma": 0.62, "mcclellan": 12.4},
            volatility={"percentile": 0.41, "vix": 16.8},
            indices={"SPX": 6025.0, "NDX": 21480.0},
            features_hash="fixture-market",
            regime_probabilities={"risk-on": 0.58, "neutral": 0.29, "risk-off": 0.13},
            regime_stability=0.76,
            regime_model="fixture",
            drift=_fixture_drift(as_of),
        )
    elif panel == "sector":
        import pandas as pd

        # A full GICS-shaped cross-section, so the rotation map is exercised
        # with more than a diagonal pair. Technology stays first and leading:
        # the contract test for the fixture pins that row.
        sectors = pd.DataFrame(
            {
                "relative_return_63d": [
                    0.081,
                    0.052,
                    0.037,
                    0.024,
                    -0.006,
                    0.011,
                    -0.018,
                    -0.021,
                    -0.030,
                    -0.038,
                    -0.054,
                ],
                "rs_ratio": [
                    104.2,
                    102.1,
                    101.6,
                    100.9,
                    99.4,
                    100.2,
                    98.8,
                    99.1,
                    98.2,
                    97.6,
                    96.1,
                ],
                "rs_momentum": [
                    101.8,
                    101.2,
                    100.9,
                    100.4,
                    101.1,
                    99.3,
                    100.3,
                    99.4,
                    98.7,
                    98.9,
                    98.9,
                ],
                "quadrant": [
                    "leading",
                    "leading",
                    "leading",
                    "leading",
                    "improving",
                    "weakening",
                    "improving",
                    "lagging",
                    "lagging",
                    "lagging",
                    "lagging",
                ],
                "breadth": [0.68, 0.61, 0.57, 0.55, 0.52, 0.48, 0.44, 0.41, 0.39, 0.36, 0.34],
            },
            index=[
                "Technology",
                "Communication Services",
                "Industrials",
                "Financials",
                "Health Care",
                "Consumer Discretionary",
                "Consumer Staples",
                "Materials",
                "Real Estate",
                "Utilities",
                "Energy",
            ],
        )
        dashboard = build_sector_dashboard(
            as_of=as_of,
            benchmark="SPX",
            sectors=sectors,
            features_hash="fixture-sector",
        )
    else:
        dashboard = build_stock_dashboard(
            as_of=as_of,
            entity_id="AAPL",
            close=232.5,
            features={"rsi_14": 58.2, "return_21d": 0.043, "feature_version": "v1"},
            features_hash="fixture-stock",
        )
    return dashboard.model_dump(mode="json")


# The per-path counter is client-keyed: `/metrics` is public and the path is
# whatever the client sent, so an unbounded map is a memory DoS and its own
# reflection (#319 item 3). Distinct keys are capped; once the cap is reached a
# new path lands in one overflow bucket instead of growing the map. Paths are
# also truncated, because one request line can be very long.
METRICS_PATH_CAP = 64
METRICS_PATH_MAX_LEN = 200
METRICS_OVERFLOW_KEY = "<other>"
METRICS_LATENCY_SAMPLES = 2000

# A failing request answers with one of these, never `str(exc)`: local file and
# SQLite errors carry filesystem paths into a response (#319 item 2).
INVALID_REQUEST_ERRORS = (ValueError, TypeError, KeyError, IndexError)


class _Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self.requests = 0
        self.errors = 0
        self.by_path: dict[str, int] = {}
        self.durations: list[float] = []

    def record(self, path: str) -> None:
        with self._lock:
            self.requests += 1
            key = path[:METRICS_PATH_MAX_LEN]
            if key not in self.by_path and len(self.by_path) >= METRICS_PATH_CAP:
                key = METRICS_OVERFLOW_KEY
            self.by_path[key] = self.by_path.get(key, 0) + 1

    def record_duration(self, milliseconds: float) -> None:
        with self._lock:
            self.durations.append(float(milliseconds))
            if len(self.durations) > METRICS_LATENCY_SAMPLES:
                del self.durations[: len(self.durations) - METRICS_LATENCY_SAMPLES]

    def record_error(self) -> None:
        with self._lock:
            self.errors += 1

    def _quantile(self, fraction: float) -> float | None:
        if not self.durations:
            return None
        ordered = sorted(self.durations)
        index = max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))
        return round(ordered[index], 3)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "requests": self.requests,
                "errors": self.errors,
                "by_path": dict(sorted(self.by_path.items())),
                "uptime_seconds": round(time.monotonic() - self._started, 3),
                "latency_ms": {
                    "p50": self._quantile(0.50),
                    "p95": self._quantile(0.95),
                    "samples": len(self.durations),
                },
            }


class JanusHandler(BaseHTTPRequestHandler):
    service: JanusService
    token: Optional[str] = None
    team_auth: Optional[TeamAuth] = None
    team_registry: Optional[TokenRegistry] = None
    approvals_enabled: bool = False
    metrics: _Metrics = _Metrics()
    request_id: str = ""
    principal: Optional[str] = None

    def _health(self) -> dict[str, Any]:
        """Liveness plus the data freshness SLO the scheduler can be judged on.

        The freshness read is deliberately fail-soft: a database that cannot be
        opened is reported as ``unknown`` and never turns liveness into a 500 or
        a fabricated green. No source name or path is invented when the store is
        unreadable.
        """

        now = datetime.now(timezone.utc)
        try:
            freshness = source_freshness(self.service.store, as_of=now)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            freshness = {
                "as_of": now.isoformat(),
                "status": "unknown",
                "sources": [],
                "error": "freshness_unavailable",
            }
        return {
            "status": "ok",
            "version": __version__,
            "schema_version": SCHEMA_VERSION,
            "freshness": freshness,
        }

    #: The approval POST carries one short decision, never a document.
    APPROVAL_BODY_LIMIT = 4096

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        parsed = urlparse(self.path)
        methods = (
            "GET, POST, OPTIONS"
            if parsed.path.startswith("/api/approvals")
            else "GET, OPTIONS"
        )
        origin = _cors_origin(self.headers.get("Origin"))
        if origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", methods)
            self.send_header(
                "Access-Control-Allow-Headers", "Content-Type, Authorization"
            )
            self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        self.request_id = self.headers.get("X-Request-ID") or uuid4().hex
        self.metrics.record(parsed.path)
        if not parsed.path.startswith("/api/approvals/"):
            self._json(404, {"error": "not_found", "path": parsed.path})
            return
        if not self._authorize(parsed.path, required="admin"):
            return
        approval_id = parsed.path.rsplit("/", 1)[-1]
        if not approval_id:
            self._json(
                400, {"error": "invalid_request", "message": "approval id is required"}
            )
            return
        try:
            self._decide(approval_id)
        except Exception:  # noqa: BLE001 - local HTTP boundary
            self.metrics.record_error()
            self._json(
                400, {"error": "request_failed", "request_id": self.request_id}
            )

    def _authorized(self) -> bool:
        if self.token is None:
            return True
        supplied = self.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        return hmac.compare_digest(supplied, expected)

    def _authorize(self, route: str, *, required: str = "read") -> bool:
        """Check the shared token or, in team mode, the scoped token table.

        A refusal answers here: the reason and headers come from the auth layer, so
        the handler never invents a status, and a denial is already audited there.
        """

        if self.team_auth is not None:
            try:
                # ``http.client.HTTPMessage`` is mapping-like but not a
                # ``Mapping`` subclass; the auth layer only calls ``.get``.
                headers = cast(Mapping[str, str], self.headers)
                principal = self.team_auth.authorize(
                    headers, required=required, route=route
                )
            except AuthError as exc:
                if exc.status == 401:
                    # One body for missing, malformed and unknown tokens: the
                    # detailed reason lives in the audit line, not in the reply.
                    body = {
                        "error": "unauthorized",
                        "message": "request denied: authentication required",
                    }
                else:
                    body = {
                        "error": exc.reason,
                        "message": f"request denied: {exc.reason}",
                    }
                if exc.status != 401 and exc.required is not None:
                    body["required_scope"] = exc.required
                self.metrics.record_error()
                self._json(exc.status, body, headers=exc.headers())
                return False
            self.principal = principal.token_id
            return True
        if not self._authorized():
            self.metrics.record_error()
            self._json(401, {"error": "unauthorized"})
            return False
        return True

    def _bearer(self) -> Optional[str]:
        supplied = self.headers.get("Authorization", "")
        parts = supplied.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1]
        return None

    def _approval_authorizer(self) -> Optional[Authorizer]:
        """Build the approval reader/writer for this request, or ``None``.

        Team mode needs the request's own token: the registry is shared, the
        token is not, and the approval ledger must name the caller that decided.
        The no-team case falls back to the ``JANUS_MCP_*`` environment exactly
        as the CLI does, so a single operator who configured an MCP token gets
        the same view without a second account.
        """

        if self.team_registry is not None:
            token = self._bearer()
            if token is None:
                return None
            return authorizer_for_token(
                self.service.store,
                token,
                self.team_registry,
                self._approval_env(),
            )
        if not self.approvals_enabled:
            return None
        try:
            return authorizer_from_env(self.service.store, self._approval_env())
        except ValueError:
            return None

    def _approval_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["JANUS_MCP_WRITE_APPROVALS"] = "1" if self.approvals_enabled else "0"
        return env

    def _approval_error(self, exc: AuthorizationError) -> None:
        """Map an MCP refusal to the HTTP status the UI can act on."""

        code = exc.code
        if code in {"scope_denied"}:
            status = 403
        elif code in {"approval_invalid"}:
            status = 404
        elif code in {"write_disabled", "token_invalid", "token_expired"}:
            status = 409
            if code != "write_disabled":
                code = "approvals_unconfigured"
        else:
            status = 400
        body: dict[str, Any] = {"error": code, "message": exc.message}
        if exc.approval_id is not None:
            body["approval_id"] = exc.approval_id
        self.metrics.record_error()
        self._json(status, body)

    def _approvals(self, params: dict[str, str]) -> None:
        authorizer = self._approval_authorizer()
        if authorizer is None:
            self._json(
                409,
                {
                    "error": "approvals_unconfigured",
                    "message": (
                        "the approval UI needs JANUS_MCP_WRITE_APPROVALS=1 and an "
                        "MCP caller token (JANUS_MCP_TOKEN or --team-tokens)"
                    ),
                },
            )
            return
        stamp = _strict_as_of(params)
        try:
            rows = authorizer.list_approvals(stamp)
        except AuthorizationError as exc:
            self._approval_error(exc)
            return
        self._json(
            200,
            {
                "approvals": rows,
                "pending": sum(1 for row in rows if row.get("decision") == "pending"),
                "as_of": stamp.isoformat() if stamp is not None else None,
                "view": "current" if stamp is None else "point_in_time",
            },
        )

    def _decide(self, approval_id: str) -> None:
        authorizer = self._approval_authorizer()
        if authorizer is None:
            self._json(
                409,
                {
                    "error": "approvals_unconfigured",
                    "message": (
                        "the approval UI needs JANUS_MCP_WRITE_APPROVALS=1 and an "
                        "MCP caller token (JANUS_MCP_TOKEN or --team-tokens)"
                    ),
                },
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json(400, {"error": "invalid_request", "message": "invalid length"})
            return
        if length <= 0 or length > self.APPROVAL_BODY_LIMIT:
            self._json(400, {"error": "invalid_request", "message": "body is required"})
            return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "invalid_request", "message": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            self._json(
                400, {"error": "invalid_request", "message": "body must be an object"}
            )
            return
        decision = payload.get("decision")
        if decision not in {"approve", "deny"}:
            self._json(
                400,
                {
                    "error": "invalid_request",
                    "message": "decision must be approve or deny",
                },
            )
            return
        try:
            approval = authorizer.decide(approval_id, decision)
        except AuthorizationError as exc:
            self._approval_error(exc)
            return
        self._json(200, {"approval": approval})

    @staticmethod
    def _static_name(path: str) -> Optional[str]:
        if path in ("/", "/index.html"):
            return "index.html"
        if path == "/favicon.svg":
            return "favicon.svg"
        if path.startswith("/assets/"):
            name = path[len("/assets/") :]
            return name if name in STATIC_FILES else None
        return None

    def _static(self, name: str, *, head: bool = False) -> None:
        try:
            body = (WEB_DIR / name).read_bytes()
        except OSError:
            self._json(404, {"error": "not_found", "path": self.path})
            return
        self.send_response(200)
        self.send_header("Content-Type", STATIC_FILES[name])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", WEB_CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def do_HEAD(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        name = self._static_name(parsed.path)
        if name is None:
            self.send_response(405)
            self.send_header("Allow", "GET")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._static(name, head=True)

    def do_GET(self) -> None:  # noqa: N802
        started = time.perf_counter()
        try:
            self._handle_get()
        finally:
            self.metrics.record_duration((time.perf_counter() - started) * 1000.0)

    def _handle_get(self) -> None:
        parsed = urlparse(self.path)
        params = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        self.request_id = self.headers.get("X-Request-ID") or uuid4().hex
        self.metrics.record(parsed.path)
        try:
            if parsed.path == "/openapi.json":
                self._json(200, openapi_document())
                return
            if parsed.path == "/metrics":
                self._json(200, self.metrics.snapshot())
                return
            if parsed.path == "/health":
                self._json(200, self._health())
                return
            name = self._static_name(parsed.path)
            if name is not None:
                self._static(name)
                return
            if parsed.path.startswith("/assets/"):
                self._json(404, {"error": "not_found", "path": parsed.path})
                return
            if not self._authorize(
                parsed.path,
                required="admin" if parsed.path.startswith("/api/approvals") else "read",
            ):
                return
            if parsed.path == "/api/approvals":
                self._approvals(params)
                return
            if parsed.path == "/api/panels":
                self._json(
                    200,
                    [
                        {"id": panel, "hint": hint}
                        for panel, hint in PANEL_HINTS.items()
                    ],
                )
                return
            if parsed.path.startswith("/api/panels/"):
                panel = parsed.path.rsplit("/", 1)[-1]
                if panel not in PANEL_HINTS:
                    self._json(
                        404, {"error": "not_found", "path": parsed.path}
                    )
                    return
                if params.get("fixture") in {"1", "true", "yes"}:
                    self._json(200, _fixture(panel, params.get("as_of")))
                    return
                if panel == "market":
                    self._json(200, self.service.market_panel(_as_of(params)))
                    return
                if panel == "sector":
                    self._json(
                        200,
                        self.service.sector_panel(
                            _as_of(params),
                            name=params.get("sector") or None,
                        ),
                    )
                    return
                entity_id = params.get("entity_id", "")
                if not entity_id:
                    raise ValueError("entity_id is required for the stock panel")
                dashboard = self.service.stock_dashboard(
                    entity_id, _as_of(params)
                )
                if dashboard is None:
                    self._json(
                        200, _not_materialized(panel, entity_id=entity_id)
                    )
                else:
                    self._json(200, dashboard)
                return
            if parsed.path == "/api/entities":
                self._json(200, self.service.entity_index(_as_of(params)))
                return
            if parsed.path == "/api/as_of":
                entity_id = params.get("entity_id", "")
                limit = int(params["limit"]) if params.get("limit") else None
                offset = int(params.get("offset", "0"))
                rows = self.service.as_of_query(
                    entity_id,
                    _as_of(params),
                    mode=params.get("mode", "published"),
                    kind=params.get("kind"),
                    limit=limit,
                    offset=offset,
                )
                self._json(200, rows)
                return
            if parsed.path == "/api/theses":
                # The panel route is not the MCP boundary: it keeps its full
                # read, because the #492 page bound would otherwise truncate an
                # existing response body silently.
                self._json(
                    200,
                    [
                        thesis.model_dump(mode="json")
                        for thesis in self.service.store.list_theses(
                            as_of=_strict_as_of(params)
                        )
                    ],
                )
                return
            if parsed.path == "/api/forecasts":
                cut = _strict_as_of(params)
                rows = [
                    prediction.model_dump(mode="json")
                    for prediction in self.service.store.list_predictions(
                        thesis_id=params.get("thesis_id") or None,
                        as_of=cut,
                    )
                ]
                # An outcome is attached to the prediction row, but a reader at
                # a cut must not learn that it was realized later. The extra
                # field names the settlement instant only when it is inside the
                # cut; the console uses that, never `outcome_id` alone.
                for row in rows:
                    outcome_id = row.get("outcome_id")
                    if not outcome_id:
                        continue
                    outcome = self.service.store.get_outcome(str(outcome_id))
                    if outcome is not None and (cut is None or outcome.realized_at <= cut):
                        row["settled_at"] = outcome.realized_at.isoformat()
                    else:
                        # At an earlier cut the prediction is open, even if the
                        # store now knows its outcome. Clearing the id keeps
                        # the response honest instead of merely omitting the
                        # settlement date.
                        row["outcome_id"] = None
                self._json(200, rows)
                return
            if parsed.path == "/api/calibrate":
                self._json(200, self.service.calibrate(as_of=_strict_as_of(params)))
                return
            if parsed.path == "/api/brief":
                limit = int(params["limit"]) if params.get("limit") else 10
                self._json(
                    200,
                    self.service.brief(
                        params.get("entity_id", ""),
                        params.get("as_of"),
                        limit=limit,
                    ),
                )
                return
            if parsed.path == "/api/snapshot":
                entity_id = params.get("entity_id", "")
                if not entity_id:
                    raise ValueError("entity_id is required for a snapshot")
                self._json(
                    200, self.service.snapshot(entity_id, _as_of(params))
                )
                return
            self._json(404, {"error": "not_found", "path": parsed.path})
        except Exception as exc:  # noqa: BLE001 - local HTTP boundary
            self.metrics.record_error()
            code = (
                "invalid_request"
                if isinstance(exc, INVALID_REQUEST_ERRORS)
                else "request_failed"
            )
            # Stable code plus the id the client can quote; the exception text
            # stays local because it can name filesystem paths.
            self._json(400, {"error": code, "request_id": self.request_id})

    def _json(
        self,
        status: int,
        payload: Any,
        *,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        origin = _cors_origin(self.headers.get("Origin"))
        if origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if self.principal:
            self.send_header("X-Janus-Principal", self.principal)
        if self.request_id:
            self.send_header("X-Request-ID", self.request_id)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def make_server(
    store: Optional[JanusStore] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: Optional[str] = None,
    team_auth: Optional[TeamAuth] = None,
    approvals_enabled: Optional[bool] = None,
) -> ThreadingHTTPServer:
    if token is not None and team_auth is not None:
        raise ValueError("pass either token or team_auth, not both")
    service = JanusService(store or open_store(load_settings().database))
    if approvals_enabled is None:
        approvals_enabled = os.environ.get(
            "JANUS_MCP_WRITE_APPROVALS", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
    handler = type(
        "BoundJanusHandler",
        (JanusHandler,),
        {
            "service": service,
            "token": token,
            "team_auth": team_auth,
            "team_registry": team_auth.mcp_registry() if team_auth else None,
            "approvals_enabled": bool(approvals_enabled),
            "metrics": _Metrics(),
        },
    )
    return ThreadingHTTPServer((host, port), handler)


def serve(
    store: Optional[JanusStore] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: Optional[str] = None,
    team_auth: Optional[TeamAuth] = None,
) -> None:
    server = make_server(
        store, host=host, port=port, token=token, team_auth=team_auth
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
