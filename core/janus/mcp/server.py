from __future__ import annotations

import functools
import importlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ..config import load_settings
from ..memory.store import JanusStore, open_store
from .auth import AuthorizationError, Authorizer, authorizer_from_env
from .compat import SDK_DECODES_PERCENT, SDK_QUERY_TEMPLATES, decode_once
from .errors import public_error
from .limits import check_limit, check_offset
from .registry import load_registry
from .service import JanusService, _strict_time, materialize_hint
from .tenancy import (
    caller_store_path,
    isolation_enabled,
    record_server_start,
    resolve_caller,
)


def _server_class() -> Any:
    # Resolve the class at import time of the SDK, not at type-check time: mcp
    # 2.x keeps ``mcp.server.fastmcp`` as a stub that raises on import and
    # renames the class to ``MCPServer``, so a static
    # ``from mcp.server.fastmcp import FastMCP`` is an attr-defined error under
    # mypy once the dev extra carries mcp (#538 B2), and the obvious
    # ``type: ignore`` is an unused-ignore on a 1.x install. Both generations
    # are supported install paths; the probe has to answer whichever is
    # installed.
    try:
        fastmcp = importlib.import_module("mcp.server.fastmcp")
        FastMCP = fastmcp.__dict__["FastMCP"]
    except (ImportError, KeyError):
        try:
            from mcp.server.mcpserver import MCPServer
        except ImportError as exc:  # pragma: no cover - optional extra
            raise RuntimeError(
                "MCP support is optional. Install it with: uv sync --extra mcp"
            ) from exc
        return MCPServer
    return FastMCP


TOOLS = list(load_registry().names)

RESOURCES = [
    "janus://theses",
    "janus://forecasts",
    "janus://calibration",
    "janus://entities",
    "janus://market",
    "janus://sector",
    "janus://sector/{name}",
    "janus://stock",
    "janus://stock/{entity}",
    "janus://provenance",
    "janus://features",
]


#: Roots whose paths are stripped from an error payload: the configured home,
#: the store directory and the scenarios root, set by :func:`build_server`.
_ERROR_ROOTS: tuple[Path, ...] = (Path.home(),)


def set_error_roots(roots: Any) -> tuple[Path, ...]:
    """Record the configured roots so the sanitizer can name them as ``<path>``."""

    global _ERROR_ROOTS
    _ERROR_ROOTS = tuple(Path(root) for root in roots if root is not None)
    return _ERROR_ROOTS


def _guarded(function: Callable[..., Any]) -> Callable[..., Any]:
    """Turn any failure into a stable, path-free error payload.

    An authorization failure is returned verbatim (``to_dict`` already carries
    no path); everything else goes through :func:`public_error`, which keeps the
    real text in the DEBUG log and the caller on a stable code.
    """

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except AuthorizationError as exc:
            return {"error": exc.to_dict()}
        except Exception as exc:
            return public_error(exc, roots=_ERROR_ROOTS)

    return wrapper


def _guarded_json(function: Callable[..., str]) -> Callable[..., str]:
    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return function(*args, **kwargs)
        except AuthorizationError as exc:
            return json.dumps({"error": exc.to_dict()}, sort_keys=True)
        except Exception as exc:
            return json.dumps(public_error(exc, roots=_ERROR_ROOTS), sort_keys=True)

    return wrapper


def page_payload(
    rows: list[dict[str, Any]],
    limit: int,
    offset: int,
    *,
    has_more: Optional[bool] = None,
) -> dict[str, Any]:
    """Wrap one bounded page with the bounds that were applied (#422).

    A caller cannot otherwise tell "all 200 rows" from "the first 200 of 5,000":
    ``has_more`` is true exactly when the page came back full. A caller that
    knows better passes ``has_more`` — the cut entity list reads one row past
    the page, because a full page is not evidence of a next one (#531 B1).
    """

    return {
        "rows": rows,
        "limit": limit,
        "offset": offset,
        "returned": len(rows),
        "has_more": len(rows) == limit if has_more is None else has_more,
    }


#: Which tool continues each row-list resource (#493). A resource URI takes no
#: arguments, so a body that hits the bound has to name the tool that can page.
_RESOURCE_PAGE_TOOLS = {
    "janus://theses": "janus_thesis_list",
    "janus://forecasts": "janus_forecast_list",
}


def _paged_resource(
    uri: str,
    rows: list[dict[str, Any]],
    limit: int,
    *,
    requested_as_of: Optional[str] = None,
) -> str:
    """Serialise one bounded resource page that says it is a page (#493).

    The tools answer :func:`page_payload`; a resource body is not a tool
    response, so it carries its own ``uri`` and drops ``offset`` — a resource has
    no offset argument, and printing ``0`` would imply it had one. ``has_more``
    is true exactly when the page came back full, and only then do
    ``truncated``/``hint`` appear: a caller tests for the key, so a missing key
    must mean "nothing was cut", never "false".

    ``requested_as_of`` is echoed only when the URI named a cut (#530): a bare
    read has no request to report and must keep yesterday's bytes exactly.
    """

    page = page_payload(rows[:limit], limit=limit, offset=0)
    page.pop("offset")
    if requested_as_of is not None:
        page["requested_as_of"] = requested_as_of
    page["uri"] = uri
    if page["has_more"]:
        page["truncated"] = True
        page["hint"] = (
            f"call the {_RESOURCE_PAGE_TOOLS[uri]} tool with "
            f"offset={page['returned']} for the next page"
        )
    return json.dumps(page, default=str, sort_keys=True)


def build_server(
    store: Optional[JanusStore] = None,
    scenarios_root: Optional[Path] = None,
    authorizer: Optional[Authorizer] = None,
) -> Any:
    """Build the MCP server.

    The MCP dependency is optional (``uv sync --extra mcp``). Keeping the import
    lazy means the core library and CLI work without it.
    """

    server_class = _server_class()

    settings = load_settings()
    # Isolation decides *which* store this process opens (#575), once, before
    # any tool exists: a per-request choice would let one server write two
    # stores. An injected store wins, so tests and embedders keep their own.
    isolated = store is None and isolation_enabled()
    if isolated:
        caller = resolve_caller()
        store_path = caller_store_path(settings.home, caller.id)
        janus_store = open_store(store_path)
        record_server_start(janus_store, caller.id, store_path)
    else:
        janus_store = store or open_store(settings.database)
    service = JanusService(
        janus_store,
        scenarios_root=scenarios_root or Path.cwd(),
        authorizer=authorizer or authorizer_from_env(janus_store),
    )
    # An injected store is only asked for ``path`` when it has one: the branch
    # that never opens a store must not break an embedder's stand-in (#608 F2).
    store_file = getattr(janus_store, "path", ":memory:")
    set_error_roots(
        (
            settings.home,
            Path(settings.database).parent,
            Path(store_file).parent if store_file != ":memory:" else None,
            scenarios_root or Path.cwd(),
        )
    )
    server = server_class("janus")

    @server.tool()
    @_guarded
    def janus_version() -> Any:
        """Return the Janus version."""
        from janus import __version__

        service.require_read("janus_version")
        return __version__

    @server.tool()
    @_guarded
    def janus_as_of_query(
        entity_id: str,
        as_of: str,
        mode: str = "published",
        kind: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return observations published at or before ``as_of``.

        ``mode="observed"`` answers the same question on the ingest clock. The
        result is one bounded page: ``limit`` defaults to ``DEFAULT_LIMIT``,
        asking for more than ``MAX_LIMIT`` is refused rather than clamped, and
        the payload reports the ``limit``/``offset`` it applied, how many rows
        ``returned``, and whether ``has_more`` pages exist (#422).
        """
        page = check_limit(limit)
        start = check_offset(offset)
        rows = service.as_of_query(
            entity_id,
            as_of,
            mode=mode,
            kind=kind,
            limit=page,
            offset=start,
        )
        return page_payload(rows, page, start)

    @server.tool()
    @_guarded
    def janus_portfolio_budget(
        prices_csv: str,
        as_of: str,
        equity: float,
        forecasts: dict[str, float],
        drawdown_budget: float = 0.15,
        horizon_days: int = 20,
        confidence: float = 0.95,
        max_weight: float = 0.10,
        participation_rate: float = 0.10,
        shrinkage: float | str = 0.0,
        sector_of: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Spend one drawdown budget across the book and return the report.

        ``prices_csv`` is the long ``date,symbol,close,volume`` panel as text —
        not a path, because an MCP caller has no filesystem and a path argument
        would make this a file reader. The payload is ``BudgetReport.to_dict()``,
        the same bytes the CLI prints under ``--json`` and the same payload
        ``budget_hash`` covers. ``shrinkage`` is a number in ``[0, 1]`` or
        ``"auto"`` for the Ledoit-Wolf constant-correlation fit; any other
        string is refused by the module's ``BudgetInputError``.
        """
        return service.portfolio_budget(
            prices_csv=prices_csv,
            as_of=as_of,
            equity=equity,
            forecasts=forecasts,
            drawdown_budget=drawdown_budget,
            horizon_days=horizon_days,
            confidence=confidence,
            max_weight=max_weight,
            participation_rate=participation_rate,
            shrinkage=shrinkage,
            sector_of=sector_of,
        )

    @server.tool()
    @_guarded
    def janus_thesis_create(
        entity_id: str,
        statement: str,
        horizon: str,
        as_of: str,
        persona_id: Optional[str] = None,
        falsifiers: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Create a thesis with explicit falsifiers."""
        return service.create_thesis(
            entity_id=entity_id,
            statement=statement,
            horizon=horizon,
            as_of=as_of,
            persona_id=persona_id,
            falsifiers=falsifiers,
        )

    @server.tool()
    @_guarded
    def janus_thesis_list(
        limit: Optional[int] = None,
        offset: int = 0,
        as_of: Optional[str] = None,
    ) -> dict[str, Any]:
        """List theses as one bounded page, optionally at a cut (#422/#492/#529).

        ``limit`` defaults to ``DEFAULT_LIMIT``; asking for more than
        ``MAX_LIMIT`` is refused rather than clamped, and the payload reports
        the bounds it applied, how many rows ``returned``, and whether
        ``has_more`` pages exist. ``as_of`` is an ISO-8601 instant with a
        timezone: it selects the theses a reader at that cut could have written
        and is echoed as ``requested_as_of`` so the answer names its own cut.
        """
        # The service validates the bound itself; this call also orders the
        # refusal behind the scope check, and re-derives the values for the
        # envelope once the service has accepted them.
        rows = service.list_theses(limit=limit, offset=offset, as_of=as_of)
        page = check_limit(limit)
        start = check_offset(offset)
        payload = page_payload(rows, page, start)
        if as_of is not None:
            # The service parsed and validated it already; ``_strict_time`` is
            # the canonical UTC form, not a second, lenient reading.
            payload["requested_as_of"] = _strict_time(as_of).isoformat()
        return payload

    @server.tool()
    @_guarded
    def janus_thesis_transition(
        thesis_id: str,
        status: str,
        reason: str,
        evidence: list[str],
        as_of: str,
        transition_id: Optional[str] = None,
        expected_digest: Optional[str] = None,
    ) -> dict[str, Any]:
        """Append a cited, reversible thesis status transition."""
        return service.thesis_transition(
            thesis_id,
            status=status,
            reason=reason,
            evidence=evidence,
            as_of=as_of,
            transition_id=transition_id,
            expected_digest=expected_digest,
        )

    @server.tool()
    @_guarded
    def janus_thesis_status(thesis_id: str, as_of: str) -> dict[str, Any]:
        """Return the lifecycle status visible at an as-of time."""
        return service.thesis_status(thesis_id, as_of)

    @server.tool()
    @_guarded
    def janus_thesis_verify(thesis_id: str) -> dict[str, Any]:
        """Recompute a thesis lifecycle chain against the store."""
        return service.thesis_verify(thesis_id)

    @server.tool()
    @_guarded
    def janus_forecast_create(
        thesis_id: str,
        target: str,
        horizon: str,
        as_of: str,
        probability: float,
        model_version: str,
        features_hash: str,
        quantiles: Optional[dict[str, float]] = None,
    ) -> dict[str, Any]:
        """Record a forecast before the outcome is known."""
        return service.create_forecast(
            thesis_id=thesis_id,
            target=target,
            horizon=horizon,
            as_of=as_of,
            probability=probability,
            model_version=model_version,
            features_hash=features_hash,
            quantiles=quantiles,
        )

    @server.tool()
    @_guarded
    def janus_forecast_list(
        thesis_id: Optional[str] = None,
        as_of: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List forecasts, optionally for one thesis at one instant, as a page."""
        rows = service.list_forecasts(
            thesis_id=thesis_id, as_of=as_of, limit=limit, offset=offset
        )
        page = check_limit(limit)
        start = check_offset(offset)
        return page_payload(rows, page, start)

    @server.tool()
    @_guarded
    def janus_forecast_combine(
        thesis_id: str,
        as_of: str,
        horizon: Optional[str] = None,
        max_weight: float = 0.5,
        min_members: int = 2,
        min_history: int = 10,
        brier_floor: float = 0.01,
    ) -> dict[str, Any]:
        """Combine a thesis's open forecasts by inverse-Brier weight."""
        return service.combine_forecasts(
            thesis_id,
            as_of,
            horizon=horizon,
            max_weight=max_weight,
            min_members=min_members,
            min_history=min_history,
            brier_floor=brier_floor,
        )

    @server.tool()
    @_guarded
    def janus_forecast_settle(
        prediction_id: str,
        start_price: float,
        end_price: float,
        realized_at: str,
        source: str = "mcp",
    ) -> dict[str, Any]:
        """Settle a P(up) forecast against a start/end price pair."""
        return service.settle_forecast(
            prediction_id=prediction_id,
            start_price=start_price,
            end_price=end_price,
            realized_at=realized_at,
            source=source,
        )

    @server.tool()
    @_guarded
    def janus_review_debrief(
        prediction_id: str,
        features: dict[str, float],
        regime: Optional[str] = None,
        calibration: Optional[float] = None,
        lessons: str = "",
    ) -> dict[str, Any]:
        """Attribution, calibration, and lessons for a settled prediction."""
        return service.debrief(
            prediction_id=prediction_id,
            features=features,
            regime=regime,
            calibration=calibration,
            lessons=lessons,
        )

    @server.tool()
    @_guarded
    def janus_calibrate(as_of: Optional[str] = None) -> dict[str, Any]:
        """Calibration report over settled predictions, optionally at a cut.

        ``service.calibrate`` already cuts at ``as_of``; this wrapper names the
        instant it answered at (``as_of``) and echoes the request
        (``requested_as_of``), so two reads of the same report cannot disagree
        about which moment they describe (#534).
        """
        payload = service.calibrate(as_of=as_of)
        if as_of is not None:
            stamp = _strict_time(as_of)
            payload["as_of"] = stamp.isoformat()
            payload["requested_as_of"] = stamp.isoformat()
        return payload

    @server.tool()
    @_guarded
    def janus_entity_resolve(alias: str) -> dict[str, Any]:
        """Resolve a ticker, CIK, or name alias to one entity."""
        return service.resolve_entity(alias)

    @server.tool()
    @_guarded
    def janus_entity_show(entity_id: str) -> dict[str, Any]:
        """Show an entity with all aliases."""
        return service.get_entity(entity_id)

    @server.tool()
    @_guarded
    def janus_entity_list(
        limit: Optional[int] = None,
        offset: int = 0,
        as_of: Optional[str] = None,
    ) -> dict[str, Any]:
        """List entities in the graph, optionally at a cut, as one page (#492/#531).

        With ``as_of`` only entities with an observation published at or before
        that instant are named; the cut is echoed as ``requested_as_of``. The
        page is dense and ``has_more`` is measured past the page, so a dangling
        observation id cannot shorten it (#531 B1).
        """
        rows, more = service.list_entities_page(
            limit=limit, offset=offset, as_of=as_of
        )
        page = check_limit(limit)
        start = check_offset(offset)
        payload = page_payload(rows, page, start, has_more=more)
        if as_of is not None:
            payload["requested_as_of"] = _strict_time(as_of).isoformat()
        return payload

    @server.tool()
    @_guarded
    def janus_persona_list(
        limit: Optional[int] = None, offset: int = 0
    ) -> dict[str, Any]:
        """List stored personas and their weights as one bounded page (#492)."""
        rows = service.list_personas(limit=limit, offset=offset)
        page = check_limit(limit)
        start = check_offset(offset)
        return page_payload(rows, page, start)

    @server.tool()
    @_guarded
    def janus_beliefbench_run(
        scenarios_path: str, baseline: str = "always_up"
    ) -> dict[str, Any]:
        """Run a baseline over a BeliefBench scenario file."""
        return service.beliefbench(scenarios_path, baseline)

    @server.tool()
    @_guarded
    @_guarded
    def janus_counterfactual_replay(
        prediction_id: str,
        remove_evidence: Optional[list[str]] = None,
        persona_id: Optional[str] = None,
        feature_overrides: Optional[dict[str, float]] = None,
    ) -> dict[str, Any]:
        """Replay a decision with swapped evidence or persona."""
        return service.counterfactual_replay(
            prediction_id=prediction_id,
            remove_evidence=remove_evidence,
            persona_id=persona_id,
            feature_overrides=feature_overrides,
        )

    @server.tool()
    @_guarded
    def janus_persona_tournament(
        scenarios_path: str,
        seed: int = 7,
        bootstrap: int = 1000,
        confidence: float = 0.95,
    ) -> dict[str, Any]:
        """Compare all stored personas on one fixed scenario set."""
        return service.persona_tournament(
            scenarios_path,
            seed=seed,
            bootstrap=bootstrap,
            confidence=confidence,
        )

    @server.tool()
    @_guarded
    def janus_provenance_trace(observation_id: str) -> dict[str, Any]:
        """Resolve an observation to its citation and source span."""
        return service.provenance_trace(observation_id)

    @server.resource("janus://provenance")
    @_guarded_json
    def provenance_resource() -> str:
        return json.dumps(service.provenance_catalog(), default=str)

    @server.tool()
    @_guarded
    def janus_feature_catalog(as_of: str) -> dict[str, Any]:
        """Feature catalog visible at the required, timezone-aware ``as_of``."""
        return service.feature_catalog(as_of)

    @server.tool()
    @_guarded
    def janus_feature_entry(name: str, as_of: str, version: str = "v1", require_fresh: bool = False) -> dict[str, Any]:
        """One catalog entry at ``as_of``; unknown/deprecated/stale are typed refusals."""
        return service.feature_entry(name, as_of, version=version, require_fresh=require_fresh)

    @server.tool()
    @_guarded
    def janus_feature_values(entity_id: str, as_of: str, version: str = "v1", names: Optional[list[str]] = None) -> dict[str, Any]:
        """One materialized vector at ``as_of``; CLI payload shaped through the served-text boundary."""
        return service.feature_values(entity_id, as_of, version=version, names=names)

    @server.tool()
    @_guarded
    def janus_feature_history(entity_id: str, name: str, as_of: str, version: str = "v1", limit: Optional[int] = None, offset: int = 0) -> dict[str, Any]:
        """One feature's newest-first history at ``as_of``, with exact pagination."""
        return service.feature_history(entity_id, name, as_of, version=version, limit=limit, offset=offset)

    @server.tool()
    @_guarded
    def janus_retrieve_search(
        query: str,
        as_of: str,
        entity: Optional[str] = None,
        source: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search the point-in-time retrieval index for citable chunks.

        The index path is server-side configuration (``JANUS_RETRIEVAL_INDEX``)
        and no tool argument names a path. ``query`` must be non-empty; ``as_of``
        must be timezone-aware. The result is one bounded page with ``as_of``,
        ``hits``, ``limit``, ``offset``, ``returned`` and ``has_more``.
        """
        return service.retrieve_search(
            query,
            as_of,
            entity=entity,
            source=source,
            limit=limit,
            offset=offset,
        )

    @server.tool()
    @_guarded
    def janus_retrieve_cite(chunk_id: str, as_of: str) -> dict[str, Any]:
        """Cite the exact span of one retrieval chunk visible at ``as_of``.

        The required, timezone-aware cut refuses a chunk from a document whose
        availability is after it (``retrieval_document_not_visible``); an
        unknown chunk returns ``retrieval_chunk_not_found``.
        """
        return service.retrieve_cite(chunk_id, as_of)

    @server.tool()
    @_guarded
    def janus_consensus_surprise(
        entity_id: str,
        metric: str,
        period: str,
        actual: Any,
        as_of: str,
        kind: str = "estimate",
        mode: str = "published",
    ) -> dict[str, Any]:
        """Score an actual result against the latest consensus estimate at ``as_of``.

        ``as_of`` is required and timezone-aware; ``mode`` is ``published`` or
        ``observed``; ``actual`` must be a finite number (a bool, string, NaN or
        Infinity is ``consensus_input_invalid`` before any arithmetic). A key
        with no consensus at the cut is ``consensus_not_found``; disagreeing
        points on the same clock stamp are ``consensus_ambiguous``. The payload
        is ``Surprise.to_dict()`` through the served-text layer, with
        ``provenance: computed``; its domain fields match
        ``janus consensus surprise --json``.
        """
        return service.consensus_surprise(
            entity_id,
            metric,
            period,
            actual,
            as_of,
            kind=kind,
            mode=mode,
        )

    @server.tool()
    @_guarded
    def janus_consensus_latest(
        entity_id: str,
        as_of: str,
        mode: str = "published",
        metric: Optional[str] = None,
        kind: Optional[str] = None,
        period: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Latest consensus points at ``as_of`` as one bounded read page.

        ``as_of`` is required and timezone-aware; ``mode`` is ``published`` or
        ``observed``. No data is ``consensus_not_found``; same-stamp
        disagreement is ``consensus_ambiguous``; invalid input is
        ``consensus_input_invalid``. ``limit``/``offset`` refuse out-of-range
        values rather than clamping.
        """
        return service.consensus_latest(
            entity_id,
            as_of,
            mode=mode,
            metric=metric,
            kind=kind,
            period=period,
            limit=limit,
            offset=offset,
        )

    @server.tool()
    @_guarded
    def janus_consensus_revision(
        entity_id: str,
        metric: str,
        period: str,
        as_of: str,
        kind: str = "estimate",
        mode: str = "published",
    ) -> dict[str, Any]:
        """Latest consensus revision for one key, as ``Revision.to_dict()``.

        Calls the same core ``revision()`` as ``janus consensus revision --json``.
        Fewer than two points is ``consensus_history_insufficient``; ambiguous
        same-stamp points are ``consensus_ambiguous``.
        """
        return service.consensus_revision(
            entity_id,
            metric,
            period,
            as_of,
            kind=kind,
            mode=mode,
        )

    @server.tool()
    @_guarded
    def janus_transcript_turns(
        entity_id: str,
        as_of: str,
        mode: str = "published",
        speaker: Optional[str] = None,
        section: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Point-in-time transcript turns as one bounded read page.

        ``as_of`` is required and timezone-aware; ``mode`` is ``published`` or
        ``observed``; speaker/section filters are case-insensitive. A missing
        call at the cut is ``transcript_not_found``; a call with no matching
        turns is an empty page. Text is served through the served-text layer
        (format controls become U+FFFD, long fields are capped and named in
        ``truncated_fields``, with ``provenance: stored``), and no path argument
        is accepted.
        """
        return service.transcript_turns(
            entity_id,
            as_of,
            mode=mode,
            speaker=speaker,
            section=section,
            limit=limit,
            offset=offset,
        )

    @server.tool()
    @_guarded
    def janus_scenario_tree(
        entity_id: str,
        horizon: str,
        as_of: str,
        direction_probability: float,
        volatility: float = 0.02,
        trend: float = 0.0,
        evidence: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Generate a scenario tree whose probabilities sum to one."""
        return service.scenario_tree(
            entity_id=entity_id,
            horizon=horizon,
            as_of=as_of,
            direction_probability=direction_probability,
            volatility=volatility,
            trend=trend,
            evidence=evidence,
        )

    @server.tool()
    @_guarded
    def janus_quantile_forecast(
        returns: list[float], horizon: int = 1
    ) -> dict[str, Any]:
        """Return empirical 10/50/90 return quantiles and interval width."""
        return service.quantile_forecast(returns, horizon=horizon)

    @server.tool()
    @_guarded
    def janus_security_resolve(
        symbol: str, as_of: str, exchange: Optional[str] = None
    ) -> dict[str, Any]:
        """Resolve a symbol to its security master row at an as-of time."""
        return service.security_resolve(symbol, as_of, exchange=exchange)

    @server.tool()
    @_guarded
    def janus_universe_members(
        universe: str, as_of: str, limit: Optional[int] = None, offset: int = 0
    ) -> dict[str, Any]:
        """Return the point-in-time members of a universe as one bounded page."""
        rows = service.universe_members(
            universe, as_of, limit=limit, offset=offset
        )
        page = check_limit(limit)
        start = check_offset(offset)
        return page_payload(rows, page, start)

    @server.tool()
    @_guarded
    def janus_corporate_actions(
        security_id: Optional[str] = None, as_of: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """List corporate actions, optionally bounded by security and as-of."""
        return service.corporate_actions(security_id, as_of)

    @server.tool()
    @_guarded
    def janus_adjust_price(
        security_id: str, raw_price: float, as_of: str
    ) -> dict[str, Any]:
        """Return a split-adjusted price with an explicit adjustment basis."""
        return service.adjust_price(security_id, raw_price, as_of)

    @server.tool()
    @_guarded
    def janus_source_spans(
        observation_id: str, as_of: Optional[str] = None
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """List exact source spans attached to one observation, optionally at a cut.

        With ``as_of`` the observation must have been published at or before the
        cut; the answer names the cut as ``requested_as_of`` rather than a bare
        list, because a list has nowhere to report it (#532).
        """
        rows = service.source_spans(observation_id, as_of=as_of)
        if as_of is None:
            return rows
        stamp = _strict_time(as_of)
        return {
            "observation_id": observation_id,
            "spans": rows,
            "requested_as_of": stamp.isoformat(),
        }

    @server.tool()
    @_guarded
    def janus_source_citation(
        observation_id: str,
        span_id: Optional[str] = None,
        as_of: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return a citation, optionally refusing evidence published after ``as_of``.

        The cut is checked before the citation is built, and echoed as
        ``requested_as_of``; without it the payload is the old one, byte for
        byte (#533).
        """
        return service.source_citation(observation_id, span_id, as_of=as_of)

    @server.tool()
    @_guarded
    def janus_mcp_approval_list(as_of: Optional[str] = None) -> Any:
        """List write approvals, optionally as of a point in time (admin scope).

        A point-in-time read cuts a decision at ``decided_at`` and an execution
        at ``executed_at``, so a row decided later reads ``pending``; every row
        says which view answered (``view``: ``current``|``point_in_time``) and
        echoes the ``as_of`` it was read at (#503).
        """
        return service.list_approvals(as_of)

    @server.tool()
    @_guarded
    def janus_mcp_approval_decide(approval_id: str, decision: str) -> Any:
        """Approve or deny a pending write approval (admin scope)."""
        return service.decide_approval(approval_id, decision)

    @server.tool()
    @_guarded
    def janus_quality(
        entity_id: str, as_of: str, limit: int = 500, max_age_days: int = 7
    ) -> dict[str, Any]:
        """Run data-quality checks over one entity's newest as-of observations."""
        return service.quality_report(
            entity_id, as_of, limit=limit, max_age_days=max_age_days
        )

    @server.tool()
    @_guarded
    def janus_bundle_verify(path: str) -> dict[str, Any]:
        """Verify a research bundle's manifest, files, and embedded snapshot."""
        return service.bundle_verify(path)

    @server.tool()
    @_guarded
    def janus_leakage_fuzz(
        rows: list[dict[str, Any]],
        as_of: str,
        seed: int = 0,
        leaked: bool = False,
    ) -> dict[str, Any]:
        """Attack a point-in-time guard with future, restated, duplicate, and shuffled rows."""
        return service.leakage_fuzz(rows, as_of, seed=seed, leaked=leaked)

    @server.tool()
    @_guarded
    def janus_conformal(
        as_of: str,
        alpha: float = 0.1,
        min_calibration: int = 20,
        min_evaluation: int = 10,
    ) -> dict[str, Any]:
        """Split-conformal direction sets and intervals from settled forecasts."""
        return service.conformal_report(
            as_of,
            alpha=alpha,
            min_calibration=min_calibration,
            min_evaluation=min_evaluation,
        )

    @server.tool()
    @_guarded
    def janus_calibration_online(
        as_of: str,
        half_life_days: float = 90.0,
        min_effective: float = 10.0,
        drift_window_days: float = 180.0,
        drift_threshold: float = 0.05,
    ) -> dict[str, Any]:
        """Decay-weighted calibration and a recent-vs-reference drift alarm."""
        return service.online_calibration_report(
            as_of,
            half_life_days=half_life_days,
            min_effective=min_effective,
            drift_window_days=drift_window_days,
            drift_threshold=drift_threshold,
        )

    @server.tool()
    @_guarded
    def janus_calibration_drift(
        as_of: str,
        window_days: int = 30,
        baseline_days: int = 90,
        min_samples: int = 20,
        thresholds: Optional[dict[str, float]] = None,
        regime_map: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Calibration drift report with per-slice alerts, digest, and regime map."""
        return service.calibration_drift_report(
            as_of,
            window_days=window_days,
            baseline_days=baseline_days,
            min_samples=min_samples,
            thresholds=thresholds,
            regime_map=regime_map,
        )

    @server.tool()
    @_guarded
    def janus_liquidity(
        entity_id: str,
        as_of: str,
        window: int = 20,
        participation_rates: Optional[list[float]] = None,
        source: Optional[str] = None,
        max_staleness_days: int = 5,
    ) -> dict[str, Any]:
        """Compute as-of ADV, spread proxies, impact and position capacity."""
        return service.liquidity_profile(
            entity_id,
            as_of,
            window=window,
            participation_rates=participation_rates,
            source=source,
            max_staleness_days=max_staleness_days,
        )

    @server.tool()
    @_guarded
    def janus_casefile_export(
        entity_ids: list[str], as_of: str, limit: int = 50
    ) -> dict[str, Any]:
        """Return the frozen as-of research case file; no directory is written."""
        return service.casefile_export(entity_ids, as_of, limit=limit)

    def _entities_page(as_of: Optional[str]) -> str:
        service.require_resource("janus://entities")
        if as_of is None:
            return json.dumps(service.list_entities(), default=str)
        stamp = _strict_time(as_of)
        # A bare read has always been a list; a cut names itself, so it answers
        # with the list plus its request rather than a bare array (#531).
        return service.dump_json(
            {
                "entities": service.list_entities(as_of=stamp),
                "requested_as_of": stamp.isoformat(),
            }
        )

    def _theses_page(as_of: Optional[str]) -> str:
        service.require_resource("janus://theses")
        # The service applies the cut before its page (#529); the echo names the
        # request, never the store's clock.
        rows = service.list_theses(as_of=as_of)
        requested = None if as_of is None else _strict_time(as_of).isoformat()
        return _paged_resource(
            "janus://theses", rows, check_limit(None), requested_as_of=requested
        )

    def _forecasts_page(as_of: Optional[str]) -> str:
        service.require_resource("janus://forecasts")
        stamp = None if as_of is None else _strict_time(as_of)
        rows = service.list_forecasts(as_of=stamp)
        return _paged_resource(
            "janus://forecasts",
            rows,
            check_limit(None),
            requested_as_of=None if stamp is None else stamp.isoformat(),
        )

    def _calibration_page(as_of: Optional[str]) -> str:
        service.require_resource("janus://calibration")
        payload = service.calibrate(as_of=as_of)
        if as_of is not None:
            stamp = _strict_time(as_of)
            payload["as_of"] = stamp.isoformat()
            payload["requested_as_of"] = stamp.isoformat()
        return json.dumps(payload, default=str)

    def _features_catalog(as_of: Optional[str]) -> str:
        """Feature catalog resource: bare read = now, ``?as_of=`` is strict."""

        service.require_resource("janus://features")
        return service.dump_json(service.feature_catalog(_panel_stamp(as_of)))

    def _panel_stamp(as_of: Optional[str]) -> datetime:
        """The caller's instant on a panel read, or now when the URI had none.

        A resource URI is caller-built, so a naive stamp is a mistake, not a
        timezone to guess: ``_strict_time`` refuses it, while the tool surface
        keeps its lenient ``_parse_time`` (#451 decision 1).
        """

        return datetime.now(timezone.utc) if as_of is None else _strict_time(as_of)

    def _panel_json(as_of: Optional[str], payload: dict[str, Any]) -> str:
        """Dump a panel; a default read does not echo the clock as a request.

        Without ``as_of`` the payload must be byte-identical to today's, so the
        implicit "now" is not echoed as ``requested_as_of`` (#451 AC2/AC4).
        """

        if as_of is None:
            payload.pop("requested_as_of", None)
        return service.dump_json(payload)

    def _market_panel(as_of: Optional[str]) -> str:
        service.require_resource("janus://market")
        return _panel_json(as_of, service.market_panel(_panel_stamp(as_of)))

    def _sector_board(as_of: Optional[str]) -> str:
        """The whole sector board as of the read instant (``None`` = now)."""

        service.require_resource("janus://sector")
        return _panel_json(as_of, service.sector_panel(_panel_stamp(as_of)))

    def _sector_panel(name: str, as_of: Optional[str]) -> str:
        service.require_resource("janus://sector/{name}")
        # The SDK decodes a template parameter once on 2.x and not at all on
        # 1.x; ``decode_once`` makes the total exactly one on both (#451 F1).
        decoded = decode_once(name, sdk_decodes=SDK_DECODES_PERCENT)
        return _panel_json(
            as_of, service.sector_panel(_panel_stamp(as_of), name=decoded)
        )

    def _stock_panel(entity: str, as_of: Optional[str]) -> str:
        service.require_resource("janus://stock/{entity}")
        decoded = decode_once(entity, sdk_decodes=SDK_DECODES_PERCENT)
        return _panel_json(
            as_of, service.stock_panel(decoded, _panel_stamp(as_of))
        )

    @server.resource("janus://stock")
    @_guarded_json
    def stock_resource() -> str:
        # The bare form cannot answer: a stock dashboard is one entity's vector.
        # Say which template does, instead of returning a blank payload.
        service.require_resource("janus://stock")
        return service.dump_json(
            {
                "status": "not_materialized",
                "panel": "stock",
                "template": "janus://stock/{entity}",
                "hint": "read janus://stock/{entity} for one entity, e.g. "
                "janus://stock/NVDA; the vector is written by "
                + materialize_hint("NVDA"),
            }
        )

    if SDK_QUERY_TEMPLATES:
        # ``mcp`` 2.x: the instant rides in the query, and the template matcher
        # still matches the bare URI, so the classic reads are unchanged.
        @server.resource("janus://theses{?as_of}")
        @_guarded_json
        def theses_resource(as_of: Optional[str] = None) -> str:
            return _theses_page(as_of)

        @server.resource("janus://forecasts{?as_of}")
        @_guarded_json
        def forecasts_resource(as_of: Optional[str] = None) -> str:
            return _forecasts_page(as_of)

        @server.resource("janus://entities{?as_of}")
        @_guarded_json
        def entities_resource(as_of: Optional[str] = None) -> str:
            return _entities_page(as_of)

        @server.resource("janus://calibration{?as_of}")
        @_guarded_json
        def calibration_resource(as_of: Optional[str] = None) -> str:
            return _calibration_page(as_of)

        @server.resource("janus://market{?as_of}")
        @_guarded_json
        def market_resource(as_of: Optional[str] = None) -> str:
            return _market_panel(as_of)

        @server.resource("janus://sector{?as_of}")
        @_guarded_json
        def sector_resource(as_of: Optional[str] = None) -> str:
            return _sector_board(as_of)

        @server.resource("janus://sector/{name}{?as_of}")
        @_guarded_json
        def sector_named_resource(name: str, as_of: Optional[str] = None) -> str:
            return _sector_panel(name, as_of)

        @server.resource("janus://stock/{entity}{?as_of}")
        @_guarded_json
        def stock_named_resource(entity: str, as_of: Optional[str] = None) -> str:
            return _stock_panel(entity, as_of)

        @server.resource("janus://features{?as_of}")
        @_guarded_json
        def features_resource(as_of: Optional[str] = None) -> str:
            return _features_catalog(as_of)
    else:
        # 1.x cannot compile ``{?as_of}``: these stay queryless, and a client
        # that appends one gets an unknown-resource error rather than a page
        # that silently ignores the instant (docs/MCP.md says so).
        @server.resource("janus://theses")
        @_guarded_json
        def theses_resource_v1() -> str:
            return _theses_page(None)

        @server.resource("janus://forecasts")
        @_guarded_json
        def forecasts_resource_v1() -> str:
            return _forecasts_page(None)

        @server.resource("janus://entities")
        @_guarded_json
        def entities_resource_v1() -> str:
            return _entities_page(None)

        @server.resource("janus://calibration")
        @_guarded_json
        def calibration_resource_v1() -> str:
            return _calibration_page(None)

        @server.resource("janus://market")
        @_guarded_json
        def market_resource_v1() -> str:
            return _market_panel(None)

        @server.resource("janus://sector")
        @_guarded_json
        def sector_resource_v1() -> str:
            # No query template, so this URI cannot name an instant: the newest
            # materialized board is the only reading the store alone fixes,
            # rather than the clock at the moment of the call (#451).
            service.require_resource("janus://sector")
            return _panel_json(None, service.sector_panel(None))

        @server.resource("janus://sector/{name}")
        @_guarded_json
        def sector_named_resource_v1(name: str) -> str:
            return _sector_panel(name, None)

        @server.resource("janus://stock/{entity}")
        @_guarded_json
        def stock_named_resource_v1(entity: str) -> str:
            return _stock_panel(entity, None)

        @server.resource("janus://features")
        @_guarded_json
        def features_resource_v1() -> str:
            return _features_catalog(None)

    return server


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()
