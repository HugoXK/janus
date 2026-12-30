from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shlex
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional, cast

import pandas as pd

from ..analysis.dashboards import (
    build_market_dashboard,
    build_sector_dashboard,
    build_stock_dashboard,
)
from ..analysis.feature_store import FeatureStore
from ..analysis.panel_features import MARKET_PANEL_ENTITY, SECTOR_PANEL_ENTITY
from ..eval.baselines import ConstantBaseline, RandomBaseline
from ..eval.beliefbench import BeliefBench, Scenario, ScenarioResult
from ..eval.bundle import verify_bundle
from ..eval.leakage import (
    TemporalRow,
    fuzz_temporal_guard,
    leaky_guard,
    published_guard,
)
from ..forecast.calibration_service import CalibrationService
from ..forecast.ledger import PredictionLedger
from ..forecast.quantile_coverage import validate_quantiles
from ..forecast.settlement import DirectionOutcomeResolver, SettlementService
from ..memory.models import Observation, ObservationKind
from ..memory.store import JanusStore
from ..review.debrief import debrief_prediction
from ..thesis.tracker import ThesisTracker
from .auth import AuthorizationError, Authorizer
from .limits import (
    PathOutsideRoot,
    check_file_size,
    check_limit,
    check_offset,
    load_limits,
)
from .text import serve, scrub_tree


def _member_key(model_version: str, horizon: str) -> str:
    """The stack member is one ``(model, horizon)`` pair, not one model.

    A model routinely forecasts several horizons of the same thesis. Keying the
    stack by ``model_version`` alone made those collide, so the tool answered
    ``duplicate member`` (or, with ``--horizon``, fell under ``min_members``)
    for the normal case. The Brier history is keyed the same way, so a model's
    calibration is measured per horizon instead of pooled across them.
    """

    return f"{model_version}:{horizon}"


# The three forecast families the stack adapter can name. The ledger has no
# family column, so the row shape decides: a row that carries quantiles is the
# quantile family, a regime-conditioned model version is the regime family, and
# everything else is a plain logistic direction forecast. A family with no row
# is named in the report rather than silently skipped, so a thesis that only
# ever carried one model cannot look like a three-family ensemble.
FORECAST_FAMILIES = ("logistic", "quantile", "regime")

#: Server-side only: the retrieval MCP tools never accept an index path (#923).
RETRIEVAL_INDEX_ENV = "JANUS_RETRIEVAL_INDEX"


def _forecast_family(prediction: Any) -> str:
    """Classify one prediction row into :data:`FORECAST_FAMILIES`."""

    if getattr(prediction, "quantiles", None):
        return "quantile"
    version = (getattr(prediction, "model_version", "") or "").lower()
    if "regime" in version:
        return "regime"
    return "logistic"


def _family_report(
    payload: dict[str, Any],
    family_rows: dict[str, list[str]],
    family_unusable: dict[str, list[str]],
    thesis_id: str,
    stamp: datetime,
) -> dict[str, list[dict[str, Any]]]:
    """Name which families contributed to the stack and why the rest did not."""

    member_family = {
        member["member"]: member.get("family", "") for member in payload["members"]
    }
    excluded_by_family: dict[str, list[str]] = {name: [] for name in FORECAST_FAMILIES}
    for entry in payload.get("excluded", []):
        family = entry.get("family", "")
        if family in excluded_by_family:
            excluded_by_family[family].append(
                f"{entry['member']} was excluded ({entry['reason']})"
            )

    contributed: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for family in FORECAST_FAMILIES:
        names = sorted(
            member for member, name in member_family.items() if name == family
        )
        if names:
            contributed.append({"family": family, "members": names})
            continue
        if not family_rows[family]:
            reason = (
                f"no open {family} prediction for thesis {thesis_id} at or "
                f"before {stamp.isoformat()}"
            )
        else:
            details = family_unusable[family] + excluded_by_family[family]
            reason = (
                "; ".join(details)
                if details
                else "its open prediction did not enter the stack"
            )
        missing.append({"family": family, "reason": reason})
    return {"contributed": contributed, "missing": missing}


def _parse_time(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    else:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


#: Feature-store entities that carry the dashboard inputs (#52).
#:
#: A dashboard resource is a read over one materialized feature vector, not a
#: live computation: ``janus features materialize --from-store`` writes the
#: inputs at an ``as_of`` and this module only validates them and shapes the
#: contract. The ids are defined beside the builders in
#: ``analysis.panel_features`` so the write side and the read side cannot drift.

#: The bound that makes ``FeatureStore.snapshot``'s ``as_of <= ?`` clause select
#: the newest materialization, for a panel read that names no instant (#451).
#: A URI without a query parameter cannot say *when*, so asking the clock would
#: make the same read answer two different questions a second apart; the newest
#: board is the only meaning the store alone determines.
_NEWEST_AS_OF = datetime.max.replace(tzinfo=timezone.utc)

_MARKET_PANEL_REQUIRED = ("regime", "breadth", "volatility", "indices")
_SECTOR_ROW_FIELDS = (
    "sector",
    "relative_return_63d",
    "rs_ratio",
    "rs_momentum",
    "quadrant",
    "breadth",
)
_SECTOR_ROW_NUMBERS = ("relative_return_63d", "rs_ratio", "rs_momentum", "breadth")

#: A panel identity ends up in two places that a newline can poison: a shell
#: command line (``materialize_hint``) and a JSON field the MCP client renders.
#: A resource URI is attacker-chosen, so the charset is closed rather than
#: escaped: no whitespace, no quotes, no shell metacharacters. The colon is
#: here for ``panel:market`` and nothing else.
_PANEL_ENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

#: A sector *name* is not an id: it is a display label compared against the
#: rows the feature vector publishes, and real sector taxonomies use spaces
#: ("Health Care"). It never reaches a shell command line — the hint names
#: ``panel:sector`` — so the space is allowed; a control character, a quote, a
#: double space, or a leading/trailing space is not (#437 B2).
_PANEL_SECTOR_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:&-]{0,63}")


def _panel_entity(value: str, *, label: str) -> str:
    """Refuse an identifier that would have to be quoted to be safe.

    Returns the value so callers can write ``entity_id = _panel_entity(...)``
    without a separate assignment, and raises ``ValueError`` naming both the
    argument and what it received, so the refusal is actionable from the
    message alone.
    """

    if not isinstance(value, str) or not _PANEL_ENTITY.fullmatch(value):
        raise ValueError(
            f"{label} must match [A-Za-z0-9][A-Za-z0-9._:-]{{0,63}}, got {value!r}"
        )
    return value


def _panel_sector_name(value: str, *, label: str) -> str:
    """Refuse a sector name that is not a printable label, and return it.

    The same shape as :func:`_panel_entity` so both refusals read the same way;
    the difference is the space, which the rows the vector publishes really do
    contain.

    A ``%`` is refused *by name* before the charset check (#451 R1): it is the
    URI escape marker, so a label such as ``50% Growth`` cannot be addressed
    through ``janus://sector/{name}`` without deciding whether its escape
    sequence is decoded twice. The whole panel stays readable at
    ``janus://sector``. ``%`` is deliberately not added to the charset.
    """

    if isinstance(value, str) and "%" in value:
        raise ValueError(
            f"{label} {value!r} contains '%', which is the URI escape marker; "
            "it is not addressable by name — read the whole panel at "
            "janus://sector instead"
        )
    if (
        not isinstance(value, str)
        or not _PANEL_SECTOR_NAME.fullmatch(value)
        or value != value.strip()
        or "  " in value
    ):
        raise ValueError(
            f"{label} must match [A-Za-z0-9][A-Za-z0-9 ._:&-]{{0,63}} with no "
            f"leading, trailing or repeated space, got {value!r}"
        )
    return value


def materialize_hint(entity_id: str) -> str:
    """The command that writes the missing panel vector, with its id filled in."""

    # The id is validated at every entry point, but this line is handed to a
    # human to paste, so it is quoted and cannot wrap: belt and braces.
    quoted = shlex.quote(_panel_entity(entity_id, label="entity id"))
    return (
        f"janus features materialize --entity-id {quoted} --as-of <iso8601> "
        "(--features <file.json> | --from-store)"
    )


def _with_requested_as_of(
    payload: dict[str, Any], requested: datetime, selected: str
) -> dict[str, Any]:
    """Echo the request instant beside the selected vector stamp when they differ.

    A panel read answers with the stamp it actually used (the vector's own
    instant), which is the only reproducible bytes; the caller's instant is a
    separate fact and is echoed as ``requested_as_of`` so the two cannot be
    confused (#451 AC1/AC5).
    """

    chosen = datetime.fromisoformat(selected)
    if requested.astimezone(timezone.utc) != chosen.astimezone(timezone.utc):
        payload["requested_as_of"] = requested.astimezone(timezone.utc).isoformat()
    return payload


def _not_materialized(
    panel: str,
    *,
    entity_id: str,
    as_of: datetime,
    requested_as_of: Optional[datetime] = None,
    **extra: Any,
) -> dict[str, Any]:
    """An explicit missing-data answer, never a blank payload.

    ``as_of`` is the stamp the answer is about: the selected vector's instant
    when one exists (an unknown sector), or the request instant when there is
    no vector to echo. ``requested_as_of`` is added only when the caller named
    a different instant.
    """

    payload: dict[str, Any] = {
        "status": "not_materialized",
        "panel": panel,
        "entity_id": entity_id,
        "as_of": as_of.isoformat(),
        "hint": materialize_hint(entity_id),
        **extra,
    }
    if requested_as_of is not None and requested_as_of != as_of:
        payload["requested_as_of"] = requested_as_of.astimezone(timezone.utc).isoformat()
    return serve(payload, "computed")


def _panel_number(panel: str, field: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{panel} panel feature {field!r} must be a finite number, "
            f"got {type(value).__name__}"
        )
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        raise ValueError(f"{panel} panel feature {field!r} must be finite")
    return number


def _panel_numbers(panel: str, name: str, value: Any) -> dict[str, float]:
    """Validate one dashboard grid: an object of finite numbers, not blanks."""

    if not isinstance(value, dict) or not value:
        raise ValueError(
            f"{panel} panel feature {name!r} must be a non-empty object of numbers"
        )
    return {
        str(key): _panel_number(panel, f"{name}.{key}", entry)
        for key, entry in value.items()
    }


def _strict_time(value: datetime | str) -> datetime:
    """Point-in-time argument that refuses a naive timestamp.

    ``_parse_time`` coerces a naive value to UTC because historical readers are
    lenient there. The calibration dashboard, the manual recalibration and the
    panel resource templates are caller-facing surfaces, and a naive stamp there
    silently answers a different question, so they fail closed instead. An
    unparseable value names the argument and the expected form rather than
    leaking ``datetime``'s own wording (#451 AC3).
    """

    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                "as_of must be an ISO 8601 timestamp with a timezone, "
                f"e.g. 2026-01-02T00:00:00Z; got {value!r}"
            ) from exc
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise ValueError("as_of must be timezone-aware")
    return stamp.astimezone(timezone.utc)


class RegimeMapError(ValueError):
    """A caller-supplied regime map is malformed or names an unknown prediction."""

    code = "invalid_regime_map"


class TemporalVisibilityError(ValueError):
    """A read named a cut before the evidence it would hand back.

    Carries a stable ``code`` so the MCP error payload says which rule refused
    (``observation_not_visible_at_cut`` for spans, ``evidence_published_after_cut``
    for citations) instead of a generic ``internal_error`` (#532/#533).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class RetrievalToolError(ValueError):
    """A retrieval MCP tool refused for a stable, documented reason (#923).

    ``retrieval_index_unavailable`` names an unconfigured index rather than an
    empty result; ``retrieval_chunk_not_found`` is the cite lookup miss. A
    corrupt or missing configured index reuses ``IndexFormatError``'s
    ``retrieval_index_invalid`` code.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ConsensusToolError(ValueError):
    """A consensus MCP tool refused for a stable, documented reason (#935).

    ``consensus_input_invalid`` covers naive/unparseable ``as_of``, an unknown
    ``mode``/``kind``, empty identifiers and a non-finite or non-numeric
    ``actual``; ``consensus_not_found`` is the empty read and
    ``consensus_ambiguous`` the same-instant contradiction. Mirrors
    ``RetrievalToolError`` so the MCP boundary reports the code instead of
    ``internal_error``.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TranscriptToolError(ValueError):
    """A transcript MCP tool refused for a stable, documented reason (#936).

    ``transcript_input_invalid`` covers naive/unparseable ``as_of``, an unknown
    ``mode``, empty identifiers and non-string filters; ``transcript_not_found``
    is the missing-call read (a matching call with no filtered turns is a
    legitimate empty page). Mirrors ``ConsensusToolError`` so the MCP boundary
    reports the code instead of ``internal_error``.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class FeatureToolError(ValueError):
    """A feature MCP tool refused with a stable code (#965)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class CasefileToolError(ValueError):
    """A case-file MCP tool refused with a stable code (#1151)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _feature_time(value: str | datetime) -> datetime:
    """Required timezone-aware cut for the feature read tools (#965)."""

    if not isinstance(value, (str, datetime)):
        raise FeatureToolError("feature_input_invalid", "as_of must be an ISO 8601 timestamp with a timezone")
    try:
        return _strict_time(value)
    except ValueError as exc:
        raise FeatureToolError("feature_input_invalid", str(exc)) from exc


def _feature_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FeatureToolError("feature_input_invalid", f"{label} must be a non-empty string")
    return value


def _dump(model: Any) -> dict[str, Any]:
    """A model as JSON, with each string leaf scrubbed of format controls.

    No provenance marker here: a write's return value is not a served record,
    and the marker is added by the read method that serves one (#495 AC4).
    """

    return scrub_tree(model.model_dump(mode="json"))


def _price_field(value: dict[str, Any], *names: str) -> Any:
    """Pick the first present alias from an OHLCV observation payload."""

    for name in names:
        if value.get(name) is not None:
            return value[name]
    return None


def _quantile_center(quantiles: dict[str, float]) -> Optional[float]:
    """Return the 0.5 quantile, tolerating ``"0.5"`` and ``"0.50"`` keys."""

    for key, value in quantiles.items():
        try:
            level = float(key)
        except (TypeError, ValueError):
            continue
        if abs(level - 0.5) <= 1e-9 and value is not None:
            return float(value)
    return None


def _realized_return(realized: dict[str, Any]) -> Optional[float]:
    """Read a realized return, either explicit or from start/end prices."""

    if realized.get("return") is not None:
        try:
            return float(realized["return"])
        except (TypeError, ValueError):
            return None
    try:
        start = float(realized["start_price"])
        end = float(realized["end_price"])
    except (KeyError, TypeError, ValueError):
        return None
    if start <= 0.0:
        return None
    return (end - start) / start


class JanusService:
    """The transport-independent surface behind MCP and the CLI.

    ``authorizer`` is optional for backwards compatibility with the trusted
    local CLI, but the MCP server always supplies one. When it is present,
    every tool and resource checks its declared scope here, so calling the
    service directly cannot bypass the FastMCP wrapper.
    """

    def __init__(
        self,
        store: JanusStore,
        scenarios_root: Optional[Path] = None,
        authorizer: Optional[Authorizer] = None,
        bundle_root: Optional[Path] = None,
    ) -> None:
        self.store = store
        self.scenarios_root = scenarios_root
        self.authorizer = authorizer
        self.bundle_root = bundle_root

    # ------------------------------------------------------------------
    # Scoped access
    # ------------------------------------------------------------------
    def require_read(self, tool: str) -> None:
        if self.authorizer is not None:
            self.authorizer.require_read(tool)

    def require_resource(self, uri: str) -> None:
        if self.authorizer is not None:
            self.authorizer.require_resource(uri)

    def _write(
        self, tool: str, arguments: dict[str, Any], action: Callable[[], Any]
    ) -> Any:
        if self.authorizer is None:
            return action()
        return self.authorizer.authorize_write(tool, arguments, action)

    def list_approvals(self, as_of: str | datetime | None = None) -> list[dict[str, Any]]:
        if self.authorizer is None:
            raise AuthorizationError(
                "scope_denied", "approvals require a scoped authorizer"
            )
        # A point-in-time read fails closed on the argument: a naive stamp would
        # otherwise be read as UTC and answer a different question (#503 AC6).
        stamp = _strict_time(as_of) if as_of is not None else None
        if stamp is not None and stamp > datetime.now(timezone.utc):
            raise ValueError("as_of must not be in the future")
        rows = self.authorizer.list_approvals(stamp)
        view = "current" if stamp is None else "point_in_time"
        for row in rows:
            row["view"] = view
            row["as_of"] = stamp.isoformat() if stamp is not None else None
        return rows

    def decide_approval(self, approval_id: str, decision: str) -> dict[str, Any]:
        if self.authorizer is None:
            raise AuthorizationError(
                "scope_denied", "approvals require a scoped authorizer"
            )
        return self.authorizer.decide(approval_id, decision)

    def as_of_query(
        self,
        entity_id: str,
        as_of: str | datetime,
        *,
        mode: str = "published",
        kind: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[dict[str, Any]]:
        self.require_read("janus_as_of_query")
        # Bounded here, not only in the wrapper: a caller that reaches the
        # service directly still gets a page and a typed refusal (#422). The
        # limits are read per call so an operator can change them without a
        # restart of the process that holds the record.
        page = check_limit(limit)
        start = check_offset(offset)
        observation_kind = ObservationKind(kind) if kind else None
        rows = self.store.query_observations_as_of(
            entity_id,
            _parse_time(as_of),
            kind=observation_kind,
            mode=mode,
            limit=page,
            offset=start,
            newest_first=newest_first,
        )
        return serve([_dump(row) for row in rows], "stored")

    def portfolio_budget(
        self,
        *,
        prices_csv: str,
        as_of: str | datetime,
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
        """Return the risk-budget report as the same payload `--json` prints.

        The panel arrives as CSV text rather than a path: an MCP caller has no
        filesystem, and a path argument would turn a read tool into an arbitrary
        file reader. Everything else is the CLI's call, unchanged — this method
        must not grow arithmetic of its own. ``shrinkage`` passes through as a
        number in ``[0, 1]`` or ``"auto"``; invalid values raise
        ``BudgetInputError`` from the module, never silently become ``0``.
        """

        self.require_read("janus_portfolio_budget")
        from ..analysis.factors import FactorInputError, load_panel_csv
        from ..portfolio.risk_budget import budget_payload, risk_budget

        try:
            panel, volumes = load_panel_csv(io.StringIO(prices_csv))
        except FactorInputError as exc:
            raise ValueError(f"prices_csv: {exc}") from exc
        # Any string other than "auto" is passed through unchanged so the
        # module's BudgetInputError names the allowed values (never silently 0).
        shrinkage_arg: float | Literal["auto"]
        if shrinkage == "auto":
            shrinkage_arg = "auto"
        else:
            shrinkage_arg = cast(float, shrinkage)
        report = risk_budget(
            forecasts,
            panel,
            volumes=volumes,
            as_of=_parse_time(as_of),
            equity=equity,
            drawdown_budget=drawdown_budget,
            horizon_days=horizon_days,
            confidence=confidence,
            max_weight=max_weight,
            participation_rate=participation_rate,
            shrinkage=shrinkage_arg,
            sector_of=sector_of,
        )
        return serve(
            {**budget_payload(report), "budget_hash": report.budget_hash},
            "computed",
        )

    def create_thesis(
        self,
        *,
        entity_id: str,
        statement: str,
        horizon: str,
        as_of: str | datetime,
        persona_id: Optional[str] = None,
        assumptions: Optional[list[str]] = None,
        catalysts: Optional[list[str]] = None,
        risks: Optional[list[str]] = None,
        falsifiers: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "entity_id": entity_id,
            "statement": statement,
            "horizon": horizon,
            "as_of": as_of,
            "persona_id": persona_id,
            "assumptions": assumptions,
            "catalysts": catalysts,
            "risks": risks,
            "falsifiers": falsifiers,
        }
        return self._write(
            "janus_thesis_create",
            arguments,
            lambda: self._create_thesis(**arguments),
        )

    def _create_thesis(
        self,
        *,
        entity_id: str,
        statement: str,
        horizon: str,
        as_of: str | datetime,
        persona_id: Optional[str] = None,
        assumptions: Optional[list[str]] = None,
        catalysts: Optional[list[str]] = None,
        risks: Optional[list[str]] = None,
        falsifiers: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        thesis = ThesisTracker(self.store).create(
            entity_id=entity_id,
            statement=statement,
            horizon=horizon,
            as_of=_parse_time(as_of),
            persona_id=persona_id,
            assumptions=assumptions,
            catalysts=catalysts,
            risks=risks,
            falsifiers=falsifiers,
        )
        return _dump(thesis)

    def feature_catalog(self, as_of: str | datetime) -> dict[str, Any]:
        """The feature catalog as it stood at the required, timezone-aware cut.

        One implementation for the ``janus_feature_catalog`` tool, the
        ``janus://features`` resource and ``janus features catalog``: the
        catalog's own visibility rule (recorded at or before the cut, not yet
        deprecated) is not reimplemented here. The cut is strict because a
        catalog view is defined by its instant; a naive or unparseable stamp is
        refused by name rather than read as UTC. The MCP response passes through
        the served-text layer (`provenance: stored`).
        """

        self.require_read("janus_feature_catalog")
        from ..analysis.feature_catalog import FeatureCatalog

        return serve(
            FeatureCatalog(self.store).catalog(_feature_time(as_of)), "stored"
        )

    def feature_entry(self, name: str, as_of: str | datetime, version: str = "v1", require_fresh: bool = False) -> dict[str, Any]:
        """One catalog entry at the required as-of cut (#965); CLI payload, shaped for MCP."""

        self.require_read("janus_feature_entry")
        from ..analysis.feature_catalog import FeatureCatalog

        entry_name = _feature_text(name, "name")
        entry_version = _feature_text(version, "version")
        stamp = _feature_time(as_of)
        return serve(
            FeatureCatalog(self.store).show(
                entry_name, stamp, version=entry_version, require_fresh=require_fresh
            ),
            "stored",
        )

    def feature_values(self, entity_id: str, as_of: str | datetime, version: str = "v1", names: Optional[list[str]] = None) -> dict[str, Any]:
        """One materialized vector at the required cut (#966); CLI payload, shaped for MCP.

        A missing vector or an absent requested name is ``feature_not_materialized``;
        ``names`` is trimmed, deduplicated and blanks ignored (empty list reads all).
        """

        self.require_read("janus_feature_values")
        from ..analysis.feature_store import FeatureStore

        entity = _feature_text(entity_id, "entity_id")
        feature_version = _feature_text(version, "version")
        stamp = _feature_time(as_of)
        wanted: Optional[list[str]] = None
        if names is not None:
            if not isinstance(names, (list, tuple)):
                raise FeatureToolError("feature_input_invalid", "names must be a list of feature names")
            cleaned: list[str] = []
            for name in names:
                if not isinstance(name, str):
                    raise FeatureToolError("feature_input_invalid", "names must contain only feature name strings")
                text = name.strip()
                if text and text not in cleaned:
                    cleaned.append(text)
            wanted = cleaned or None
        snapshot = FeatureStore(self.store).snapshot(entity, stamp, names=wanted, version=feature_version)
        if snapshot is None:
            raise FeatureToolError("feature_not_materialized", f"not found: {entity} at {stamp.isoformat()} version {feature_version}")
        if wanted:
            missing = [name for name in wanted if name not in snapshot["features"]]
            if missing:
                raise FeatureToolError("feature_not_materialized", f"not found: {', '.join(missing)} for {entity} at {stamp.isoformat()} version {feature_version}")
        return serve(
            {
                "as_of": snapshot["as_of"],
                "version": feature_version,
                "features": snapshot["features"],
                "features_hash": snapshot["features_hash"],
                "source_hash": snapshot["source_hash"],
            },
            "stored",
        )

    def feature_history(self, entity_id: str, name: str, as_of: str | datetime, version: str = "v1", limit: Optional[int] = None, offset: int = 0) -> dict[str, Any]:
        """One feature's newest-first history at the required cut (#967).

        Rows match CLI and pass through the MCP served-text layer; one read of
        ``offset + page + 1`` rows gives exact ``has_more``; past the tail is an
        empty page, no rows is ``feature_history_not_found``.
        """

        self.require_read("janus_feature_history")
        from ..analysis.feature_store import FeatureStore

        entity = _feature_text(entity_id, "entity_id")
        feature_name = _feature_text(name, "name")
        feature_version = _feature_text(version, "version")
        stamp = _feature_time(as_of)
        page = check_limit(limit)
        start = check_offset(offset)
        rows = FeatureStore(self.store).history(entity, feature_name, version=feature_version, limit=start + page + 1, as_of=stamp)
        if not rows:
            raise FeatureToolError("feature_history_not_found", f"not found: {entity} {feature_name} at {stamp.isoformat()} version {feature_version}")
        window = rows[start : start + page]
        return serve(
            {
                "entity_id": entity,
                "requested_as_of": stamp.isoformat(),
                "name": feature_name,
                "version": feature_version,
                "rows": window,
                "limit": page,
                "offset": start,
                "returned": len(window),
                "has_more": len(rows) > start + page,
            },
            "stored",
        )

    # ------------------------------------------------------------------
    # Point-in-time retrieval (#923)
    # ------------------------------------------------------------------
    def _retrieval_index(self):
        """Load the operator-configured index; no tool argument names a path."""

        from ..retrieval.index import RetrievalIndex

        raw = os.environ.get(RETRIEVAL_INDEX_ENV, "")
        configured = raw.strip()
        if not configured:
            raise RetrievalToolError(
                "retrieval_index_unavailable",
                f"{RETRIEVAL_INDEX_ENV} is not set; the retrieval index is unavailable",
            )
        return RetrievalIndex.load(configured)

    def retrieve_search(
        self,
        query: str,
        as_of: str | datetime,
        entity: Optional[str] = None,
        source: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """One bounded page of cut-visible retrieval hits (#923).

        The visibility rule is ``RetrievalIndex.search()``'s own
        ``available_at <= as_of``; the index path comes only from
        ``JANUS_RETRIEVAL_INDEX``. The index has no offset argument, so one row
        past the page is fetched and the window is sliced here; ``has_more``
        says whether that extra row exists.
        """

        self.require_read("janus_retrieve_search")
        from ..retrieval.index import DocumentError

        stamp = _strict_time(as_of)
        if not isinstance(query, str):
            raise DocumentError("query must be a string")
        if not query.strip():
            raise DocumentError("query must not be empty")
        page = check_limit(limit)
        start = check_offset(offset)
        index = self._retrieval_index()
        hits = index.search(
            query,
            as_of=stamp,
            limit=start + page + 1,
            entity_id=entity,
            source=source,
        )
        window = hits[start : start + page]
        return serve(
            {
                "as_of": stamp.isoformat(),
                "hits": [hit.to_dict() for hit in window],
                "limit": page,
                "offset": start,
                "returned": len(window),
                "has_more": len(hits) > start + page,
            },
            "stored",
        )

    def retrieve_cite(
        self, chunk_id: str, as_of: str | datetime
    ) -> dict[str, Any]:
        """Cite one retrieval chunk, refusing evidence after the cut (#923).

        The document's ``available_at`` (the later of ``published_at`` and
        ``observed_at``) is checked before the citation is built, so a chunk
        from a future or backfilled document never returns its excerpt. The
        success payload is ``Citation.to_dict()`` plus ``requested_as_of``.
        """

        self.require_read("janus_retrieve_cite")
        from ..retrieval.index import DocumentError

        stamp = _strict_time(as_of)
        index = self._retrieval_index()
        if not isinstance(chunk_id, str) or not chunk_id.strip():
            raise RetrievalToolError(
                "retrieval_chunk_not_found", f"unknown retrieval chunk {chunk_id!r}"
            )
        try:
            chunk = index.chunk(chunk_id)
        except DocumentError as exc:
            raise RetrievalToolError(
                "retrieval_chunk_not_found", f"unknown retrieval chunk {chunk_id!r}"
            ) from exc
        document = index.document(chunk.doc_id)
        if document.available_at > stamp:
            raise TemporalVisibilityError(
                "retrieval_document_not_visible",
                f"retrieval chunk {chunk_id!r} belongs to a document available at "
                f"{document.available_at.isoformat()}, after as_of {stamp.isoformat()}",
            )
        citation = index.citation(chunk_id).to_dict()
        citation["requested_as_of"] = stamp.isoformat()
        return serve(citation, "stored")

    # ------------------------------------------------------------------
    # Consensus surprise (#935)
    # ------------------------------------------------------------------
    def consensus_surprise(
        self,
        entity_id: str,
        metric: str,
        period: str,
        actual: Any,
        as_of: str | datetime,
        kind: str = "estimate",
        mode: str = "published",
    ) -> dict[str, Any]:
        """Score ``actual`` against the latest consensus estimate at ``as_of``.

        Mirrors ``janus consensus surprise --json``: one call to
        ``analysis.consensus.surprise()`` with the same clocks, served through
        the served-text layer with ``provenance: computed``. Inputs are
        validated here so a bool, string, NaN or Infinity never reaches the
        arithmetic and a naive or unparseable ``as_of`` is refused by name
        (``consensus_input_invalid``). ``mode`` is ``published`` (what the
        world knew) or ``observed`` (what this system had ingested).
        """

        self.require_read("janus_consensus_surprise")
        from ..analysis.consensus import (
            ConsensusAmbiguousError,
            ConsensusFormatError,
            ConsensusNotFoundError,
            ConsensusStore,
            surprise,
        )

        if not isinstance(as_of, (str, datetime)):
            raise ConsensusToolError(
                "consensus_input_invalid",
                "as_of must be an ISO 8601 timestamp with a timezone",
            )
        try:
            stamp = _strict_time(as_of)
        except ValueError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        if mode not in ("published", "observed"):
            raise ConsensusToolError(
                "consensus_input_invalid", "mode must be 'published' or 'observed'"
            )
        if kind not in ("estimate", "guidance"):
            raise ConsensusToolError(
                "consensus_input_invalid", "kind must be 'estimate' or 'guidance'"
            )
        for name, value in (
            ("entity_id", entity_id),
            ("metric", metric),
            ("period", period),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ConsensusToolError(
                    "consensus_input_invalid", f"{name} must be a non-empty string"
                )
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            raise ConsensusToolError(
                "consensus_input_invalid", "actual must be a finite number"
            )
        try:
            numeric = float(actual)
        except (OverflowError, ValueError, TypeError) as exc:
            raise ConsensusToolError(
                "consensus_input_invalid", "actual must be a finite number"
            ) from exc
        if not math.isfinite(numeric):
            raise ConsensusToolError(
                "consensus_input_invalid", "actual must be a finite number"
            )
        try:
            result = surprise(
                ConsensusStore(self.store),
                entity_id,
                as_of=stamp,
                metric=metric,
                period=period,
                actual=numeric,
                kind=kind,
                mode=mode,
            )
        except ConsensusNotFoundError as exc:
            raise ConsensusToolError("consensus_not_found", str(exc)) from exc
        except ConsensusAmbiguousError as exc:
            raise ConsensusToolError("consensus_ambiguous", str(exc)) from exc
        except ConsensusFormatError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        return serve(result.to_dict(), "computed")

    # ------------------------------------------------------------------
    # Consensus latest/revision (#933)
    # ------------------------------------------------------------------
    @staticmethod
    def _consensus_stamp(as_of: Any) -> datetime:
        if not isinstance(as_of, (str, datetime)):
            raise ConsensusToolError(
                "consensus_input_invalid",
                "as_of must be an ISO 8601 timestamp with a timezone",
            )
        try:
            return _strict_time(as_of)
        except ValueError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc

    @staticmethod
    def _consensus_identifier(name: str, value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ConsensusToolError(
                "consensus_input_invalid", f"{name} must be a non-empty string"
            )
        return value

    def consensus_latest(
        self,
        entity_id: str,
        as_of: str | datetime,
        mode: str = "published",
        metric: Optional[str] = None,
        kind: Optional[str] = None,
        period: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """One bounded page of ``ConsensusStore.require()`` points at ``as_of``.

        Reuses the core's publish/observed clocks, dedup and ambiguity rule;
        an absent read is ``consensus_not_found`` rather than an empty success
        page, and only the final ordered list is sliced.
        """

        self.require_read("janus_consensus_latest")
        from ..analysis.consensus import (
            ConsensusAmbiguousError,
            ConsensusError,
            ConsensusFormatError,
            ConsensusNotFoundError,
            ConsensusStore,
        )

        stamp = self._consensus_stamp(as_of)
        if mode not in ("published", "observed"):
            raise ConsensusToolError(
                "consensus_input_invalid", "mode must be 'published' or 'observed'"
            )
        self._consensus_identifier("entity_id", entity_id)
        if metric is not None:
            self._consensus_identifier("metric", metric)
        if kind is not None:
            self._consensus_identifier("kind", kind)
            if kind not in ("estimate", "guidance"):
                raise ConsensusToolError(
                    "consensus_input_invalid", "kind must be 'estimate' or 'guidance'"
                )
        if period is not None:
            self._consensus_identifier("period", period)
        page = check_limit(limit)
        start = check_offset(offset)
        try:
            points = ConsensusStore(self.store).require(
                entity_id,
                as_of=stamp,
                mode=mode,
                metric=metric,
                kind=kind,
                period=period,
            )
        except ConsensusNotFoundError as exc:
            raise ConsensusToolError("consensus_not_found", str(exc)) from exc
        except ConsensusAmbiguousError as exc:
            raise ConsensusToolError("consensus_ambiguous", str(exc)) from exc
        except ConsensusFormatError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        except ValueError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        except ConsensusError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        window = points[start : start + page]
        return serve(
            {
                "entity_id": entity_id,
                "requested_as_of": stamp.isoformat(),
                "mode": mode,
                "rows": [point.to_dict() for point in window],
                "limit": page,
                "offset": start,
                "returned": len(window),
                "has_more": len(points) > start + page,
            },
            "stored",
        )

    def consensus_revision(
        self,
        entity_id: str,
        metric: str,
        period: str,
        as_of: str | datetime,
        kind: str = "estimate",
        mode: str = "published",
    ) -> dict[str, Any]:
        """The latest consensus revision as ``Revision.to_dict()`` (#933).

        Calls ``analysis.consensus.revision()`` directly so the clocks,
        ambiguity rule and fields match ``janus consensus revision --json``.
        """

        self.require_read("janus_consensus_revision")
        from ..analysis.consensus import (
            ConsensusAmbiguousError,
            ConsensusError,
            ConsensusFormatError,
            ConsensusHistoryError,
            ConsensusNotFoundError,
            ConsensusStore,
            revision,
        )

        stamp = self._consensus_stamp(as_of)
        if mode not in ("published", "observed"):
            raise ConsensusToolError(
                "consensus_input_invalid", "mode must be 'published' or 'observed'"
            )
        self._consensus_identifier("entity_id", entity_id)
        self._consensus_identifier("metric", metric)
        self._consensus_identifier("period", period)
        self._consensus_identifier("kind", kind)
        if kind not in ("estimate", "guidance"):
            raise ConsensusToolError(
                "consensus_input_invalid", "kind must be 'estimate' or 'guidance'"
            )
        try:
            result = revision(
                ConsensusStore(self.store),
                entity_id,
                as_of=stamp,
                metric=metric,
                period=period,
                kind=kind,
                mode=mode,
            )
        except ConsensusHistoryError as exc:
            raise ConsensusToolError(
                "consensus_history_insufficient", str(exc)
            ) from exc
        except ConsensusNotFoundError as exc:
            raise ConsensusToolError("consensus_not_found", str(exc)) from exc
        except ConsensusAmbiguousError as exc:
            raise ConsensusToolError("consensus_ambiguous", str(exc)) from exc
        except ConsensusFormatError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        except ValueError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        except ConsensusError as exc:
            raise ConsensusToolError("consensus_input_invalid", str(exc)) from exc
        return serve(result.to_dict(), "stored")

    # ------------------------------------------------------------------
    # Transcript turns (#936)
    # ------------------------------------------------------------------
    def transcript_turns(
        self,
        entity_id: str,
        as_of: str | datetime,
        mode: str = "published",
        speaker: Optional[str] = None,
        section: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """One bounded page of transcript turns at ``as_of`` (#936).

        Reuses ``TranscriptStore.turns()`` for the clock cut, filters and
        ordering. A missing call at the cut is ``transcript_not_found``; a call
        whose turns the filters exclude is a legitimate empty page. Rows are
        ``TranscriptTurn.to_dict()`` passed through the served-text layer.
        """

        self.require_read("janus_transcript_turns")
        from ..data.transcripts import (
            TranscriptError,
            TranscriptFormatError,
            TranscriptNotFoundError,
            TranscriptStore,
        )

        if not isinstance(entity_id, str) or not entity_id.strip():
            raise TranscriptToolError(
                "transcript_input_invalid", "entity_id must be a non-empty string"
            )
        if not isinstance(as_of, (str, datetime)):
            raise TranscriptToolError(
                "transcript_input_invalid",
                "as_of must be an ISO 8601 timestamp with a timezone",
            )
        try:
            stamp = _strict_time(as_of)
        except ValueError as exc:
            raise TranscriptToolError("transcript_input_invalid", str(exc)) from exc
        if mode not in ("published", "observed"):
            raise TranscriptToolError(
                "transcript_input_invalid", "mode must be 'published' or 'observed'"
            )
        for name, value in (("speaker", speaker), ("section", section)):
            if value is not None and (
                not isinstance(value, str) or not value.strip()
            ):
                raise TranscriptToolError(
                    "transcript_input_invalid",
                    f"{name} must be a non-empty string",
                )
        page = check_limit(limit)
        start = check_offset(offset)
        try:
            rows = TranscriptStore(self.store).turns(
                entity_id,
                as_of=stamp,
                mode=mode,
                speaker=speaker,
                section=section,
            )
        except TranscriptNotFoundError as exc:
            raise TranscriptToolError("transcript_not_found", str(exc)) from exc
        except TranscriptFormatError as exc:
            raise TranscriptToolError("transcript_input_invalid", str(exc)) from exc
        except ValueError as exc:
            raise TranscriptToolError("transcript_input_invalid", str(exc)) from exc
        except TranscriptError as exc:
            raise TranscriptToolError("transcript_input_invalid", str(exc)) from exc
        window = rows[start : start + page]
        return serve(
            {
                "entity_id": entity_id,
                "requested_as_of": stamp.isoformat(),
                "mode": mode,
                "rows": [row.to_dict() for row in window],
                "limit": page,
                "offset": start,
                "returned": len(window),
                "has_more": len(rows) > start + page,
            },
            "stored",
        )

    def list_theses(
        self,
        limit: Optional[int] = None,
        offset: int = 0,
        as_of: str | datetime | None = None,
    ) -> list[dict[str, Any]]:
        """One bounded page of theses, optionally as of a cut (#422/#492/#529).

        The scope check runs before the bound, so a caller without ``read`` gets
        ``scope_denied`` even when the ``limit`` it sent is out of range. The
        bound is enforced here, not in the wrapper: a caller that reaches
        ``JanusService`` directly gets the same page and the same refusal.

        With ``as_of`` the visibility rule comes first and the page second:
        slicing the newest rows before filtering would drop a thesis that is
        still visible and make ``has_more`` claim a page that does not exist
        (#529). The comparison runs inside the store's statement so ``WHERE``
        precedes ``LIMIT``; filtering a full read here would cost the whole
        table again. Without a cut this is the store's own page, unchanged.
        """

        self.require_read("janus_thesis_list")
        page = check_limit(limit)
        start = check_offset(offset)
        if as_of is None:
            return serve(
                [
                    _dump(thesis)
                    for thesis in self.store.list_theses(limit=page, offset=start)
                ],
                "stored",
            )
        return serve(
            [
                _dump(thesis)
                for thesis in self.store.list_theses(
                    limit=page, offset=start, as_of=_strict_time(as_of)
                )
            ],
            "stored",
        )

    def _theses_visible_at(self, stamp: datetime) -> list[dict[str, Any]]:
        """Theses a reader at ``stamp`` could have written.

        Both fields ``docs/BRIEF.md`` names are applied: a thesis is visible only
        when its ``as_of`` *and* its ``created_at`` are at or before the cut. A
        row whose ``as_of`` claims an earlier instant but was recorded later is
        not visible, and neither is one written earlier for a later instant —
        the brief must not hand a reader a thesis the world did not have (#509).
        The check belongs to the caller: this helper must not record a second
        ``allowed`` audit row for one read (#538 R1 finding 2).
        """

        return [
            _dump(thesis) for thesis in self.store.list_theses(as_of=stamp)
        ]

    def _forecasts_visible_at(self, stamp: datetime) -> list[dict[str, Any]]:
        """Forecasts a reader at ``stamp`` could have written.

        Read from the store rather than through ``list_forecasts``: the brief is
        a snapshot, so the #492 page bound must not cut it (#509).

        A row whose outcome was realized after ``stamp`` is served as open: its
        ``outcome_id`` is cleared and no ``settled_at`` is added, so a brief at
        an earlier instant cannot reveal a later settlement. A row settled at or
        before the cut carries ``settled_at``, the field the console reads.
        """

        self.require_read("janus_forecast_list")
        rows: list[dict[str, Any]] = []
        for prediction in self.store.list_predictions():
            if prediction.as_of > stamp:
                continue
            row = _dump(prediction)
            outcome_id = row.get("outcome_id")
            if outcome_id:
                outcome = self.store.get_outcome(str(outcome_id))
                if outcome is not None and outcome.realized_at <= stamp:
                    row["settled_at"] = outcome.realized_at.isoformat()
                else:
                    row["outcome_id"] = None
            rows.append(row)
        return rows

    def thesis_transition(
        self,
        thesis_id: str,
        *,
        status: str,
        reason: str,
        evidence: list[str],
        as_of: str | datetime,
        transition_id: Optional[str] = None,
        expected_digest: Optional[str] = None,
    ) -> dict[str, Any]:
        """Append a cited lifecycle transition and return the visible state."""

        from ..thesis.lifecycle import ThesisLifecycle

        stamp = _parse_time(as_of)

        def action() -> dict[str, Any]:
            return ThesisLifecycle(self.store).transition(
                thesis_id,
                status=status,
                reason=reason,
                evidence=evidence,
                as_of=stamp,
                transition_id=transition_id,
                expected_digest=expected_digest,
            ).to_dict()

        return self._write(
            "janus_thesis_transition",
            {
                "thesis_id": thesis_id,
                "status": status,
                "evidence": list(evidence),
                "as_of": stamp.isoformat(),
                "expected_digest": expected_digest,
            },
            action,
        )

    def thesis_status(
        self, thesis_id: str, as_of: str | datetime
    ) -> dict[str, Any]:
        """Return the lifecycle status visible at ``as_of``."""

        from ..thesis.lifecycle import ThesisLifecycle

        self.require_read("janus_thesis_status")
        return ThesisLifecycle(self.store).report(
            thesis_id, as_of=_parse_time(as_of)
        ).to_dict()

    def thesis_verify(self, thesis_id: str) -> dict[str, Any]:
        """Recompute a thesis lifecycle chain against the store."""

        from ..thesis.lifecycle import ThesisLifecycle

        self.require_read("janus_thesis_verify")
        return ThesisLifecycle(self.store).verify(thesis_id)

    def create_forecast(
        self,
        *,
        thesis_id: str,
        target: str,
        horizon: str,
        as_of: str | datetime,
        probability: float,
        model_version: str,
        features_hash: str,
        quantiles: Optional[dict[str, float]] = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "thesis_id": thesis_id,
            "target": target,
            "horizon": horizon,
            "as_of": as_of,
            "probability": probability,
            "model_version": model_version,
            "features_hash": features_hash,
            "quantiles": quantiles,
        }
        return self._write(
            "janus_forecast_create",
            arguments,
            lambda: self._create_forecast(**arguments),
        )

    def _create_forecast(
        self,
        *,
        thesis_id: str,
        target: str,
        horizon: str,
        as_of: str | datetime,
        probability: float,
        model_version: str,
        features_hash: str,
        quantiles: Optional[dict[str, float]] = None,
    ) -> dict[str, Any]:
        prediction = PredictionLedger(self.store).record(
            thesis_id=thesis_id,
            target=target,
            horizon=horizon,
            as_of=_parse_time(as_of),
            model_version=model_version,
            features_hash=features_hash,
            probability=probability,
            quantiles=validate_quantiles(quantiles),
        )
        return _dump(prediction)

    def list_forecasts(
        self,
        thesis_id: Optional[str] = None,
        as_of: str | datetime | None = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """One bounded page of forecasts, newest first (#492).

        The ``as_of`` filter is applied in the store, before the page: filtering
        a page after the read would drop matching rows that fell on a later page
        and make ``has_more`` lie.
        """

        self.require_read("janus_forecast_list")
        page = check_limit(limit)
        start = check_offset(offset)
        stamp = _parse_time(as_of) if as_of is not None else None
        rows = self.store.list_predictions(
            thesis_id=thesis_id, limit=page, offset=start, as_of=stamp
        )
        return serve([_dump(prediction) for prediction in rows], "stored")

    def combine_forecasts(
        self,
        thesis_id: str,
        as_of: str | datetime,
        *,
        horizon: Optional[str] = None,
        max_weight: float = 0.5,
        min_members: int = 2,
        min_history: int = 10,
        brier_floor: float = 0.01,
    ) -> dict[str, Any]:
        """Combine one thesis's open member forecasts by inverse-Brier weight.

        Members are ``model_version`` values. Only open predictions whose
        ``as_of`` is at or before the request join the stack; only outcomes
        resolved at or before the request calibrate the weights.
        """

        self.require_read("janus_forecast_combine")
        from ..forecast.combination import (
            MemberForecast,
            MemberOutcome,
            combine_forecasts,
        )

        stamp = _parse_time(as_of)
        if self.store.get_thesis(thesis_id) is None:
            raise KeyError(f"unknown thesis: {thesis_id}")

        members = []
        skipped = 0
        excluded = 0
        family_rows: dict[str, list[str]] = {name: [] for name in FORECAST_FAMILIES}
        family_unusable: dict[str, list[str]] = {
            name: [] for name in FORECAST_FAMILIES
        }
        for prediction in self.store.list_predictions(
            thesis_id=thesis_id, open_only=True
        ):
            if prediction.as_of.astimezone(timezone.utc) > stamp:
                excluded += 1
                continue
            if horizon is not None and prediction.horizon != horizon:
                continue
            member = _member_key(prediction.model_version, prediction.horizon)
            family = _forecast_family(prediction)
            family_rows[family].append(member)
            if prediction.probability is None:
                skipped += 1
                # A named family with no usable probability is a reason, not a
                # silent skip: a quantile-only row cannot weigh in a stack of
                # probabilities, and the report has to say so.
                family_unusable[family].append(f"{member} carries no probability")
                continue
            members.append(
                MemberForecast(
                    member=member,
                    probability=float(prediction.probability),
                    as_of=prediction.as_of,
                    horizon=prediction.horizon,
                    prediction_id=prediction.id,
                    family=family,
                )
            )

        history = []
        for prediction, outcome in self.store.settled_predictions():
            if outcome.realized_at.astimezone(timezone.utc) > stamp:
                continue
            # The member loop above refuses a forecast made after the cut; the
            # history loop has to agree, or a prediction created after `as_of`
            # but settled with a backdated `realized_at` calibrates the weights
            # with information that did not exist yet.
            if prediction.as_of.astimezone(timezone.utc) > stamp:
                continue
            if horizon is not None and prediction.horizon != horizon:
                continue
            if (
                prediction.probability is None
                or outcome.score is None
                or float(outcome.score) not in (0.0, 1.0)
            ):
                continue
            history.append(
                MemberOutcome(
                    member=_member_key(prediction.model_version, prediction.horizon),
                    probability=float(prediction.probability),
                    outcome=int(float(outcome.score)),
                    resolved_at=outcome.realized_at,
                    prediction_id=prediction.id,
                )
            )

        report = combine_forecasts(
            members,
            history,
            as_of=stamp,
            max_weight=max_weight,
            min_members=min_members,
            min_history=min_history,
            brier_floor=brier_floor,
        )
        payload = report.to_dict()
        payload["thesis_id"] = thesis_id
        payload["horizon"] = horizon
        payload["skipped"] = skipped
        payload["excluded_after_as_of"] = excluded
        payload["families"] = _family_report(
            payload, family_rows, family_unusable, thesis_id, stamp
        )
        return payload

    def settle_forecast(
        self,
        *,
        prediction_id: str,
        start_price: float,
        end_price: float,
        realized_at: str | datetime,
        source: str = "mcp",
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "prediction_id": prediction_id,
            "start_price": start_price,
            "end_price": end_price,
            "realized_at": realized_at,
            "source": source,
        }
        return self._write(
            "janus_forecast_settle",
            arguments,
            lambda: self._settle_forecast(**arguments),
        )

    def _settle_forecast(
        self,
        *,
        prediction_id: str,
        start_price: float,
        end_price: float,
        realized_at: str | datetime,
        source: str = "mcp",
    ) -> dict[str, Any]:
        outcome = SettlementService(self.store).settle(
            prediction_id,
            DirectionOutcomeResolver(),
            start_price=start_price,
            end_price=end_price,
            source=source,
            realized_at=_parse_time(realized_at),
        )
        return _dump(outcome)

    def debrief(
        self,
        *,
        prediction_id: str,
        features: dict[str, float],
        regime: Optional[str] = None,
        calibration: Optional[float] = None,
        lessons: str = "",
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "prediction_id": prediction_id,
            "features": features,
            "regime": regime,
            "calibration": calibration,
            "lessons": lessons,
        }
        return self._write(
            "janus_review_debrief",
            arguments,
            lambda: self._debrief(**arguments),
        )

    def _debrief(
        self,
        *,
        prediction_id: str,
        features: dict[str, float],
        regime: Optional[str] = None,
        calibration: Optional[float] = None,
        lessons: str = "",
    ) -> dict[str, Any]:
        review = debrief_prediction(
            self.store,
            prediction_id=prediction_id,
            features=features,
            regime=regime,
            calibration=calibration,
            lessons=lessons,
        )
        return serve(_dump(review), "mixed")

    def calibrate(
        self, as_of: str | datetime | None = None, *, serve_text: bool = True
    ) -> dict[str, Any]:
        """Calibration over settled predictions, optionally cut at ``as_of``.

        With ``as_of`` the report counts only predictions written at or before
        the cut whose settlement was realized at or before it (#394), so a later
        settlement cannot move a number a reader already saw. Without it the
        report keeps its old, unbounded meaning — that is what ``janus
        calibrate`` and ``janus_calibrate`` still print, and #509 pins it.
        """

        self.require_read("janus_calibrate")
        stamp = _parse_time(as_of) if as_of is not None else None
        payload = asdict(CalibrationService.from_store(self.store, as_of=stamp))
        return serve(payload, "computed") if serve_text else payload

    def _bundle_root(self) -> Path:
        """The directory bundles may be read from.

        An explicitly constructed ``bundle_root`` wins, then
        ``JANUS_MCP_BUNDLE_ROOT``, then the store directory; a ``:memory:`` store
        has no directory, so the process cwd stands in for it. "Unconfigured"
        must never mean "any path" — that is exactly the hole #502 closes.
        """

        configured = self.bundle_root or os.environ.get("JANUS_MCP_BUNDLE_ROOT")
        if configured:
            return Path(configured).resolve()
        store_path = str(getattr(self.store, "path", ""))
        if store_path and store_path != ":memory:":
            return Path(store_path).resolve().parent
        return Path.cwd().resolve()

    def bundle_verify(self, path: str) -> dict[str, Any]:
        """Verify a research bundle's manifest, files, and embedded snapshot.

        The size bound is checked before anything is opened (#422); a path that
        does not exist is left to the verifier, whose answer is the verdict
        "no manifest" rather than an error.
        """

        self.require_read("janus_bundle_verify")
        root = self._bundle_root()
        # `Path.resolve()` inspects metadata (it stats in Python 3.12), so a path
        # that is lexically outside the root is refused first: normalising it must
        # not become a host-filesystem probe (#502 AC1). Only a lexically plausible
        # path is resolved, and the resolved path is checked again, so a symlink
        # created below the root cannot escape it.
        lexical = Path(os.path.abspath(path))
        if root not in lexical.parents:
            raise PathOutsideRoot("bundle")
        target = Path(path).resolve()
        # A bundle is a directory *below* the root; the root itself is not a
        # bundle any caller meant, so it is refused by the same check.
        if root not in target.parents:
            raise PathOutsideRoot("bundle")
        if target.exists():
            check_file_size(target, purpose="bundle")
        return verify_bundle(target).to_dict()
    def leakage_fuzz(
        self,
        rows: list[dict[str, Any]],
        as_of: str | datetime,
        *,
        seed: int = 0,
        leaked: bool = False,
    ) -> dict[str, Any]:
        """Run the temporal-leakage attacks against a guard.

        ``rows`` are inline ``TemporalRow`` payloads. ``leaked=True`` runs the
        deliberately broken guard; a correct suite then reports leaks, which is
        the negative control for the harness itself.
        """

        self.require_read("janus_leakage_fuzz")
        stamp = _parse_time(as_of)
        parsed = [
            TemporalRow(
                row_id=str(entry["row_id"]),
                key=str(entry["key"]),
                published_at=_parse_time(entry["published_at"]),
                value=entry["value"],
            )
            for entry in rows
        ]
        report = fuzz_temporal_guard(
            parsed,
            as_of=stamp,
            guard=leaky_guard if leaked else published_guard,
            seed=seed,
        )
        return report.to_dict()

    def conformal_report(
        self,
        as_of: str | datetime,
        *,
        alpha: float = 0.1,
        min_calibration: int = 20,
        min_evaluation: int = 10,
    ) -> dict[str, Any]:
        """Split-conformal direction sets and intervals from settled forecasts.

        Predictions are ordered by ``(resolved_at, prediction_id)``; the first
        slice calibrates and the held-out tail evaluates empirical coverage. A
        slice that is too short is reported as ``insufficient_data`` naming the
        counts, and a too-small alpha fails closed in the calibrator.
        """

        self.require_read("janus_conformal")
        from ..forecast.conformal import (
            CONFORMAL_VERSION,
            ConformalError,
            DirectionSample,
            IntervalSample,
            evaluate_direction,
            evaluate_interval,
            fit_direction,
            fit_interval,
            split_samples,
        )

        stamp = _parse_time(as_of)
        settled = [
            (prediction, outcome)
            for prediction, outcome in self.store.settled_predictions()
            if outcome.realized_at.astimezone(timezone.utc) <= stamp
        ]
        settled.sort(key=lambda pair: (pair[1].realized_at, pair[0].id))

        direction_samples = []
        interval_samples = []
        skipped_direction = 0
        skipped_interval = 0
        for prediction, outcome in settled:
            if (
                prediction.target in {"direction", "up"}
                and prediction.probability is not None
                and outcome.score is not None
                and float(outcome.score) in (0.0, 1.0)
            ):
                direction_samples.append(
                    DirectionSample(
                        probability_up=float(prediction.probability),
                        outcome=int(float(outcome.score)),
                        horizon=prediction.horizon,
                        regime="",
                        prediction_id=prediction.id,
                        resolved_at=outcome.realized_at,
                    )
                )
            else:
                skipped_direction += 1

            center = _quantile_center(prediction.quantiles)
            actual = _realized_return(outcome.realized_value)
            if center is not None and actual is not None:
                interval_samples.append(
                    IntervalSample(
                        point=center,
                        actual=actual,
                        horizon=prediction.horizon,
                        regime="",
                        prediction_id=prediction.id,
                        resolved_at=outcome.realized_at,
                    )
                )
            else:
                skipped_interval += 1

        def _section(
            kind: str,
            samples: list[Any],
            skipped: int,
            fit: Callable[..., Any],
            evaluate: Callable[..., Any],
        ) -> dict[str, Any]:
            try:
                calibration_samples, evaluation_samples = split_samples(
                    samples,
                    min_calibration=min_calibration,
                    min_evaluation=min_evaluation,
                )
                model = fit(calibration_samples, alpha=alpha, as_of=stamp)
                coverage = evaluate(model, evaluation_samples)
            except ConformalError as exc:
                return {
                    "status": "insufficient_data",
                    "samples": len(samples),
                    "required": min_calibration + min_evaluation,
                    "skipped": skipped,
                    "reason": str(exc),
                }
            return {
                "status": "ok",
                "calibration": model.to_dict(),
                "evaluation": coverage.to_dict(),
                "skipped": skipped,
                "provenance": {
                    "calibration_ids": [
                        sample.prediction_id for sample in calibration_samples
                    ],
                    "evaluation_ids": [
                        sample.prediction_id for sample in evaluation_samples
                    ],
                },
                "kind": kind,
            }

        direction = _section(
            "direction", direction_samples, skipped_direction, fit_direction, evaluate_direction
        )
        intervals = _section(
            "interval", interval_samples, skipped_interval, fit_interval, evaluate_interval
        )
        statuses = {direction["status"], intervals["status"]}
        if statuses == {"ok"}:
            status = "ok"
        elif "ok" in statuses:
            status = "partial"
        else:
            status = "insufficient_data"

        return {
            "as_of": stamp.isoformat(),
            "alpha": float(alpha),
            "version": CONFORMAL_VERSION,
            "status": status,
            "eligible_settled": len(settled),
            "evaluation_policy": (
                "ordered by (resolved_at, prediction_id); first "
                "n-evaluation calibrate, tail evaluates"
            ),
            "direction": direction,
            "intervals": intervals,
        }

    def online_calibration_report(
        self,
        as_of: str | datetime,
        *,
        half_life_days: float = 90.0,
        min_effective: float = 10.0,
        drift_window_days: float = 180.0,
        drift_threshold: float = 0.05,
        regime_resolver: Optional[Callable[[Any], Optional[str]]] = None,
    ) -> dict[str, Any]:
        """Decay-weighted Platt calibration plus a recent-vs-reference drift alarm.

        Only outcomes resolved at or before ``as_of`` with a binary score enter
        the fit. A prediction without a probability or a binary outcome score is
        counted as ``skipped``; an outcome that resolves after ``as_of`` is
        counted as ``excluded_after_as_of`` rather than silently dropped.
        """

        self.require_read("janus_calibration_online")
        from ..forecast.online_calibration import (
            OnlineSample,
            calibrate_online,
        )

        stamp = _parse_time(as_of)
        samples = []
        skipped = 0
        excluded = 0
        for prediction, outcome in self.store.settled_predictions():
            realized = outcome.realized_at.astimezone(timezone.utc)
            if realized > stamp:
                excluded += 1
                continue
            probability = prediction.probability
            score = outcome.score
            if (
                probability is None
                or score is None
                or float(score) not in (0.0, 1.0)
            ):
                skipped += 1
                continue
            regime = ""
            if regime_resolver is not None:
                regime = regime_resolver(prediction) or ""
            samples.append(
                OnlineSample(
                    probability=float(probability),
                    outcome=int(float(score)),
                    resolved_at=realized,
                    regime=regime,
                    prediction_id=prediction.id,
                )
            )

        payload = calibrate_online(
            samples,
            as_of=stamp,
            half_life_days=half_life_days,
            min_effective=min_effective,
            drift_window_days=drift_window_days,
            drift_threshold=drift_threshold,
        ).to_dict()
        payload["skipped"] = skipped
        payload["excluded_after_as_of"] = excluded
        return serve(payload, "computed")

    def calibration_drift(
        self,
        as_of: str | datetime,
        *,
        window_days: int = 30,
        baseline_days: int = 90,
        min_samples: int = 20,
        thresholds: Optional[dict[str, float]] = None,
        regime_resolver: Optional[Callable[[Any], Optional[str]]] = None,
        regime_source: str = "caller-supplied",
        regime_version: str = "unversioned",
    ) -> dict[str, Any]:
        """The dashboard's per-horizon and per-regime calibration-drift block.

        Only settled outcomes at or before ``as_of`` enter. A cohort below the
        floor is a reported ``insufficient_sample`` status with counts, not an
        exception, so the dashboard can render the gap instead of disappearing.
        """

        self.require_read("janus_calibration_online")
        from ..forecast.drift_dashboard import build_dashboard_drift

        stamp = _strict_time(as_of)
        points, skipped = self._drift_points(stamp, regime_resolver)
        return serve(
            build_dashboard_drift(
                points,
                as_of=stamp,
                window_days=window_days,
                baseline_days=baseline_days,
                min_samples=min_samples,
                thresholds=thresholds,
                skipped_non_probabilistic=skipped,
                regime_source=regime_source,
                regime_version=regime_version,
            ),
            "computed",
        )

    def calibration_drift_report(
        self,
        as_of: str | datetime,
        *,
        window_days: int = 30,
        baseline_days: int = 90,
        min_samples: int = 20,
        thresholds: Optional[dict[str, float]] = None,
        regime_map: Optional[dict[str, str]] = None,
        serve_text: bool = True,
    ) -> dict[str, Any]:
        """Return ``DriftReport.to_dict()`` plus provenance unless ``serve_text`` is false."""
        self.require_read("janus_calibration_drift")
        from ..forecast.drift import build_drift_report

        stamp = _strict_time(as_of)
        resolver: Optional[Callable[[Any], Optional[str]]] = None
        if regime_map is not None:
            if not isinstance(regime_map, dict):
                raise RegimeMapError(
                    "regime_map must be an object mapping prediction ids to labels"
                )
            known = {prediction.id for prediction, _ in self.store.settled_predictions()}
            normalized: dict[str, str] = {}
            for key, value in regime_map.items():
                if not isinstance(key, str) or not key.strip():
                    raise RegimeMapError("regime_map keys must be prediction ids")
                if not isinstance(value, str) or not value.strip():
                    raise RegimeMapError(
                        f"regime_map[{key!r}] must be a non-empty string"
                    )
                if key not in known:
                    raise RegimeMapError(
                        f"regime_map references unknown prediction id: {key}"
                    )
                normalized[key] = value.strip()

            def _lookup(prediction: Any) -> Optional[str]:
                return normalized.get(prediction.id)

            resolver = _lookup

        points, skipped = self._drift_points(stamp, resolver)
        payload = build_drift_report(
            points,
            as_of=stamp,
            window_days=window_days,
            baseline_days=baseline_days,
            min_samples=min_samples,
            thresholds=thresholds,
            skipped_non_probabilistic=skipped,
        ).to_dict()
        return serve(payload, "computed") if serve_text else payload

    def _drift_points(
        self,
        stamp: datetime,
        regime_resolver: Optional[Callable[[Any], Optional[str]]],
    ) -> tuple[list[Any], int]:
        """Settled ledger rows as drift points, counting unusable scores."""

        from ..forecast.drift import SettledPoint

        points: list[Any] = []
        skipped = 0
        for prediction, outcome in self.store.settled_predictions():
            probability = prediction.probability
            score = outcome.score
            if probability is None or score is None or float(score) not in (0.0, 1.0):
                skipped += 1
                continue
            regime = None
            if regime_resolver is not None:
                regime = regime_resolver(prediction) or None
            points.append(
                SettledPoint(
                    prediction_id=prediction.id,
                    outcome_id=outcome.id,
                    probability=float(probability),
                    outcome=float(score),
                    realized_at=outcome.realized_at.astimezone(timezone.utc),
                    source=outcome.source,
                    horizon=prediction.horizon,
                    regime=regime,
                )
            )
        return points, skipped

    def recalibrate(
        self,
        as_of: str | datetime,
        *,
        window_days: int = 180,
        min_samples: int = 20,
        half_life_days: float = 90.0,
        min_effective: float = 10.0,
    ) -> dict[str, Any]:
        """Pin one calibrator version from the settled window at ``as_of``.

        The build is pure; the store's append-only, digest-keyed insert is the
        only write. Re-running the same inputs returns ``unchanged`` and adds no
        row, and a failure raises before the previous version is touched.

        Authorization runs first: the whole pin is the authorized action, so a
        scoped caller is refused before any ledger row is read. No write tool
        spec declares ``janus_calibration_recalibrate`` yet, so such a caller
        fails closed and the local CLI (which passes no authorizer) is the
        supported surface.
        """

        return self._write(
            "janus_calibration_recalibrate",
            {
                "as_of": as_of,
                "window_days": window_days,
                "min_samples": min_samples,
                "half_life_days": half_life_days,
                "min_effective": min_effective,
            },
            lambda: self._pin_calibration_version(
                as_of=as_of,
                window_days=window_days,
                min_samples=min_samples,
                half_life_days=half_life_days,
                min_effective=min_effective,
            ),
        )

    def _pin_calibration_version(
        self,
        *,
        as_of: str | datetime,
        window_days: int,
        min_samples: int,
        half_life_days: float,
        min_effective: float,
    ) -> dict[str, Any]:
        """Build and append the version; the caller has already been authorized."""

        from ..forecast.online_calibration import OnlineSample
        from ..forecast.recalibration import build_calibration_version

        stamp = _strict_time(as_of)
        samples = []
        for prediction, outcome in self.store.settled_predictions():
            probability = prediction.probability
            score = outcome.score
            if probability is None or score is None or float(score) not in (0.0, 1.0):
                continue
            realized = outcome.realized_at.astimezone(timezone.utc)
            if realized > stamp:
                continue
            samples.append(
                OnlineSample(
                    probability=float(probability),
                    outcome=int(float(score)),
                    resolved_at=realized,
                    prediction_id=prediction.id,
                )
            )
        version = build_calibration_version(
            samples,
            as_of=stamp,
            window_days=window_days,
            min_samples=min_samples,
            half_life_days=half_life_days,
            min_effective=min_effective,
        )
        created = self.store.insert_calibration_version(version)
        payload = version.to_dict()
        payload["status"] = "written" if created else "unchanged"
        return serve(payload, "computed")

    def quality_report(
        self,
        entity_id: str,
        as_of: str | datetime,
        *,
        limit: Optional[int] = 500,
        max_age_days: int = 7,
    ) -> dict[str, Any]:
        self.require_read("janus_quality")
        from ..data.quality import check_observations

        stamp = _parse_time(as_of)
        if limit is not None and not 1 <= limit <= 5000:
            raise ValueError("limit must be between 1 and 5000")
        # This report has its own declared ceiling (``limit`` may be up to 5000),
        # so it asks the store for the newest rows it can use, one past the
        # window it needs -- at most 5001 rows -- and reports truncation instead
        # of loading a whole store. Reading it through ``as_of_query`` would
        # apply that tool's page and silently under-report a large window as
        # "not truncated".
        probe = 5001 if limit is None else min(limit + 1, 5001)
        newest = self.store.query_observations_as_of(
            entity_id, stamp, limit=probe, newest_first=True
        )
        truncated = (
            len(newest) >= probe if limit is None else len(newest) > limit
        )
        observations = list(reversed(newest))
        if truncated:
            observations = observations[-(limit or 5000) :]
        report = check_observations(
            observations, as_of=stamp, max_age_days=max_age_days
        )
        window = {
            "from": observations[0].published_at.isoformat() if observations else None,
            "to": observations[-1].published_at.isoformat() if observations else None,
        }
        return {
            "entity_id": entity_id,
            "as_of": stamp.isoformat(),
            "checked": report.checked,
            "limit": limit,
            "truncated": truncated,
            "window": window,
            "errors": [asdict(issue) for issue in report.errors],
            "warnings": [asdict(issue) for issue in report.warnings],
        }

    def liquidity_profile(
        self,
        entity_id: str,
        as_of: str | datetime,
        *,
        window: int = 20,
        participation_rates: Optional[list[float]] = None,
        source: Optional[str] = None,
        max_staleness_days: int = 5,
        impact_coefficient: float = 0.5,
    ) -> dict[str, Any]:
        """Compute an as-of liquidity/capacity profile from stored price bars.

        The newest bar must be within ``max_staleness_days`` of ``as_of``; a
        short history, a stale frame or a missing OHLCV field raises a typed
        ``LiquidityError`` instead of returning a partial number.
        """

        self.require_read("janus_liquidity")
        from ..analysis.liquidity import (
            LiquidityConfig,
            LiquidityInputError,
            liquidity_profile,
        )

        stamp = _parse_time(as_of)
        rows = self.store.query_observations_as_of(
            entity_id,
            stamp,
            kind=ObservationKind.price,
            mode="published",
        )
        if source is not None:
            rows = [row for row in rows if row.source == source]
        if not rows:
            raise LiquidityInputError(
                f"no price observations for {entity_id} at or before "
                f"{stamp.isoformat()}"
            )

        records: list[dict[str, float]] = []
        stamps = []
        identifiers = []
        source_names = []
        for observation in rows:
            value = observation.value
            close = _price_field(value, "adjClose", "adj_close", "close")
            high = _price_field(value, "adjHigh", "high")
            low = _price_field(value, "adjLow", "low")
            volume = _price_field(value, "adjVolume", "volume")
            missing = [
                name
                for name, field_value in (
                    ("close", close),
                    ("high", high),
                    ("low", low),
                    ("volume", volume),
                )
                if field_value is None
            ]
            if missing:
                raise LiquidityInputError(
                    f"price observation {observation.id} is missing "
                    + ", ".join(missing)
                )
            try:
                numeric = (
                    float(close),
                    float(high),
                    float(low),
                    float(volume),
                )
            except (TypeError, ValueError) as exc:
                raise LiquidityInputError(
                    f"price observation {observation.id} has a non-numeric "
                    "close/high/low/volume"
                ) from exc
            records.append(
                {
                    "close": numeric[0],
                    "high": numeric[1],
                    "low": numeric[2],
                    "volume": numeric[3],
                }
            )
            stamps.append(observation.published_at)
            identifiers.append(observation.id)
            source_names.append(observation.source)

        index = pd.DatetimeIndex(stamps)
        frame = pd.DataFrame(records, index=index)
        provenance = pd.Series(identifiers, index=index, dtype="object")
        sources = pd.Series(source_names, index=index, dtype="object")

        config = LiquidityConfig(
            adv_window=window,
            min_observations=max(3, int(round(window * 0.75))),
            max_staleness_days=max_staleness_days,
            impact_coefficient=impact_coefficient,
            participation_rates=(
                tuple(participation_rates)
                if participation_rates is not None
                else (0.01, 0.05, 0.10)
            ),
        )
        report = liquidity_profile(
            frame,
            as_of=stamp,
            config=config,
            provenance=provenance,
            sources=sources,
        )
        payload = report.to_dict()
        payload["entity_id"] = entity_id
        payload["source"] = source
        return payload

    def provenance_trace(self, observation_id: str) -> dict[str, Any]:
        self.require_read("janus_provenance_trace")
        from ..memory.provenance import ProvenanceTracer

        return ProvenanceTracer(self.store).require(observation_id).to_dict()

    def provenance_catalog(self, limit: int = 200) -> list[dict[str, Any]]:
        self.require_resource("janus://provenance")
        from ..memory.provenance import ProvenanceTracer

        return scrub_tree(
            [
                provenance.to_dict()
                for provenance in ProvenanceTracer(self.store).catalog(limit)
            ]
        )

    def security_resolve(
        self, symbol: str, as_of: str | datetime, *, exchange: Optional[str] = None
    ) -> dict[str, Any]:
        self.require_read("janus_security_resolve")
        from ..memory.security_master import SecurityMaster

        security = SecurityMaster(self.store).resolve(
            symbol, _parse_time(as_of), exchange=exchange
        )
        if security is None:
            raise KeyError(f"security not found: {symbol}")
        return security.to_dict()

    def security_history(self, symbol: str) -> list[dict[str, Any]]:
        from ..memory.security_master import SecurityMaster

        return [item.to_dict() for item in SecurityMaster(self.store).history(symbol)]

    def universe_members(
        self,
        universe: str,
        as_of: str | datetime,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        self.require_read("janus_universe_members")
        from ..memory.security_master import SecurityMaster

        page = check_limit(limit)
        start = check_offset(offset)

        return [
            item.to_dict()
            for item in SecurityMaster(self.store).members(
                universe, _parse_time(as_of), limit=page, offset=start
            )
        ]

    def corporate_actions(
        self, security_id: Optional[str] = None, as_of: Optional[str | datetime] = None
    ) -> list[dict[str, Any]]:
        self.require_read("janus_corporate_actions")
        from ..memory.corporate_actions import CorporateActionLedger

        stamp = _parse_time(as_of) if as_of is not None else None
        return [
            action.to_dict()
            for action in CorporateActionLedger(self.store).list(
                security_id, as_of=stamp
            )
        ]

    def adjust_price(
        self, security_id: str, raw_price: float, as_of: str | datetime
    ) -> dict[str, Any]:
        self.require_read("janus_adjust_price")
        from ..memory.corporate_actions import CorporateActionLedger

        return CorporateActionLedger(self.store).adjust_price(
            security_id, raw_price, _parse_time(as_of)
        )

    def _refuse_evidence_after_cut(
        self, observation: Observation, as_of: datetime, *, code: str
    ) -> None:
        """Refuse evidence whose ``published_at`` is later than the cut.

        ``published_at`` is when the world could know the observation;
        ``observed_at`` is when Janus ingested it and is not the rule (#532).
        The boundary is ``<=``: an observation published exactly at the cut is
        visible, the same boundary #524 gives the CLI.
        """

        if observation.published_at > as_of:
            raise TemporalVisibilityError(
                code,
                f"observation {observation.id} was published at "
                f"{observation.published_at.isoformat()}, after as_of "
                f"{as_of.isoformat()}",
            )

    def source_spans(
        self, observation_id: str, as_of: str | datetime | None = None
    ) -> list[dict[str, Any]]:
        self.require_read("janus_source_spans")
        from ..memory.spans import SpanStore

        if as_of is not None:
            stamp = _strict_time(as_of)
            observation = self.store.get_observation(observation_id)
            # An unknown id keeps today's answer (an empty list) instead of
            # becoming a new error just because a cut was passed (#532 AC5).
            if observation is not None:
                self._refuse_evidence_after_cut(
                    observation, stamp, code="observation_not_visible_at_cut"
                )
        return [span.to_dict() for span in SpanStore(self.store).list(observation_id)]

    def source_citation(
        self,
        observation_id: str,
        span_id: Optional[str] = None,
        as_of: str | datetime | None = None,
    ) -> dict[str, Any]:
        """One citable span, optionally refusing evidence published after a cut.

        The citation carries its own ``published_at``, so the cut is checked on
        the observation before the span is read: a citation is a paste-ready
        claim, and one built from later evidence would launder lookahead into a
        decision record (#533). ``published_at == as_of`` is visible, the same
        boundary #524 gives the CLI.
        """

        self.require_read("janus_source_citation")
        from ..memory.spans import SpanStore

        spans = SpanStore(self.store)
        if as_of is None:
            return spans.citation(observation_id, span_id=span_id).to_dict()
        stamp = _strict_time(as_of)
        observation = self.store.get_observation(observation_id)
        if observation is None:
            # The same not-found text ``SpanStore.citation`` raises, so the new
            # argument cannot turn a missing id into a different error (#533).
            raise KeyError(f"unknown observation: {observation_id}")
        self._refuse_evidence_after_cut(
            observation, stamp, code="evidence_published_after_cut"
        )
        citation = spans.citation(observation_id, span_id=span_id).to_dict()
        citation["requested_as_of"] = stamp.isoformat()
        return citation

    def resolve_entity(self, alias: str) -> dict[str, Any]:
        self.require_read("janus_entity_resolve")
        from ..memory.entities import EntityGraph

        entity = EntityGraph(self.store).resolve(alias)
        if entity is None:
            raise KeyError(f"entity not found: {alias}")
        return serve(entity.to_dict(), "stored")

    def get_entity(self, entity_id: str) -> dict[str, Any]:
        self.require_read("janus_entity_show")
        from ..memory.entities import EntityGraph

        graph = EntityGraph(self.store)
        entity = graph.get(entity_id)
        if entity is None:
            raise KeyError(f"entity not found: {entity_id}")
        return serve(
            {
                **entity.to_dict(),
                "aliases": [alias.to_dict() for alias in graph.aliases(entity_id)],
            },
            "stored",
        )

    def list_entities_page(
        self,
        limit: Optional[int] = None,
        offset: int = 0,
        as_of: str | datetime | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """One page of entities and whether another page exists (#531 B1).

        The page is dense: the observation join runs inside the store read
        (:meth:`EntityGraph.list_visible`), so an id that has observations but
        no entity row cannot eat a slot of the bound. ``has_more`` is measured
        by reading one row past the page, not by "the page came back full",
        which would claim a page past the last visible entity.
        """

        self.require_read("janus_entity_list")
        from ..memory.entities import EntityGraph

        page = check_limit(limit)  # one page, and a typed refusal past the max
        start = check_offset(offset)
        graph = EntityGraph(self.store)
        if as_of is None:
            rows = graph.list(page + 1, start)
        else:
            rows = graph.list_visible(_strict_time(as_of), page + 1, start)
        page_rows = serve([entity.to_dict() for entity in rows[:page]], "stored")
        return page_rows, len(rows) > page

    def list_entities(
        self,
        limit: Optional[int] = None,
        offset: int = 0,
        as_of: str | datetime | None = None,
    ) -> list[dict[str, Any]]:
        """One page of entities, optionally the ones a reader at ``as_of`` sees.

        The cut selects entities with at least one observation published at or
        before it (``entities_with_observations_as_of``), so an entity that
        first appears later cannot be named in an earlier replay (#531).
        """

        return self.list_entities_page(limit, offset, as_of)[0]

    def list_personas(
        self, limit: Optional[int] = None, offset: int = 0
    ) -> list[dict[str, Any]]:
        self.require_read("janus_persona_list")
        page = check_limit(limit)
        start = check_offset(offset)
        return serve(
            [
                _dump(persona)
                for persona in self.store.list_personas(limit=page, offset=start)
            ],
            "stored",
        )

    def persona_tournament(
        self,
        scenarios_path: str,
        *,
        seed: int = 7,
        bootstrap: int = 1000,
        confidence: float = 0.95,
    ) -> dict[str, Any]:
        self.require_read("janus_persona_tournament")
        from ..persona.tournament import PersonaTournament

        if self.scenarios_root is None:
            raise ValueError("scenario path is unavailable: no scenarios root configured")
        path = Path(scenarios_path).resolve()
        root = self.scenarios_root.resolve()
        if path != root and root not in path.parents:
            raise ValueError("scenario path is outside the configured root")
        check_file_size(path, purpose="scenario")
        if not 1 <= bootstrap <= 10000:
            raise ValueError("bootstrap must be between 1 and 10000")
        tournament = PersonaTournament.load(path)
        report = tournament.run(
            self.store.list_personas(),
            seed=seed,
            bootstrap=bootstrap,
            confidence=confidence,
        )
        payload = report.to_dict()
        json.dumps(payload, allow_nan=False)
        return payload

    def counterfactual_replay(
        self,
        *,
        prediction_id: str,
        remove_evidence: Optional[list[str]] = None,
        persona_id: Optional[str] = None,
        feature_overrides: Optional[dict[str, float]] = None,
    ) -> dict[str, Any]:
        self.require_read("janus_counterfactual_replay")
        from ..review.counterfactual import CounterfactualReplay

        report = CounterfactualReplay(self.store).replay(
            prediction_id,
            remove_evidence=remove_evidence or [],
            persona_id=persona_id,
            feature_overrides=feature_overrides,
        )
        return report.to_dict()

    def scenario_tree(
        self,
        *,
        entity_id: str,
        horizon: str,
        as_of: str | datetime,
        direction_probability: float,
        volatility: float = 0.02,
        trend: float = 0.0,
        evidence: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        self.require_read("janus_scenario_tree")
        from ..forecast.scenarios import generate_scenario_tree

        tree = generate_scenario_tree(
            entity_id=entity_id,
            horizon=horizon,
            as_of=_parse_time(as_of),
            direction_probability=direction_probability,
            volatility=volatility,
            trend=trend,
            evidence=evidence,
        )
        return _dump(tree)

    def quantile_forecast(
        self, returns: list[float], *, horizon: int = 1
    ) -> dict[str, Any]:
        self.require_read("janus_quantile_forecast")
        from ..forecast.quantiles import EmpiricalQuantileModel

        forecast = EmpiricalQuantileModel().fit(returns).predict(horizon=horizon)
        return {**asdict(forecast), "width": forecast.width}
    def brief(
        self,
        entity_id: str,
        as_of: str | datetime | None = None,
        *,
        limit: int = 10,
    ) -> dict[str, Any]:
        """The entity brief, and a point-in-time one when ``as_of`` is given.

        At a cut every section is cut with it (#509): observations through
        ``as_of_query``, theses by ``as_of`` *and* ``created_at``, forecasts by
        ``as_of``, and calibration through the settlement cut the calibration
        service already implements. Without ``as_of`` the payload keeps today's
        meaning — stamp ``now``, unbounded sections — so a caller that never
        asked for a cut cannot be handed a narrower answer than yesterday.
        """

        cut = _parse_time(as_of) if as_of is not None else None
        stamp = cut if cut is not None else datetime.now(timezone.utc)
        observations = (
            self.as_of_query(entity_id, stamp, limit=limit) if entity_id else []
        )
        theses = (
            self._theses_visible_at(cut)
            if cut is not None
            else [_dump(thesis) for thesis in self.store.list_theses()]
        )
        forecasts = (
            self._forecasts_visible_at(cut)
            if cut is not None
            else [_dump(prediction) for prediction in self.store.list_predictions()]
        )
        return {
            "as_of": stamp.isoformat(),
            "entity_id": entity_id,
            "calibration": self.calibrate(as_of=cut),
            # A brief is a snapshot, not one page: it reads the store directly
            # so the #492 MCP bound cannot silently cut theses or forecasts out
            # of the snapshot it is meant to be complete for. At a cut the same
            # direct read is filtered by the cut instead (#509).
            "theses": theses,
            "forecasts": forecasts,
            "observations": observations,
            "sector": {"status": "not_materialized"},
        }

    def snapshot(
        self, entity_id: str, as_of: str | datetime
    ) -> dict[str, Any]:
        """One entity's record at ``as_of``, and the hash of what is reported.

        The hash is a promise about a set, so the set has to be the record: the
        rows are read up to the configured ceiling rather than to the list page
        bound, and when a record is larger than the ceiling the payload says
        ``truncated`` and carries the measured total at the same cut (#510). A
        cut whose history fits therefore hashes exactly like it always did, and
        ``count`` stays the number of rows in ``observations``.
        """

        stamp = _parse_time(as_of)
        ceiling = load_limits().max_limit
        # Read the newest rows under the ceiling, then report them in
        # chronological order so the last row is the true latest at the cut.
        observations = list(
            reversed(
                self.as_of_query(
                    entity_id, stamp, limit=ceiling, newest_first=True
                )
            )
        )
        total = self.store.count_observations_as_of(entity_id, stamp)
        payload = {
            "entity_id": entity_id,
            "as_of": stamp.isoformat(),
            "observations": observations,
        }
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        return {
            **payload,
            "count": len(observations),
            "truncated": total > len(observations),
            "total_at_as_of": total,
            "snapshot_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        }

    def entity_index(self, as_of: str | datetime | None = None) -> dict[str, Any]:
        """Every entity with a record at the cut, and the counts visible then.

        The console needs a coverage view that does not silently omit an entity
        just because it has observations but no thesis, or a thesis but no
        observation. Both populations are unioned at the same instant, and the
        totals come from the store's as-of predicates rather than from a
        post-filtered page. The newest row is read with ``limit=1`` so the
        index does not materialise each entity's whole history.
        """

        self.require_read("janus_entity_list")
        stamp = _parse_time(as_of) if as_of is not None else datetime.now(timezone.utc)
        theses = self._theses_visible_at(stamp)
        forecasts = self._forecasts_visible_at(stamp)
        entity_ids = set(self.store.entities_with_observations_as_of(stamp))
        entity_ids.update(
            thesis["entity_id"]
            for thesis in theses
            if thesis.get("entity_id")
        )
        rows: list[dict[str, Any]] = []
        for entity_id in sorted(entity_ids):
            observations = self.store.count_observations_as_of(entity_id, stamp)
            newest = self.store.query_observations_as_of(
                entity_id, stamp, limit=1, newest_first=True
            )
            entity_theses = [
                thesis for thesis in theses if thesis.get("entity_id") == entity_id
            ]
            thesis_ids = {thesis["id"] for thesis in entity_theses}
            probabilities = [
                forecast
                for forecast in forecasts
                if forecast.get("thesis_id") in thesis_ids
            ]
            settled = sum(
                1 for forecast in probabilities if forecast.get("settled_at")
            )
            last = newest[0] if newest else None
            value = getattr(last, "value", None) or {}
            rows.append(
                {
                    "entity_id": entity_id,
                    "observations": observations,
                    "theses": len(entity_theses),
                    "forecasts": len(probabilities),
                    "settled": settled,
                    "last_published_at": (
                        last.published_at.isoformat() if last is not None else None
                    ),
                    "last_kind": last.kind if last is not None else None,
                    "last_source": last.source if last is not None else None,
                    "last_title": value.get("title"),
                }
            )
        rows.sort(
            key=lambda row: (
                str(row.get("last_published_at") or ""),
                row["entity_id"],
            ),
            reverse=True,
        )
        return serve({"as_of": stamp.isoformat(), "entities": rows}, "stored")

    def stock_dashboard(
        self, entity_id: str, as_of: str | datetime
    ) -> Optional[dict[str, Any]]:
        """Build the stock panel from the latest feature materialization.

        Returns ``None`` when no features exist at or before ``as_of``; the
        transport layer turns that into an explicit ``not_materialized``
        payload rather than a zeroed dashboard.
        """

        snapshot = FeatureStore(self.store).snapshot(entity_id, _parse_time(as_of))
        if snapshot is None:
            return None
        features = snapshot["features"]
        if "close" not in features:
            raise ValueError(
                f"stock panel {entity_id!r} at {snapshot['as_of']} is missing "
                "required feature(s): close"
            )
        dashboard = build_stock_dashboard(
            as_of=datetime.fromisoformat(snapshot["as_of"]),
            entity_id=entity_id,
            close=_panel_number("stock", "close", features["close"]),
            features=features,
            features_hash=snapshot["features_hash"],
        )
        return serve(_dump(dashboard), "computed")

    def market_panel(self, as_of: str | datetime) -> dict[str, Any]:
        """Read the market dashboard from its materialized feature vector.

        The vector is written by ``janus features materialize --from-store
        --entity-id panel:market``; this method validates it and shapes the
        contract, and a missing vector is an explicit ``not_materialized``
        payload naming the command that writes it. A materialized payload
        echoes the vector's own ``as_of`` (the instant the inputs were
        computed), so the same read returns the same bytes; a
        ``not_materialized`` payload has no vector to
        echo and carries the request instant instead, which is why the two
        differ in ``as_of`` alone (#437 N1).
        """

        self.require_resource("janus://market")
        stamp = _parse_time(as_of)
        snapshot = FeatureStore(self.store).snapshot(MARKET_PANEL_ENTITY, stamp)
        if snapshot is None:
            return _not_materialized(
                "market", entity_id=MARKET_PANEL_ENTITY, as_of=stamp
            )
        features = snapshot["features"]
        missing = [name for name in _MARKET_PANEL_REQUIRED if name not in features]
        if missing:
            raise ValueError(
                f"market panel {MARKET_PANEL_ENTITY!r} at {snapshot['as_of']} is "
                f"missing required feature(s): {', '.join(missing)}"
            )
        regime = features["regime"]
        if not isinstance(regime, str) or not regime.strip():
            raise ValueError(
                "market panel feature 'regime' must be a non-empty string"
            )
        extra: dict[str, Any] = {}
        probabilities = features.get("regime_probabilities")
        if probabilities is not None:
            extra["regime_probabilities"] = _panel_numbers(
                "market", "regime_probabilities", probabilities
            )
        stability = features.get("regime_stability")
        if stability is not None:
            extra["regime_stability"] = _panel_number(
                "market", "regime_stability", stability
            )
        model = features.get("regime_model")
        if model is not None:
            if not isinstance(model, str) or not model.strip():
                raise ValueError(
                    "market panel feature 'regime_model' must be a non-empty string"
                )
            extra["regime_model"] = model
        drift = features.get("drift")
        if drift is not None:
            if not isinstance(drift, dict):
                raise ValueError("market panel feature 'drift' must be an object")
            extra["drift"] = drift
        dashboard = build_market_dashboard(
            as_of=datetime.fromisoformat(snapshot["as_of"]),
            market=features.get("market", "XNYS"),
            regime=regime,
            breadth=_panel_numbers("market", "breadth", features["breadth"]),
            volatility=_panel_numbers("market", "volatility", features["volatility"]),
            indices=_panel_numbers("market", "indices", features["indices"]),
            features_hash=snapshot["features_hash"],
            **extra,
        )
        return serve(
            _with_requested_as_of(_dump(dashboard), stamp, snapshot["as_of"]),
            "computed",
        )

    def sector_panel(
        self, as_of: str | datetime | None, *, name: Optional[str] = None
    ) -> dict[str, Any]:
        """Read one sector (or every sector) from the materialized sector vector.

        ``janus features materialize --from-store --entity-id panel:sector``
        writes the ``benchmark`` and one row per sector; this method validates
        the rows against the dashboard contract and refuses a blank,
        duplicated or non-numeric row instead of rendering a zeroed table. A
        sector that the vector does not carry is ``not_materialized`` and names
        the sector.

        ``as_of=None`` names no instant at all — the form a resource URI takes
        when the transport cannot carry ``?as_of=`` — and reads the newest
        materialization (#451). Only a missing vector then falls back to the
        read instant, as every ``not_materialized`` payload does.
        """

        self.require_resource(
            "janus://sector" if name is None else "janus://sector/{name}"
        )
        if name is not None:
            name = _panel_sector_name(name, label="sector name")
        stamp = None if as_of is None else _parse_time(as_of)
        snapshot = FeatureStore(self.store).snapshot(
            SECTOR_PANEL_ENTITY, _NEWEST_AS_OF if stamp is None else stamp
        )
        if snapshot is None:
            payload = _not_materialized(
                "sector",
                entity_id=SECTOR_PANEL_ENTITY,
                as_of=datetime.now(timezone.utc) if stamp is None else stamp,
            )
            if name is not None:
                payload["sector"] = name
            return payload
        features = snapshot["features"]
        benchmark = features.get("benchmark")
        if not isinstance(benchmark, str) or not benchmark.strip():
            raise ValueError(
                "sector panel feature 'benchmark' must be a non-empty string"
            )
        rows = features.get("sectors")
        if not isinstance(rows, list):
            raise ValueError("sector panel feature 'sectors' must be a list of objects")
        if not rows:
            raise ValueError(
                f"sector panel {SECTOR_PANEL_ENTITY!r} at {snapshot['as_of']} "
                "has no sector rows"
            )
        validated: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"sector row {index} must be an object")
            sector_name = row.get("sector")
            if not isinstance(sector_name, str) or not sector_name.strip():
                raise ValueError(
                    f"sector row {index} field 'sector' must be a non-empty string"
                )
            if sector_name in seen:
                raise ValueError(
                    f"duplicate sector {sector_name!r} in sector panel "
                    f"{SECTOR_PANEL_ENTITY!r}"
                )
            seen.add(sector_name)
            missing = [field for field in _SECTOR_ROW_FIELDS if field not in row]
            if missing:
                raise ValueError(
                    f"sector {sector_name!r} is missing field(s): "
                    f"{', '.join(missing)}"
                )
            quadrant = row["quadrant"]
            if not isinstance(quadrant, str) or not quadrant.strip():
                raise ValueError(
                    f"sector {sector_name!r} field 'quadrant' must be a "
                    "non-empty string"
                )
            clean = dict(row)
            for field in _SECTOR_ROW_NUMBERS:
                clean[field] = _panel_number(
                    "sector", f"{sector_name!r} field {field!r}", row[field]
                )
            validated.append(clean)
        if name is not None:
            selected = [row for row in validated if row["sector"] == name]
            if not selected:
                return _not_materialized(
                    "sector",
                    entity_id=SECTOR_PANEL_ENTITY,
                    as_of=datetime.fromisoformat(snapshot["as_of"]),
                    requested_as_of=stamp,
                    sector=name,
                )
            validated = selected
        frame = pd.DataFrame(validated).set_index("sector")
        dashboard = build_sector_dashboard(
            as_of=datetime.fromisoformat(snapshot["as_of"]),
            benchmark=benchmark,
            sectors=frame,
            features_hash=snapshot["features_hash"],
        )
        payload = _dump(dashboard)
        if stamp is None:
            # Nothing was requested, so there is nothing to echo beside the
            # selected vector's own stamp (#451 AC2/AC4).
            return serve(payload, "computed")
        return serve(
            _with_requested_as_of(payload, stamp, snapshot["as_of"]), "computed"
        )

    def stock_panel(self, entity_id: str, as_of: str | datetime) -> dict[str, Any]:
        """Read one entity's stock dashboard, or say why it is missing.

        ``janus://stock/{entity}`` has no meaningful bare form, so the transport
        composes the URI from the entity it was asked for; a missing
        materialization names the entity and the command that writes it.
        """

        self.require_resource("janus://stock/{entity}")
        entity_id = _panel_entity(entity_id, label="entity id")
        stamp = _parse_time(as_of)
        dashboard = self.stock_dashboard(entity_id, stamp)
        if dashboard is None:
            return _not_materialized(
                "stock", entity_id=entity_id, as_of=stamp
            )
        return _with_requested_as_of(dashboard, stamp, dashboard["as_of"])

    def casefile_export(
        self,
        entity_ids: list[str],
        as_of: str | datetime,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Freeze one research case file at ``as_of``; never write an output.

        The case file is the same pure read the CLI seals: ``build_casefile``
        sorts and dedupes the ids, refuses a naive cut, bounds both the entity
        count and the limit, and excludes future rows. The MCP surface adds no
        output path, so there is no directory, file or blob to write. A store
        that cannot be read is a named ``store_unavailable`` refusal, not a
        traceback or a partially built payload.
        """

        self.require_read("janus_casefile_export")
        from ..review.casefile import build_casefile

        try:
            return build_casefile(
                self.store, entity_ids, as_of=as_of, limit=limit
            ).to_dict()
        except (sqlite3.Error, OSError) as exc:
            raise CasefileToolError(
                "store_unavailable", "the store is unavailable"
            ) from exc

    def beliefbench(
        self, scenarios_path: str, baseline: str = "always_up"
    ) -> dict[str, Any]:
        self.require_read("janus_beliefbench_run")
        path = Path(scenarios_path).resolve()
        if self.scenarios_root is None:
            # No root configured is no capability: refuse instead of reading the
            # host filesystem (the old code fell through to any path) #502 AC3.
            raise PathOutsideRoot("scenario", "no scenarios root configured")
        root = self.scenarios_root.resolve()
        if path != root and root not in path.parents:
            raise PathOutsideRoot("scenario")
        check_file_size(path, purpose="scenario")
        bench = BeliefBench.load(path)
        runner: Callable[[Scenario], ScenarioResult]
        if baseline == "always_up":
            runner = ConstantBaseline(1.0)
        elif baseline == "always_down":
            runner = ConstantBaseline(0.0)
        elif baseline == "random":
            runner = RandomBaseline()
        else:
            raise ValueError("baseline must be always_up, always_down, or random")
        return asdict(bench.run(runner))

    def dump_json(self, payload: Any) -> str:
        return json.dumps(payload, indent=2, sort_keys=True, default=str)
