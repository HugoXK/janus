from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
import secrets
import sqlite3
import tempfile
import webbrowser
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, NoReturn, Optional, Sequence, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import typer

from . import __version__, metrics as metrics_module
from .config import load_settings
from .contracts import SCHEMA_VERSION, check_schema, write_schema
from .data.blob import NEAR_DUPLICATE_DEFAULT_THRESHOLD, LocalBlobStore, find_near_duplicates
from .data.licensing import (
    LICENSE_AUDIT_KINDS,
    SHIPPED_SOURCES,
    LicenseConfigError,
    LicenseExportDenied,
    format_posture,
    guard_outbound,
    license_offenders,
    load_postures,
    resolve_posture,
)
from .data.transcripts import (
    TranscriptConflictError,
    TranscriptDocumentError,
    TranscriptError,
    TranscriptNotFoundError,
    TranscriptStore,
    parse_transcript,
)
from .analysis.consensus import ConsensusError, ConsensusStore, revision, surprise
from .analysis.factors import (
    FACTORS_V1,
    FactorDataError,
    FactorInputError,
    factor_exposures,
    load_panel_csv,
)
from .analysis.event_templates import (
    DEFAULT_MIN_N,
    DEFAULT_SURPRISE_THRESHOLD_PCT,
    DEFAULT_WINDOWS,
    EventTemplateDataError,
    EventTemplateInputError,
    apply_template,
    build_templates,
    load_events_csv,
    load_template,
)
from .brief.schedule import (
    JOB_KINDS,
    JobKind,
    BriefRunError,
    BriefScheduleError,
    load_brief_schedule,
    read_run_status,
    run_scheduled_brief,
)
from .analysis.drift import (
    DriftDataError,
    DriftInputError,
    DriftPolicyError,
    blocked_lines,
    drift_hash,
    evaluate,
    iso_z,
    load_policy,
    load_rows_csv,
    metric_line,
)
from .analysis.earnings import (
    EarningsDataError,
    EarningsInputError,
    EarningsQuality,
    analyze_margins,
    cash_quality,
    cfo_coverage,
    margin_stability,
    quality_hash,
    restatements,
)
from .data.health import (
    LoadedRuns,
    SourceHealthError,
    health_score,
    insufficient_health,
    load_runs,
)
from .data.macro import (
    MacroInputError,
    load_macro_observations,
    macro_calendar,
    macro_vintages,
    parse_release_date,
)
from .analysis.macro_betas import (
    STATUS_OK,
    FactorSpec,
    MacroBetaConfig,
    MacroBetaDataError,
    MacroBetaInputError,
    MacroBetaSeriesMissing,
    load_factor_series,
    macro_betas,
)
from .analysis.options import (
    DEFAULT_MAX_AGE_HOURS,
    InsufficientData,
    OptionsError,
    _mid,
    implied_features,
    parse_snapshot,
    select_snapshot,
)
from .analysis.pricing import (
    IVNotConverged,
    IVOutOfRange,
    NoArbitrageViolation,
    PricingInputError,
    greeks,
    implied_volatility,
)
from .data.options_import import OptionImportError, load_option_chain
from .analysis.short_interest import (
    DEFAULT_MAX_AGE_DAYS as SHORT_INTEREST_MAX_AGE_DAYS,
    MAX_AGE_DAYS_LIMIT as SHORT_INTEREST_MAX_AGE_DAYS_LIMIT,
    ShortInterestError,
    ShortInterestInsufficient,
    short_interest_features,
)
from .data.short_interest_import import ShortInterestImportError, load_short_interest
from .data.sentiment_import import (
    DEFAULT_IMPORT_SOURCE, SentimentImportError, load_sentiment_observations,
    load_stored_sentiment_items, store_sentiment_observations,
)
from .analysis.sentiment import (
    DEFAULT_HALF_LIFE_HOURS as SENTIMENT_HALF_LIFE_HOURS,
    SentimentInputError,
    load_sentiment_items,
    sentiment_features,
)
from .eval.financebench import (
    DEFAULT_LIMIT,
    FinanceBenchError,
    load_financebench,
    run_arm,
)
from .eval.finben import evaluate as evaluate_finben
from .eval.investorbench import evaluate as evaluate_investorbench
from .eval.stockbench import evaluate as evaluate_stockbench
from .demo import run_demo
from .eval.beliefbench import (
    BeliefBenchPackError,
    build_manifest,
    contamination_report,
    load_pack,
    pack_coverage,
    verify_holdout_digest,
    write_manifest,
)
from .eval.baselines import run_baselines
from .analysis.liquidity import CapacityBand
from .eval.execution import (
    EntityLiquidity,
    ExecutionConfig,
    ExecutionInputError,
    ExecutionOrder,
    simulate_execution,
)
from .eval.bundle import BundleError, create_bundle, verify_bundle
from .eval.leakage import (
    LeakageError,
    fuzz_temporal_guard,
    leaky_guard,
    load_temporal_rows,
    published_guard,
)
from .logging import configure_logging
from .forecast import hierarchical
from .forecast.quantile_coverage import level_span, quantile_coverage_report
from .forecast.risk import RiskCard, RiskError, RiskStore
from .forecast.registry import (
    ArtifactCorruptError,
    ArtifactNotFoundError,
    ModelArtifact,
    ModelRegistry,
)
from .memory.maintenance import (
    BackupError,
    RestoreError,
    backup,
    integrity_check,
    restore,
    stats,
    vacuum,
    verify_backup,
)
from .memory.audit import AuditChain, AuditCheckpoint, AuditError
from .memory.encryption import EncryptionError
from .memory.entities import EntityGraph, audit_entity_ids
from .memory.migrations import apply_migrations, current_version
from .memory.retention import (
    RetentionPolicy,
    RetentionRule,
    apply_retention,
    export_redacted,
)
from .memory.retention_schedule import (
    RetentionScheduleError,
    load_audit_checkpoint_schedule,
    load_schedule,
    run_scheduled_retention,
)
from .memory.dead_letter_scrub import (
    RotationRecord,
    apply_scrub,
    dry_run as dead_letter_dry_run,
    load_report,
    run_drill,
    write_report as write_scrub_report,
)
from .memory.models import ObservationKind
from .memory.corporate_actions import CorporateActionLedger
from .memory.encryption_cli import keys_app
from .memory.provenance import ProvenanceError, ProvenanceTracer
from .memory.security_master import SecurityMaster
from .memory.spans import SpanStore
from .review.report import build_research_report
from .thesis.lifecycle import LifecycleError
from .memory.snapshot_archive import (
    export_snapshot,
    import_snapshot,
    missing_as_of_error,
    verify_snapshot,
)
from .release import DEFAULT_KEY_ENV, SIGNATURE_NAME, ReleaseError, read_signing_key, verify_dist
from .release import write_manifest as write_release_manifest
from .release import write_signature
from .memory.store import JanusStore


app = typer.Typer(
    add_completion=False,
    help="Janus — a market agent with memory and foresight.",
)
config_app = typer.Typer(help="Inspect and validate local configuration.")
schema_app = typer.Typer(help="Export and verify the domain contract schema.")
model_app = typer.Typer(help="Inspect content-addressed model artifacts.")
persona_app = typer.Typer(help="Inspect personas and run calibration tournaments.")
share_app = typer.Typer(help="Approval-first, signed sharing.")
team_app = typer.Typer(
    help="Shared workspace and per-caller stores."
)
team_audit_app = typer.Typer(
    help="Project every caller store's MCP audit trail into one export."
)
forecast_app = typer.Typer(help="Create, list, and settle forecasts.")
hierarchical_app = typer.Typer(help="Partial-pooling hierarchical direction model.")
forecast_app.add_typer(hierarchical_app, name="hierarchical")
review_app = typer.Typer(help="Debrief and calibration review.")
thesis_app = typer.Typer(help="Cite, query, and verify thesis lifecycle transitions.")
calibration_app = typer.Typer(
    help="Decay-weighted recalibration, drift, and pinned calibrator versions."
)


app.add_typer(config_app, name="config")
app.add_typer(schema_app, name="schema")
app.add_typer(model_app, name="model")
app.add_typer(persona_app, name="persona")
app.add_typer(forecast_app, name="forecast")
app.add_typer(review_app, name="review")
app.add_typer(thesis_app, name="thesis")
app.add_typer(calibration_app, name="calibration")
blob_app = typer.Typer(help="Inspect and garbage-collect content-addressed blobs.")
security_app = typer.Typer(help="Resolve point-in-time securities.")
universe_app = typer.Typer(help="Query point-in-time universe membership.")
actions_app = typer.Typer(help="Inspect corporate actions and price adjustments.")
spans_app = typer.Typer(help="Inspect exact source spans and citations.")
retention_app = typer.Typer(help="Apply retention and export redacted data.")
deadletter_app = typer.Typer(
    help="Scrub credentials from dead-letter rows written before the write-path fix."
)
mcp_app = typer.Typer(
    help="Inspect scoped MCP approvals and audit records, and manage caller stores."
)
mcp_audit_app = typer.Typer(
    help="Show the append-only MCP audit trail and its retention counters."
)
tenant_app = typer.Typer(
    help="Adopt the legacy store into a caller namespace and inspect namespaces."
)
entity_app = typer.Typer(help="Resolve and inspect the entity graph.")
audit_app = typer.Typer(
    help="Verify the tamper-evident audit chain and audit brief citations."
)
db_app = typer.Typer(help="Check, back up, and maintain the SQLite store.")
transcript_app = typer.Typer(help="Import and query earnings-call transcripts.")
consensus_app = typer.Typer(help="Import and query consensus estimates and guidance.")
fx_app = typer.Typer(help="Record and resolve point-in-time FX rates.")
eval_app = typer.Typer(
    help="Run evaluation harnesses: operator-supplied benchmarks and the committed BeliefBench pack."
)
packs_app = typer.Typer(
    help="Verify versioned scenario packs and build a multi-pack leaderboard."
)
retrieve_app = typer.Typer(
    help="Build and query a point-in-time document index with exact citation spans."
)
exec_app = typer.Typer(
    help="Simulate fills, costs and capacity for a batch of orders over recorded liquidity."
)
factors_app = typer.Typer(help="Cross-sectional factor exposures.")
app.add_typer(factors_app, name="factors")
events_app = typer.Typer(help="Empirical event impact templates.")
app.add_typer(events_app, name="events")
release_app = typer.Typer(help="Build and verify the deterministic release manifest.")
app.add_typer(release_app, name="release")
risk_app = typer.Typer(help="Write, approve and verify model risk cards.")
briefs_app = typer.Typer(help="Run the scheduled daily brief once.")
app.add_typer(briefs_app, name="briefs")
features_app = typer.Typer(help="Feature catalog queries and drift SLO gates.")
app.add_typer(features_app, name="features")
sources_app = typer.Typer(help="Inspect ingestion-source health.")
app.add_typer(sources_app, name="sources")
macro_app = typer.Typer(help="Point-in-time macro release calendar and vintage graph.")
calendar_app = typer.Typer(help="Point-in-time trading calendars: sessions, holidays, half-days.")
app.add_typer(macro_app, name="macro")
app.add_typer(calendar_app, name="calendar")
options_app = typer.Typer(
    help="Read options-implied features from stored chain snapshots."
)
sentiment_app = typer.Typer(
    help="Score local sentiment rows with source credibility and exponential decay."
)
short_interest_app = typer.Typer(
    help="Import offline short-interest snapshots and read them at an as-of cut."
)
app.add_typer(share_app, name="share")
app.add_typer(team_app, name="team")
team_app.add_typer(team_audit_app, name="audit")
app.add_typer(blob_app, name="blob")
app.add_typer(security_app, name="security")
app.add_typer(universe_app, name="universe")
app.add_typer(actions_app, name="actions")
app.add_typer(keys_app, name="keys")
app.add_typer(spans_app, name="spans")
app.add_typer(retention_app, name="retention")
app.add_typer(deadletter_app, name="dead-letter")
app.add_typer(mcp_app, name="mcp")
mcp_app.add_typer(mcp_audit_app, name="audit")
mcp_app.add_typer(tenant_app, name="tenant")
app.add_typer(entity_app, name="entity")
app.add_typer(audit_app, name="audit")
app.add_typer(db_app, name="db")
app.add_typer(transcript_app, name="transcript")
app.add_typer(consensus_app, name="consensus")
app.add_typer(fx_app, name="fx")
app.add_typer(eval_app, name="eval")
eval_app.add_typer(packs_app, name="packs")
app.add_typer(retrieve_app, name="retrieve")
app.add_typer(risk_app, name="risk")
portfolio_app = typer.Typer(
    help="Paper portfolio: sizing, an append-only ledger, rebalancing and limits."
)
app.add_typer(portfolio_app, name="portfolio")
fundamentals_app = typer.Typer(help="Point-in-time fundamentals and earnings quality.")
app.add_typer(fundamentals_app, name="fundamentals")
app.add_typer(options_app, name="options")
app.add_typer(sentiment_app, name="sentiment")
app.add_typer(short_interest_app, name="short-interest")
app.add_typer(exec_app, name="exec")


@app.callback(invoke_without_command=True)
def _configure_cli(
    ctx: typer.Context,
    log_format: str = typer.Option("text", "--log-format", help="Log format: text or json"),
    log_level: str = typer.Option(
        "INFO", "--log-level", help="DEBUG, INFO, WARNING, ERROR, CRITICAL"
    ),
    show_version: bool = typer.Option(
        False,
        "--version",
        is_eager=True,
        help="Print the installed version and exit; same output as `janus version`.",
    ),
) -> None:
    """Configure structured logging for every command."""

    # Release install checks (`pip install dist/*.whl && janus --version`) need
    # the version without a subcommand; keep the text identical to `janus version`.
    if show_version:
        typer.echo(f"janus {__version__} (schema {SCHEMA_VERSION})")
        raise typer.Exit()

    # A bare `janus` is a typo'd invocation, not a success: print the help and
    # exit 2, the code Typer's own "Missing command" used to use. Silently
    # exiting 0 would make `janus > run.log` look like a clean run.
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(code=2)

    try:
        configure_logging(log_level, log_format)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command()
def version(
    as_json: bool = typer.Option(False, "--json", help="Emit a machine-readable object"),
) -> None:
    """Print the Janus version and domain schema version."""

    if as_json:
        typer.echo(
            json.dumps(
                {"version": __version__, "schema_version": SCHEMA_VERSION},
                sort_keys=True,
            )
        )
        return
    typer.echo(f"janus {__version__} (schema {SCHEMA_VERSION})")


@app.command()
def demo() -> None:
    """Run the offline end-to-end demonstration."""

    run_demo()


def _parse_entities(raw: str) -> list[str]:
    """Validate a comma-separated entity list without opening a store."""

    from .memory.entities import EntityIdError, check_entity_id

    wanted: list[str] = []
    for value in raw.split(","):
        text = value.strip()
        if not text:
            continue
        try:
            entity = check_entity_id(text)
        except EntityIdError as exc:
            raise typer.BadParameter(str(exc)) from exc
        if entity not in wanted:
            wanted.append(entity)
    if not wanted:
        raise typer.BadParameter("--entities needs at least one entity id")
    return wanted


def _quickstart_counts(store: JanusStore) -> dict[str, int]:
    """Row counts for the three surfaces a first-time reader looks for."""

    queries = {
        "observations": "SELECT COUNT(*) FROM observation",
        "theses": "SELECT COUNT(*) FROM thesis",
        "forecasts": "SELECT COUNT(*) FROM prediction",
    }
    counts: dict[str, int] = {}
    for name, sql in queries.items():
        row = store.connection.execute(sql).fetchone()
        counts[name] = int(row[0]) if row is not None else 0
    return counts


def _latest_price_as_of(
    store: JanusStore,
    entities: Sequence[str],
    fallback: datetime,
    *,
    ceiling: Optional[datetime] = None,
) -> datetime:
    """The newest price instant visible for the quickstart entities.

    Materializing at the newest input row rather than at the wall clock keeps a
    re-run idempotent: the same rows produce the same ``as_of`` and the same
    source digest, so the second run is a no-op instead of a revision. A daily
    bar is stamped at the end of its UTC day, so ``ceiling`` keeps a same-day
    run from materializing at an instant later than the clock: that vector would
    be invisible to the console's default ``as_of=now`` read.
    """

    if not entities:
        return fallback
    placeholders = ", ".join("?" for _ in entities)
    sql = (
        f"SELECT MAX(published_at) FROM observation "  # noqa: S608  # placeholders are ? markers; ids travel as bound parameters
        f"WHERE kind = 'price' AND entity_id IN ({placeholders})"
    )
    params: list[str] = list(entities)
    if ceiling is not None:
        sql += " AND published_at <= ?"
        params.append(ceiling.astimezone(timezone.utc).isoformat())
    row = store.connection.execute(sql, tuple(params)).fetchone()
    if row is None or row[0] is None:
        return fallback
    # The row was written by the store, so it is aware; routing it through the
    # one timestamp parser keeps every instant in this module on the same path.
    return _stamp_option(str(row[0])).astimezone(timezone.utc)


def _materialize_panel(
    store: JanusStore,
    entity_id: str,
    stamp: datetime,
    *,
    benchmark: Optional[str],
    universe: Optional[Sequence[str]] = None,
    indices: Optional[Sequence[tuple[str, str]]] = None,
    sectors: Optional[Sequence[tuple[str, str]]] = None,
) -> str:
    from .analysis.feature_store import FeatureStore
    from .analysis.panel_features import build_features, materialize_build

    build = build_features(
        store,
        entity_id,
        stamp,
        benchmark=benchmark,
        universe=universe,
        indices=indices,
        sectors=sectors,
    )
    return materialize_build(FeatureStore(store), entity_id, stamp, build)


def _dead_letter_entities(store: JanusStore, run_id: str) -> list[str]:
    """The entity ids one ingest run left in the dead-letter queue."""

    rows = store.connection.execute(
        "SELECT DISTINCT entity_id FROM ingestion_dead_letter WHERE run_id = ? "
        "ORDER BY entity_id",
        (run_id,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _ingest_once(
    adapter: Any,
    *,
    store: JanusStore,
    entities: Sequence[str],
    first: datetime,
    last: datetime,
    retries: int,
    concurrency: int,
    settings: Any,
) -> Any:
    """Run one scheduler pass and always close the adapter."""

    from .data.scheduler import IngestionScheduler

    scheduler = IngestionScheduler(
        store,
        retries=retries,
        max_concurrency=concurrency,
        settings=settings,
    )
    try:
        return scheduler.run(adapter, list(entities), first, last)
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            close()


def _quickstart_real(
    *,
    db: Optional[str],
    source: str,
    entities: Optional[str],
    start: Optional[str],
    end: Optional[str],
    benchmark: str,
    as_of: Optional[datetime],
    skip_ingest: bool,
    stocks: bool,
) -> None:
    """Ingest the default US universe and materialize the console panels.

    The command exists because the console reads feature vectors, not raw
    observations. A fresh ``janus serve`` therefore has nothing to draw, and the
    previous first-run path asked the reader to discover two undocumented
    commands. This path is deliberately explicit about every input: the source,
    the window, the entities, and the instant the vectors are computed at.
    """

    from .analysis.panel_features import (
        MARKET_PANEL_ENTITY,
        SECTOR_ETFS,
        SECTOR_PANEL_ENTITY,
    )
    from .data.licensing import LicenseRefusal
    from .data.registry import SourceUnavailable, build_source
    from .data.scheduler import IngestionResult

    settings = load_settings()
    now = datetime.now(timezone.utc)
    last = _window_option(end, "--end", end_of_day=True) if end else now
    first = (
        _window_option(start, "--start")
        if start
        else last - timedelta(days=365 * 3)
    )
    if first > last:
        raise typer.BadParameter("--start must not be after --end")

    if entities:
        wanted = _parse_entities(entities)
    else:
        wanted = ["SPY", "QQQ", "IWM", *(symbol for symbol, _ in SECTOR_ETFS)]
    if benchmark not in wanted:
        wanted.append(benchmark)
        typer.echo(f"note:          added benchmark {benchmark} to --entities")

    typer.echo("Janus quickstart --real")
    typer.echo(f"source:        {source}")
    typer.echo(
        f"window:        {first.date().isoformat()} -> {last.date().isoformat()}"
    )
    typer.echo(f"entities:      {', '.join(wanted)}")

    stored = failed = store_failed = 0
    failed_entities: list[str] = []
    if skip_ingest:
        typer.echo("ingest:        skipped (--skip-ingest)")
    else:
        try:
            adapter = build_source(source, settings)
        except SourceUnavailable as exc:
            if source.strip().lower() == "yfinance":
                typer.echo(f"error [data-extra]: {exc}", err=True)
                typer.echo(
                    "install the optional data extra: uv sync --extra data "
                    "(or pip install 'janus-market[data]')",
                    err=True,
                )
            else:
                typer.echo(f"error [source]: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        store = _open_store(db or settings.database)
        try:
            result = _ingest_once(
                adapter,
                store=store,
                entities=wanted,
                first=first,
                last=last,
                retries=3,
                concurrency=1,
                settings=settings,
            )
            if isinstance(result, IngestionResult):
                stored, failed = result.stored, result.failed
                store_failed = result.store_failed
                if failed:
                    failed_entities = _dead_letter_entities(store, result.run_id)
        finally:
            store.close()
        if isinstance(result, LicenseRefusal):
            typer.echo(
                f"error [license]: source {result.source!r} refused "
                f"code={result.code} run={result.run_id}",
                err=True,
            )
            raise typer.Exit(code=3)
        if failed and not store_failed:
            # One bounded retry over just the failed entities. A flaky source
            # must not cost the reader the whole first run, and a retry on a
            # fresh connection is the cheapest way to survive a transient
            # store/network refusal before drawing the desk from the rows that
            # were stored.
            names = ", ".join(failed_entities) if failed_entities else "the failed entities"
            typer.echo(f"retry:         {names}", err=True)
            try:
                retry_adapter = build_source(source, settings)
            except SourceUnavailable:
                retry_adapter = None
            if retry_adapter is not None:
                store = _open_store(db or settings.database)
                try:
                    retried = _ingest_once(
                        retry_adapter,
                        store=store,
                        entities=failed_entities or wanted,
                        first=first,
                        last=last,
                        retries=3,
                        concurrency=1,
                        settings=settings,
                    )
                    if isinstance(retried, IngestionResult):
                        stored += retried.stored
                        failed = retried.failed
                        store_failed = retried.store_failed
                        failed_entities = (
                            _dead_letter_entities(store, retried.run_id)
                            if failed
                            else []
                        )
                finally:
                    store.close()
        if store_failed:
            # The store keeps every entity's rows that did commit; only the
            # rejected entities were rolled back. Say that, and exit 1
            # deliberately: the run did not ingest the entities that were
            # asked for, so no desk is drawn from a partial pass (#837).
            typer.echo(
                f"error [store]: {store_failed} entity(s) were rejected by the "
                f"store (see dead letters); {stored} observation(s) were already "
                "written and are kept",
                err=True,
            )
            raise typer.Exit(code=1)
        typer.echo(f"ingested:      {stored} stored, {failed} failed")
        if failed and stored == 0:
            # A second run over an already-populated store can fail every fetch
            # and still have a drawable desk. Only abort when there is nothing
            # to draw, not merely because this pass stored no new row.
            store = _open_store(db or settings.database)
            try:
                existing = bool(
                    set(wanted) & set(store.entities_with_observations_as_of(now))
                )
            finally:
                store.close()
            if not existing:
                typer.echo(
                    "error [ingest]: no row was stored; fix the source and rerun",
                    err=True,
                )
                raise typer.Exit(code=1)
            typer.echo(
                "note:          source stored nothing new; continuing with the "
                "rows already in the store"
            )
        if failed:
            typer.echo(
                f"warning:       {failed} entity(s) are still in the dead-letter "
                f"queue; the stored rows are kept and the panels are built from "
                f"what is visible",
                err=True,
            )
            names = ",".join(failed_entities) if failed_entities else "<failed entities>"
            retry = (
                f"janus ingest --source {source} --entities {names} "
                f"--start {first.isoformat()} --end {last.isoformat()}"
            )
            if db:
                retry += f" --db {db}"
            typer.echo(f"retry later:   {retry}", err=True)

    store = _open_store(db or settings.database)
    try:
        stamp = (
            as_of
            if as_of is not None
            else _latest_price_as_of(store, wanted, now, ceiling=now)
        )
        typer.echo(f"as_of:         {stamp.isoformat()}")

        # Materialize only from entities the store can actually see at the cut.
        # A partial ingest must not make the whole panel fail on a symbol whose
        # rows never landed; the surviving cross-section is named in the report.
        available = {
            symbol
            for symbol in store.entities_with_observations_as_of(stamp)
            if symbol in wanted
        }
        missing = [symbol for symbol in wanted if symbol not in available]
        if missing:
            typer.echo(f"missing:       {', '.join(missing)} (no visible rows)")
        universe = [
            symbol
            for symbol in ("SPY", "QQQ", "IWM")
            if symbol in available and symbol != benchmark
        ]
        indices: list[tuple[str, str]] = [
            (symbol, symbol) for symbol in ("SPY", "QQQ", "IWM") if symbol in available
        ]
        if not indices:
            indices = [(benchmark, benchmark)]
        sectors = [
            (symbol, name) for symbol, name in SECTOR_ETFS if symbol in available
        ]

        try:
            market_digest = _materialize_panel(
                store,
                MARKET_PANEL_ENTITY,
                stamp,
                benchmark=benchmark,
                universe=universe,
                indices=indices,
            )
        except ValueError as exc:
            typer.echo(f"error [panel:market]: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        typer.echo(f"panel:market   {market_digest}")

        if sectors:
            # A sector whose history is too short is dropped from this run, not
            # promoted into a failed command. The market panel above already
            # drew the desk from what is visible, so a single thin symbol must
            # not take that desk away; the next ingest can fill it in.
            from .analysis.panel_features import (
                MIN_SECTOR_OBSERVATIONS,
                price_frame,
            )

            usable: list[tuple[str, str]] = []
            dropped: list[str] = []
            for symbol, name in sectors:
                rows = len(price_frame(store, symbol, stamp))
                if rows >= MIN_SECTOR_OBSERVATIONS:
                    usable.append((symbol, name))
                else:
                    dropped.append(f"{symbol} ({rows} of {MIN_SECTOR_OBSERVATIONS})")
            if dropped:
                typer.echo(
                    "panel:sector   dropped: "
                    + ", ".join(dropped)
                    + " visible closes; the rest of the desk is unchanged"
                )
            if not usable:
                typer.echo(
                    "panel:sector   skipped: no sector ETF has "
                    f"{MIN_SECTOR_OBSERVATIONS} visible closes at this cut"
                )
            else:
                try:
                    sector_digest = _materialize_panel(
                        store,
                        SECTOR_PANEL_ENTITY,
                        stamp,
                        benchmark=benchmark,
                        sectors=usable,
                    )
                except ValueError as exc:
                    # The market panel was written. Refusing here would exit 2
                    # after the command printed that the desk was drawn, so a
                    # sector-only failure is named and skipped instead (#837).
                    typer.echo(f"panel:sector   skipped: {exc}", err=True)
                else:
                    typer.echo(f"panel:sector   {sector_digest}")
        else:
            requested = any(symbol in wanted for symbol, _ in SECTOR_ETFS)
            reason = (
                "no sector ETF with visible rows"
                if requested
                else "no sector ETF in --entities"
            )
            typer.echo(f"panel:sector   skipped: {reason}")

        if stocks:
            materialized = 0
            for symbol in [name for name in wanted if name in available]:
                try:
                    _materialize_panel(
                        store,
                        symbol,
                        stamp,
                        benchmark=None if symbol == benchmark else benchmark,
                    )
                except ValueError as exc:
                    typer.echo(f"  skipped stock {symbol}: {exc}", err=True)
                else:
                    materialized += 1
            typer.echo(f"stocks:        {materialized} materialized")
    finally:
        store.close()


@app.command()
def quickstart(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    serve_api: bool = typer.Option(
        False, "--serve", help="Start the local API after setup"
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host"),
    port: int = typer.Option(8766, "--port", help="Bind port"),
    real: bool = typer.Option(
        False,
        "--real",
        help="Ingest the default US universe and materialize the console panels",
    ),
    source: str = typer.Option(
        "yfinance", "--source", help="Source used by --real"
    ),
    entities: Optional[str] = typer.Option(
        None, "--entities", help="Comma-separated entity ids used by --real"
    ),
    start: Optional[str] = typer.Option(
        None, "--start", help="First instant used by --real (default: three years back)"
    ),
    end: Optional[str] = typer.Option(
        None, "--end", help="Last instant used by --real (default: now)"
    ),
    benchmark: str = typer.Option(
        "SPY", "--benchmark", help="Benchmark symbol used by --real"
    ),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Materialization instant used by --real (default: newest price row visible now)",
    ),
    skip_ingest: bool = typer.Option(
        False, "--skip-ingest", help="Only materialize rows already in the store"
    ),
    stocks: bool = typer.Option(
        True, "--stocks/--no-stocks", help="Also materialize one vector per entity"
    ),
    open_browser: bool = typer.Option(
        False, "--open", help="Open the console in the default browser"
    ),
) -> None:
    """Initialise a local store and print the shortest path, or run --real.

    With ``--real`` the command checks the optional data adapter, ingests the
    default US universe, materializes the console panels and one vector per
    entity, and can continue straight into ``janus serve``. Without it the
    command only opens or creates the store and reports the current counts.
    """

    cut = _as_of_option(as_of) if as_of else None
    if cut is not None and not real:
        typer.echo("note: --as-of only selects the --real materialization instant")
    if real:
        _quickstart_real(
            db=db,
            source=source,
            entities=entities,
            start=start,
            end=end,
            benchmark=benchmark,
            as_of=cut,
            skip_ingest=skip_ingest,
            stocks=stocks,
        )

    settings = load_settings()
    store = _open_store(db)
    try:
        counts = _quickstart_counts(store)
    finally:
        store.close()

    path = db or settings.display_database()
    typer.echo("Janus quickstart")
    typer.echo(f"version:      {__version__} (schema {SCHEMA_VERSION})")
    typer.echo(f"database:     {path}")
    typer.echo(f"observations: {counts['observations']}")
    typer.echo(f"theses:       {counts['theses']}")
    typer.echo(f"forecasts:    {counts['forecasts']}")
    typer.echo("")
    if counts["observations"] == 0:
        typer.echo("The store is empty. Ingest a source to write the first rows.")
    typer.echo("Next:")
    if real:
        typer.echo("  janus doctor          # verify the panels at the current cut")
    else:
        typer.echo(
            "  janus ingest --source yfinance --entities AAPL "
            "--start 2024-01-01 --end 2024-12-31"
        )
        typer.echo("  janus quickstart --serve --real   # or the whole real-data path")
    typer.echo(f"  janus serve --db {path}")
    if open_browser and not serve_api:
        typer.echo("note: --open starts the local API too (like --serve).")
        serve_api = True
    if open_browser or (real and serve_api):
        typer.echo(f"console:      http://{host}:{port}/")
        webbrowser.open(f"http://{host}:{port}/")
    if serve_api:
        serve(host=host, port=port, db=db, team_tokens=None, audit_log=None)


@app.command()
def doctor(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Point in time to diagnose (default: now)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Diagnose the store, the data extra, and what the console can draw.

    The console reads materialized feature vectors, so a non-empty observation
    table is not enough. This command names the two state machines separately:
    what is stored, and which panels are materialized at the selected instant.
    It also says why a fresh console shows an empty desk instead of a sample.
    """

    stamp = _as_of_option(as_of) if as_of else datetime.now(timezone.utc)
    settings = load_settings()
    store = _open_store(db or settings.database)
    try:
        counts = _quickstart_counts(store)
        entities = store.entities_with_observations_as_of(stamp)
        row = store.connection.execute(
            "SELECT MAX(published_at) FROM observation WHERE published_at <= ?",
            (stamp.astimezone(timezone.utc).isoformat(),),
        ).fetchone()
        latest = row[0] if row is not None else None
        price_row = store.connection.execute(
            "SELECT MAX(published_at) FROM observation "
            "WHERE kind = 'price' AND published_at <= ?",
            (stamp.astimezone(timezone.utc).isoformat(),),
        ).fetchone()
        latest_price = price_row[0] if price_row is not None else None
        materialize_at = latest_price or stamp.isoformat()

        from .analysis.feature_store import FeatureStore

        feature_store = FeatureStore(store)
        panels: dict[str, Optional[dict[str, str]]] = {}
        for panel in ("panel:market", "panel:sector"):
            snapshot = feature_store.snapshot(panel, stamp)
            panels[panel] = (
                None
                if snapshot is None
                else {
                    "as_of": str(snapshot["as_of"]),
                    "features_hash": str(snapshot["features_hash"]),
                }
            )
    finally:
        store.close()

    spec = importlib.util.find_spec("yfinance")
    version: Optional[str] = None
    if spec is not None:
        try:
            version = importlib.metadata.version("yfinance")
        except importlib.metadata.PackageNotFoundError:
            version = None
    data_extra = {
        "name": "yfinance",
        "installed": spec is not None,
        "version": version,
    }
    checks = settings.doctor()
    config_failures = [
        check.name for check in checks if check.critical and not check.ok
    ]
    payload: dict[str, Any] = {
        "version": __version__,
        "schema_version": SCHEMA_VERSION,
        "database": db or settings.display_database(),
        "as_of": stamp.isoformat(),
        "observations": counts["observations"],
        "entities": len(entities),
        "latest_observation": latest,
        "theses": counts["theses"],
        "forecasts": counts["forecasts"],
        "data_extra": data_extra,
        "providers": {
            "tiingo_api_key": bool(settings.providers.get("tiingo_api_key")),
        },
        "serve_auth": "env" if _configured_serve_token() is not None else "generated",
        "config_failures": config_failures,
        "panels": panels,
    }
    if as_json:
        _emit_json(payload)
        return

    typer.echo("janus doctor")
    typer.echo(f"version:       {__version__} (schema {SCHEMA_VERSION})")
    typer.echo(f"database:      {payload['database']}")
    typer.echo(f"as_of:         {payload['as_of']}")
    typer.echo(f"observations:  {counts['observations']}")
    typer.echo(f"entities:      {len(entities)}")
    typer.echo(f"latest_row:    {latest or 'none'}")
    typer.echo(f"theses:        {counts['theses']}")
    typer.echo(f"forecasts:     {counts['forecasts']}")
    if data_extra["installed"]:
        suffix = f" {data_extra['version']}" if data_extra["version"] else ""
        typer.echo(f"data extra:    yfinance{suffix}")
    else:
        typer.echo(
            "data extra:    yfinance missing (install: uv sync --extra data)"
        )
    typer.echo(
        "tiingo key:    "
        + ("configured" if payload["providers"]["tiingo_api_key"] else "missing")
    )
    typer.echo(
        "api auth:      "
        + (
            f"{SERVE_AUTH_ENV} is set"
            if payload["serve_auth"] == "env"
            else "token generated at janus serve start, printed once"
        )
    )
    typer.echo(
        "config:        "
        + (
            "ok"
            if not config_failures
            else f"{', '.join(config_failures)} need attention (run janus config doctor)"
        )
    )
    for panel, status in panels.items():
        if status is None:
            typer.echo(f"{panel}: not materialized")
        else:
            typer.echo(
                f"{panel}: materialized as_of={status['as_of']} "
                f"features_hash={status['features_hash']}"
            )
    if panels.get("panel:market") is None or panels.get("panel:sector") is None:
        typer.echo("")
        typer.echo("To write the panels from stored observations:")
        typer.echo(
            "  janus features materialize --from-store --entity-id panel:market "
            f"--as-of {materialize_at} --benchmark SPY "
            "--universe SPY,QQQ,IWM --index SPY=SPY --index QQQ=QQQ --index IWM=IWM"
        )
        typer.echo(
            "  janus features materialize --from-store --entity-id panel:sector "
            f"--as-of {materialize_at} --benchmark SPY"
        )
        typer.echo(
            "  or run the whole path: janus quickstart --serve --real"
        )
        typer.echo(
            "console:       an empty desk until the missing panel is materialized; "
            "sample fixtures are opt-in and labelled."
        )
    else:
        typer.echo(
            "console:       ready at this cut; sample fixtures are opt-in and labelled."
        )


@app.command()
def metrics(
    as_json: bool = typer.Option(False, "--json", help="Emit the snapshot as JSON"),
) -> None:
    """Print this process's counters; nothing is exported.

    The snapshot is the same mapping ``metrics.snapshot()`` returns: one
    ``name{label=value,...}`` key per line in the text form, and a sorted JSON
    object with ``--json``. Reading does not reset anything, and an empty
    snapshot is success, not an error.
    """

    snapshot = metrics_module.snapshot()
    if as_json:
        typer.echo(json.dumps(snapshot, sort_keys=True))
        return
    for key, value in snapshot.items():
        typer.echo(f"{key} {value}")


@app.command()
def asof(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    when: str = typer.Argument(..., help="ISO timestamp, e.g. 2026-01-15"),
    kind: Optional[str] = typer.Option(None, help="Observation kind filter"),
    mode: str = typer.Option("published", help="published or observed"),
    snapshot: Optional[str] = typer.Option(None, help="Snapshot id filter"),
    limit: Optional[int] = typer.Option(None, help="Maximum rows"),
    offset: int = typer.Option(0, help="Rows to skip"),
    db: Optional[str] = typer.Option(None, help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit the cut as one JSON document"),
) -> None:
    """Query observations published at or before a point in time.

    ``--mode observed`` answers the same question on the ingest clock instead.
    """

    stamp = _stamp_option(when, "when")

    observation_kind = None
    if kind is not None:
        try:
            observation_kind = ObservationKind(kind)
        except ValueError as exc:
            valid = ", ".join(item.value for item in ObservationKind)
            raise typer.BadParameter(f"kind must be one of: {valid}") from exc

    load_settings()
    store = _open_store(db)
    try:
        rows = store.query_observations_as_of(
            entity,
            stamp,
            kind=observation_kind,
            mode=mode,
            snapshot_id=snapshot,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        row_keys = ("id", "entity_id", "kind", "source", "published_at", "observed_at", "value")
        document = {
            "as_of": stamp.isoformat(),
            "mode": mode,
            "snapshot": snapshot,
            "limit": limit,
            "offset": offset,
            "rows": [
                {key: row.model_dump(mode="json")[key] for key in row_keys}
                for row in rows
            ],
        }
        typer.echo(json.dumps(document, sort_keys=True))
        return
    typer.echo(
        f"{len(rows)} observation(s) for {entity} as of {stamp.isoformat()} "
        f"(mode={mode}, snapshot={snapshot or '-'})"
    )
    for row in rows:
        typer.echo(f"- {row.published_at.isoformat()} {row.kind.value} {row.source} {row.value}")


@config_app.command("show")
def config_show(
    config: Optional[Path] = typer.Option(None, "--config", help="Explicit config file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the effective settings with secrets masked."""

    settings = load_settings(config_path=config)
    data = settings.redacted()
    if as_json:
        typer.echo(json.dumps(data, indent=2, sort_keys=True))
    else:
        for key, value in data.items():
            typer.echo(f"{key}: {value}")


@config_app.command("doctor")
def config_doctor(
    config: Optional[Path] = typer.Option(None, "--config", help="Explicit config file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Check paths, timezone, clock, and provider keys."""

    settings = load_settings(config_path=config)
    checks = settings.doctor()
    if as_json:
        typer.echo(json.dumps([check.__dict__ for check in checks], indent=2, sort_keys=True))
    else:
        for check in checks:
            status = "ok" if check.ok else ("warn" if not check.critical else "FAIL")
            typer.echo(f"[{status}] {check.name}: {check.detail}")
    if any(not check.ok and check.critical for check in checks):
        raise typer.Exit(code=1)


@schema_app.command("export")
def schema_export(
    out: Path = typer.Option(Path("schemas/janus.schema.json"), "--out", help="Output path"),
) -> None:
    """Write the current domain contract schema."""

    path = write_schema(out)
    typer.echo(f"wrote {path}")


@schema_app.command("check")
def schema_check(
    path: Path = typer.Option(Path("schemas/janus.schema.json"), "--path", help="Schema to verify"),
) -> None:
    """Fail if the checked-in schema differs from the models."""

    ok, detail = check_schema(path)
    typer.echo(detail)
    if not ok:
        raise typer.Exit(code=1)


def _blob_root(root: Optional[Path]) -> Path:
    return Path(root) if root is not None else load_settings().home / "blobs"


@blob_app.command("metrics")
def blob_metrics(
    root: Optional[Path] = typer.Option(None, "--root", help="Blob store root"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show blob count and bytes on disk."""

    metrics = LocalBlobStore(_blob_root(root)).metrics()
    if as_json:
        typer.echo(json.dumps(metrics, indent=2, sort_keys=True))
    else:
        typer.echo(f"blobs={metrics['blobs']} bytes={metrics['bytes']}")


@blob_app.command("near-duplicates")
def blob_near_duplicates(
    root: Optional[Path] = typer.Option(None, "--root", help="Blob store root"),
    threshold: float = typer.Option(
        NEAR_DUPLICATE_DEFAULT_THRESHOLD, "--threshold", help="Similarity threshold in [0, 1]"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Report near-duplicate text blobs (read-only; never writes)."""

    try:
        report = find_near_duplicates(_blob_root(root), threshold=threshold)
    except ValueError as exc:
        typer.echo(f"error [near_duplicates]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return
    typer.echo(
        f"threshold={report.threshold:g} shingle_size={report.shingle_size} scanned={report.scanned} "
        f"text_blobs={report.text_blobs} skipped={len(report.skipped)} groups={len(report.groups)}"
    )
    for group in report.groups:
        typer.echo(f"group similarity={group.similarity:.6f} digests={','.join(group.digests)}")
    for digest in report.skipped:
        typer.echo(f"skipped_digest={digest}")


@blob_app.command("gc")
def blob_gc(
    root: Optional[Path] = typer.Option(None, "--root", help="Blob store root"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report without deleting"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Delete blobs that no observation references."""

    load_settings()
    result = LocalBlobStore(_blob_root(root)).gc(_open_store(db), dry_run=dry_run)
    if as_json:
        typer.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return
    parts = [
        f"scanned={result.scanned}",
        f"kept={result.kept}",
        f"skipped={result.skipped}",
        f"deleted={result.deleted}",
        f"bytes_freed={result.bytes_freed}",
    ]
    if result.vanished:
        parts.append(f"vanished={result.vanished}")
    if result.dry_run:
        parts.extend(
            (
                "dry_run=true",
                f"would_delete={result.would_delete}",
                f"would_free={result.would_free}",
            )
        )
    typer.echo(" ".join(parts))


def _open_store(db: Optional[str]) -> JanusStore:
    import sqlite3

    from .memory.encryption import EncryptionError
    from .memory.store import open_store

    settings = load_settings()
    try:
        return open_store(db or settings.database)
    except EncryptionError as exc:
        typer.echo(f"error [{exc.code}]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except (sqlite3.Error, OSError) as exc:
        # A store that cannot be opened is a documented exit 1, not a crash:
        # a missing directory, a path that is a directory, a corrupt file and
        # an unreadable path all land here. Callers get one stable line they
        # can match on, instead of a traceback nothing promises.
        detail = str(exc).strip() or exc.__class__.__name__
        typer.echo(f"error [store_unavailable]: cannot open store: {detail}", err=True)
        raise typer.Exit(code=1) from exc


def _refuse_store(detail: str) -> None:
    typer.echo(f"error [store_unavailable]: cannot open store: {detail}", err=True)
    raise typer.Exit(code=1)


def _open_existing_store(db: Optional[str]) -> JanusStore:
    """Open a store that must already exist, read-only, so a read writes nothing.

    ``_open_store`` connects read-write: it sets ``journal_mode = wal``, creates
    and migrates the schema, and a closing connection checkpoints the WAL into
    the main file. A command that promises to write nothing cannot use it, so
    this guard opens the file ``mode=ro`` for the whole command. That connection
    reads rows a live writer still holds in ``-wal`` — an ``immutable=1`` probe
    did not, and refused a healthy store as "not a Janus store" — and it never
    migrates a store built by an older binary.

    Every refusal is a named ``store_unavailable`` exit 1: no store behind the
    path, a zero-byte file, a foreign SQLite database. A store whose schema is
    behind this build is refused with the command that upgrades it, because
    migrating here would be the write this command promises not to make.
    """

    import sqlite3

    from .memory.encryption import EncryptionError
    from .memory.migrations import LATEST_VERSION
    from .memory.store import open_store

    target = db or load_settings().database
    if target.startswith("sqlite://"):
        target = target[len("sqlite://") :] or ":memory:"
    elif "://" in target:
        # Some other DSN: leave the backend seam to name the unsupported engine,
        # as it did before this guard existed.
        return _open_store(db)
    if target == ":memory:":
        return _open_store(db)
    path = Path(target)
    try:
        if not path.exists() or path.stat().st_size == 0:
            _refuse_store(f"no store at {target}")
        store = open_store(str(path), read_only=True)
    except EncryptionError as exc:
        typer.echo(f"error [{exc.code}]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except sqlite3.DatabaseError:
        _refuse_store(f"not a Janus store at {target}")
    except (sqlite3.Error, OSError) as exc:
        detail = str(exc).strip() or exc.__class__.__name__
        _refuse_store(detail)
    version = store.schema_version
    if version < 1:
        store.close()
        _refuse_store(f"not a Janus store at {target}")
    if version < LATEST_VERSION:
        store.close()
        _refuse_store(
            f"store schema version {version} is behind this build "
            f"({LATEST_VERSION}): run 'janus schema migrate --db {target}'"
        )
    return store


def _service(db: Optional[str]):
    from .mcp.service import JanusService

    return JanusService(_open_store(db))


def _emit_json(payload) -> None:
    """Emit strict JSON; non-finite numbers are an error, not a bare token."""

    try:
        text = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise typer.BadParameter(f"output is not strict JSON: {exc}") from exc
    typer.echo(text)


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite number: {value}")


def _parse_number_map(raw: str, label: str) -> dict[str, float]:
    try:
        parsed = json.loads(raw, parse_constant=_reject_constant)
        values = {str(key): float(value) for key, value in parsed.items()}
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
        raise typer.BadParameter(f"{label} must be a JSON object of finite numbers") from exc
    if any(not math.isfinite(value) for value in values.values()):
        raise typer.BadParameter(f"{label} must be a JSON object of finite numbers")
    return values


def _parse_quantile_map(raw: str) -> dict[str, Any]:
    """Parse ``--quantiles`` without coercing values.

    The quantile validator is the one place that decides what a storable level
    map is, and it has to see the caller's values as written: ``float(True)`` is
    ``1.0``, so coercing here would turn a boolean into a 100% return before the
    guard ever runs.
    """

    try:
        parsed = json.loads(raw, parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise typer.BadParameter("--quantiles must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise typer.BadParameter("--quantiles must be a JSON object")
    return parsed


def _brief_as_of(value: Optional[str]) -> datetime:
    """A bare date is midnight in the configured zone; an offset is used as written."""

    if value is None:
        return datetime.now(timezone.utc)
    if "T" in value or " " in value:
        return _stamp_option(value, "--as-of")
    zone_name = load_settings().timezone
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise typer.BadParameter(f"unknown timezone in settings: {zone_name}") from exc
    try:
        day = datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise typer.BadParameter(f"--as-of is not an ISO date: {value}") from exc
    return day.replace(tzinfo=zone).astimezone(timezone.utc)


def _brief_watchlist(raw: Optional[str]) -> list[str]:
    if raw is None:
        raw = load_settings().data.get("watchlist", [])
    items = raw.split(",") if isinstance(raw, str) else raw
    return [str(item).strip() for item in items if str(item).strip()]


@app.command()
def brief(
    entity: Optional[str] = typer.Argument(None, help="Entity id, e.g. ACME"),
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    watchlist: Optional[str] = typer.Option(
        None, "--watchlist", help="Comma-separated entities for the four-section brief"
    ),
    benchmark: Optional[str] = typer.Option(
        None, "--benchmark", help="Entity whose price history defines the regime"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the daily brief for one entity, or the four-section brief for a watchlist."""

    if entity is not None:
        stamp = _stamp_option(as_of) if as_of else None
        try:
            payload = _service(db).brief(entity, stamp)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    else:
        from .brief.render import BriefRangeError, render_market_brief, render_text

        stamp = _brief_as_of(as_of)
        entities = _brief_watchlist(watchlist)
        configured = load_settings().data.get("benchmark")
        symbol = benchmark or (
            str(configured) if configured else entities[0] if entities else "SPY"
        )
        try:
            payload = render_market_brief(
                _open_store(db), stamp, watchlist=entities, benchmark=symbol
            )
        except BriefRangeError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        if as_json:
            _emit_json(payload)
        else:
            typer.echo(render_text(payload))
        return

    if as_json:
        _emit_json(payload)
        return
    typer.echo(f"brief {entity} as_of={payload['as_of']}")
    typer.echo(
        f"theses={len(payload['theses'])} forecasts={len(payload['forecasts'])} "
        f"observations={len(payload['observations'])}"
    )
    calibration = payload["calibration"]
    typer.echo(
        f"brier={calibration.get('brier')} ece={calibration.get('ece')} n={calibration.get('n')}"
    )


@app.command()
def narrate(
    input_path: Optional[Path] = typer.Option(
        None, "--input", help="A deterministic brief JSON file instead of the store"
    ),
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    watchlist: Optional[str] = typer.Option(
        None, "--watchlist", help="Comma-separated entities for the four-section brief"
    ),
    benchmark: Optional[str] = typer.Option(
        None, "--benchmark", help="Entity whose price history defines the regime"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    provider_url: Optional[str] = typer.Option(
        None,
        "--provider-url",
        help="OpenAI-compatible base URL; default is offline template narration",
    ),
    model: Optional[str] = typer.Option(None, "--model", help="Provider model name"),
    min_coverage: float = typer.Option(
        0.95, "--min-coverage", help="Fail --strict below this citation coverage"
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Exit 3 when a sentence is refused or coverage is low"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Narrate a deterministic brief; read-only, cited, offline by default.

    The model may rephrase but never computes or writes. A sentence is refused
    and named in the report when it cites an unknown fact, adds a number its
    cited facts do not state, says nothing about them, or reverses the direction
    they state; the support check is a deterministic heuristic, not entailment,
    so an accepted sentence can still misstate the fact it cites. The provider
    key is read from ``JANUS_NARRATE_API_KEY`` only, never from the command
    line. With no provider URL the template path runs offline and makes no
    network call.
    """

    from .brief.narrate import (
        NarrateError,
        narrate as run_narration,
        render_narration_text,
    )
    from .brief.render import BriefRangeError, render_market_brief

    if not math.isfinite(min_coverage) or not (0.0 <= min_coverage <= 1.0):
        raise typer.BadParameter("--min-coverage must be between 0 and 1")

    if input_path is not None:
        try:
            payload = json.loads(input_path.read_text(encoding="utf-8"))
        except OSError as exc:
            typer.echo(f"narrate: cannot read --input: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        except json.JSONDecodeError as exc:
            raise typer.BadParameter(f"--input is not valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise typer.BadParameter("--input must hold a JSON object")
    else:
        # A bare date is resolved by `_brief_as_of`; an ISO timestamp goes
        # through the shared `_stamp_option` parser so a naive value is refused
        # before the store is opened, same as every other `--as-of` command.
        stamp = (
            _brief_as_of(None)
            if as_of is None
            else (
                _stamp_option(as_of, "--as-of")
                if ("T" in as_of or " " in as_of)
                else _brief_as_of(as_of)
            )
        )
        entities = _brief_watchlist(watchlist)
        configured = load_settings().data.get("benchmark")
        symbol = benchmark or (
            str(configured) if configured else entities[0] if entities else "SPY"
        )
        try:
            payload = render_market_brief(
                _open_store(db), stamp, watchlist=entities, benchmark=symbol
            )
        except BriefRangeError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc

    try:
        result = run_narration(
            payload,
            base_url=provider_url,
            model=model,
        )
    except NarrateError as exc:
        typer.echo(f"narrate: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    if as_json:
        _emit_json(result)
    else:
        typer.echo(render_narration_text(result))

    if strict and (result["refused"] or result["coverage"] < min_coverage):
        typer.echo(
            f"narrate FAILED: refused={len(result['refused'])} "
            f"coverage={result['coverage']:.6f} below {min_coverage:.6f}",
            err=True,
        )
        raise typer.Exit(code=3)


@briefs_app.command("run")
def briefs_run(
    schedule: Optional[Path] = typer.Option(
        None, "--schedule", help="Schedule file with the local time and zone"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Force the run instant instead of the clock"
    ),
    job: Optional[str] = typer.Option(
        None,
        "--job",
        help="Job to run: brief (default), quality-report, drift-check or thesis-alert",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Render the configured briefs once, as an outside scheduler would."""

    stamp = _as_of_option(as_of) if as_of is not None else None
    if job is not None and job not in JOB_KINDS:
        raise typer.BadParameter(
            f"job must be one of {', '.join(JOB_KINDS)}, got {job!r}",
            param_hint="'--job'",
        )
    try:
        loaded = load_brief_schedule(schedule)
        if job is not None and job != loaded.job:
            loaded = replace(loaded, job=cast(JobKind, job))
        load_settings()
        run = run_scheduled_brief(_open_store(db), schedule=loaded, now=stamp)
    except BriefScheduleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except BriefRunError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(run.to_dict())
        return
    if run.job == "brief":
        typer.echo(f"brief run as_of={run.as_of.isoformat()} entities={len(run.entities)}")
    else:
        typer.echo(f"{run.job} run as_of={run.as_of.isoformat()}")
    typer.echo(f"wrote {run.output}")
    typer.echo(f"log {run.log_path}")


@briefs_app.command("status")
def briefs_status(
    schedule: Optional[Path] = typer.Option(
        None, "--schedule", help="Schedule file with the local time and zone"
    ),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Point in time to judge the run log against"
    ),
    grace_seconds: int = typer.Option(
        0, "--grace-seconds", help="Tolerated lateness of the last run, in seconds (0..3600)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Report the last run, the next due instant and whether the last run is overdue."""

    stamp = _as_of_option(as_of) if as_of is not None else datetime.now(timezone.utc)
    try:
        loaded = load_brief_schedule(schedule)
        status = read_run_status(
            loaded, as_of=stamp, grace_seconds=_grace_seconds_option(grace_seconds)
        )
    except BriefScheduleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(status)
        return
    typer.echo(f"brief status as_of={status['as_of']}")
    last = status["last"]
    if last is None:
        typer.echo("last: never")
    else:
        detail = last.get("output") or last.get("error") or ""
        suffix = f" {detail}" if detail else ""
        typer.echo(f"last: {last['at']} status={last['status']}{suffix}")
    typer.echo(f"next_run: {status['next_run']}")
    overdue = "true" if status["overdue"] else "false"
    if status["overdue"] and status["missed_by_seconds"] is not None:
        overdue += f" missed_by_seconds={status['missed_by_seconds']}"
    typer.echo(f"overdue: {overdue}")
    for kind, group in status["by_job"].items():
        group_last = group["last"]
        if group_last is None:
            typer.echo(f"job {kind}: last never overdue=true")
            continue
        job_detail = group_last.get("output") or group_last.get("error") or ""
        job_suffix = f" {job_detail}" if job_detail else ""
        job_overdue = "true" if group["overdue"] else "false"
        if group["overdue"] and group["missed_by_seconds"] is not None:
            job_overdue += f" missed_by_seconds={group['missed_by_seconds']}"
        typer.echo(
            f"job {kind}: last {group_last['at']} status={group_last['status']}"
            f"{job_suffix} overdue={job_overdue}"
        )
    if status["truncated"]:
        typer.echo("truncated: true (only the retained run-log lines were read)")


@app.command()
def snapshot(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    out: Optional[Path] = typer.Option(None, "--out", help="Write snapshot JSON"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Create a hash-addressed point-in-time snapshot."""

    stamp = _stamp_option(as_of)
    try:
        payload = _service(db).snapshot(entity, stamp)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
    if as_json or out is None:
        _emit_json(payload)
    else:
        # A hash-addressed record a reader can quote has to say when it is only
        # a prefix: `count` alone would read as "this is all of it" (#510).
        line = (
            f"snapshot {payload['entity_id']} as_of={payload['as_of']} "
            f"count={payload['count']}"
        )
        if payload["truncated"]:
            line += f" truncated=true total={payload['total_at_as_of']}"
        typer.echo(f"{line} hash={payload['snapshot_hash']}")


SERVE_AUTH_ENV = "JANUS_API_TOKEN"


def _configured_serve_token() -> Optional[str]:
    """Return the configured ``JANUS_API_TOKEN`` when it is not blank (#895)."""

    configured = os.environ.get(SERVE_AUTH_ENV)
    if configured and configured.strip():
        return configured
    return None


def _serve_api_token(team_auth: Optional[Any]) -> tuple[Optional[str], str]:
    """Resolve the credential `janus serve` runs under: token (or None) and mode.

    The old default was `None`: with neither `--team-tokens` nor
    `JANUS_API_TOKEN`, every `/api/*` route answered unauthenticated while the
    server printed only its URL. A user who starts the console should not have
    to know the API beside it is open, so the default now generates a token and
    prints it once. `--team-tokens` keeps the scoped table and needs no shared
    token; an explicit `JANUS_API_TOKEN` still wins over generation.
    """

    if team_auth is not None:
        return None, "team"
    configured = _configured_serve_token()
    if configured is not None:
        return configured, "env"
    return secrets.token_urlsafe(32), "generated"


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host"),
    port: int = typer.Option(8766, "--port", help="Bind port"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    team_tokens: Optional[Path] = typer.Option(
        None, "--team-tokens", help="JSON token table for scoped team mode"
    ),
    audit_log: Optional[Path] = typer.Option(
        None, "--audit-log", help="JSONL file for denied requests"
    ),
) -> None:
    """Serve the local JSON API used by the DSH plugin."""

    from .mcp.team_auth import DenialAudit, TeamAuth
    from .server import make_server

    load_settings()
    if audit_log is not None and team_tokens is None:
        raise typer.BadParameter(
            "--audit-log needs --team-tokens: denials are only audited in team mode"
        )
    team_auth = None
    if team_tokens is not None:
        try:
            config = json.loads(team_tokens.read_text(encoding="utf-8"))
        except OSError as exc:
            raise typer.BadParameter(
                f"cannot read --team-tokens {team_tokens}: {exc}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise typer.BadParameter(
                f"--team-tokens {team_tokens} is not valid JSON: {exc}"
            ) from exc
        try:
            team_auth = TeamAuth.from_config(
                config, audit=DenialAudit(audit_log)
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    token, auth_mode = _serve_api_token(team_auth)
    server = make_server(
        _open_store(db),
        host=host,
        port=port,
        token=token,
        team_auth=team_auth,
    )
    bound_port = server.server_address[1]
    typer.echo(f"janus api on http://{host}:{bound_port}")
    if auth_mode == "generated":
        typer.echo(
            f"janus api auth: generated token for this run (shown once): Bearer {token}"
        )
    elif auth_mode == "env":
        typer.echo(f"janus api auth: token from {SERVE_AUTH_ENV}")
    else:
        typer.echo("janus api auth: scoped team tokens (--team-tokens)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


@app.command()
def ingest(
    source: str = typer.Option(
        ..., "--source",
        help="tiingo|yfinance|akshare|tushare|baostock|fred|sec_edgar|gdelt|rss",
    ),
    entities: str = typer.Option(
        ..., "--entities", help="Comma-separated entity ids the source should fetch"
    ),
    start: Optional[str] = typer.Option(
        None, "--start", help="First instant, inclusive; not with --as-of"
    ),
    end: Optional[str] = typer.Option(
        None, "--end", help="Last instant, inclusive; not with --as-of"
    ),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Rolling-window end timestamp; mutually exclusive with --start/--end",
    ),
    lookback_hours: Optional[int] = typer.Option(
        None,
        "--lookback-hours",
        help="Hours before --as-of (default 72; requires --as-of)",
    ),
    feed: Optional[list[str]] = typer.Option(
        None, "--feed", help="RSS/Atom feed URL; repeat for more than one"
    ),
    vintage: Optional[str] = typer.Option(
        None, "--vintage", help="ALFRED vintage date for FRED"
    ),
    interval: str = typer.Option(
        "1d",
        "--interval",
        help="yfinance bar interval: 1d or 1m/2m/5m/15m/30m/60m/90m/1h",
    ),
    retries: int = typer.Option(3, "--retries", help="Per-entity fetch retries"),
    concurrency: int = typer.Option(
        1, "--concurrency", help="Maximum fetches in flight"
    ),
    config: Optional[Path] = typer.Option(
        None, "--config", help="Explicit config file"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Fetch observations from a shipped adapter and write them to the store.

    The scheduler owns persistence and the licence gate runs before a request,
    so a refused source leaves no observation row behind. A per-entity fetch
    failure becomes a dead letter and is reported in the run summary instead of
    aborting the rest of the batch.
    """

    from .data.gdelt_enrich import ingest_window
    from .data.licensing import LicenseRefusal
    from .data.registry import SourceUnavailable, build_source

    if as_of is not None:
        if start is not None or end is not None:
            raise typer.BadParameter(
                "--as-of cannot be combined with --start/--end"
            )
        stamp = _as_of_option(as_of)
        hours = 72 if lookback_hours is None else lookback_hours
        if hours < 1:
            raise typer.BadParameter(
                "--lookback-hours must be a positive integer"
            )
        first, last = ingest_window(stamp, hours)
    else:
        if lookback_hours is not None:
            raise typer.BadParameter("--lookback-hours requires --as-of")
        if start is None or end is None:
            raise typer.BadParameter(
                "--start and --end are required unless --as-of is given"
            )
        first = _window_option(start, "--start")
        last = _window_option(end, "--end", end_of_day=True)
    if first > last:
        raise typer.BadParameter("--start must not be after --end")
    if concurrency < 1:
        raise typer.BadParameter("--concurrency must be at least 1")
    if retries < 0:
        raise typer.BadParameter("--retries must not be negative")

    wanted = _parse_entities(entities)

    settings = load_settings(config_path=config)
    try:
        adapter = build_source(
            source, settings, feeds=feed, vintage=vintage, interval=interval
        )
    except SourceUnavailable as exc:
        raise typer.BadParameter(str(exc)) from exc
    except OSError as exc:
        raise typer.BadParameter(f"cannot prepare the source cache: {exc}") from exc

    store = _open_store(db or settings.database)
    try:
        result = _ingest_once(
            adapter,
            store=store,
            entities=wanted,
            first=first,
            last=last,
            retries=retries,
            concurrency=concurrency,
            settings=settings,
        )
    finally:
        store.close()

    if isinstance(result, LicenseRefusal):
        typer.echo(
            f"error [license]: source {result.source!r} refused "
            f"code={result.code} run={result.run_id}",
            err=True,
        )
        raise typer.Exit(code=3)

    payload = {
        "run_id": result.run_id,
        "source": result.source,
        "entities": wanted,
        "start": first.astimezone(timezone.utc).isoformat(),
        "end": last.astimezone(timezone.utc).isoformat(),
        "fetched": result.fetched,
        "stored": result.stored,
        "failed": result.failed,
        "dead_letters": result.dead_letters,
        "store_failed": result.store_failed,
    }
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(
            f"{payload['source']} {payload['run_id']} "
            f"fetched={payload['fetched']} stored={payload['stored']} "
            f"failed={payload['failed']} dead_letters={payload['dead_letters']} "
            f"store_failed={payload['store_failed']}"
        )
    # A store failure is a failed entity too: the dead letter row is written
    # and the command must not exit 0 (#837).
    if result.failed or result.store_failed:
        raise typer.Exit(code=1)


def _scoped_authorizer(db: Optional[str]):
    from .mcp.auth import authorizer_from_env

    load_settings()
    store = _open_store(db)
    return store, authorizer_from_env(store)


def _emit_auth_error(exc: Exception) -> None:
    from .mcp.auth import AuthorizationError

    if isinstance(exc, AuthorizationError):
        typer.echo(json.dumps({"error": exc.to_dict()}, indent=2, sort_keys=True), err=True)
        raise typer.Exit(code=1)
    raise exc


@mcp_app.command("approve")
def mcp_approve(
    approval_id: str = typer.Argument(..., help="Approval id, e.g. apv-..."),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Approve one pending MCP write request (requires an admin token)."""

    from .mcp.auth import AuthorizationError

    store, authorizer = _scoped_authorizer(db)
    try:
        approval = authorizer.decide(approval_id, "approve")
    except AuthorizationError as exc:
        _emit_auth_error(exc)
        return
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(approval, indent=2, sort_keys=True))
    else:
        typer.echo(f"approved {approval['id']} ({approval['tool']})")


@mcp_app.command("deny")
def mcp_deny(
    approval_id: str = typer.Argument(..., help="Approval id, e.g. apv-..."),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Deny one pending MCP write request (requires an admin token)."""

    from .mcp.auth import AuthorizationError

    store, authorizer = _scoped_authorizer(db)
    try:
        approval = authorizer.decide(approval_id, "deny")
    except AuthorizationError as exc:
        _emit_auth_error(exc)
        return
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(approval, indent=2, sort_keys=True))
    else:
        typer.echo(f"denied {approval['id']} ({approval['tool']})")


@mcp_app.command("approvals")
def mcp_approvals(
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List MCP write approvals, optionally as of a point in time."""

    from .mcp.auth import AuthorizationError

    stamp = _stamp_option(as_of) if as_of else None
    store, authorizer = _scoped_authorizer(db)
    try:
        approvals = authorizer.list_approvals(stamp)
    except AuthorizationError as exc:
        _emit_auth_error(exc)
        return
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(approvals, indent=2, sort_keys=True))
    else:
        for approval in approvals:
            typer.echo(
                f"{approval['id']}  {approval['decision']:<8}  "
                f"{approval['tool']}  {approval['caller_id']}  "
                f"expires={approval['expires_at']}"
            )


def _active_caller_id() -> Optional[str]:
    """The caller this process would open, or ``None`` when it shares a store.

    Reporting is advisory: a missing or invalid token must not make ``tenant
    list`` fail, because the operator needs to see the namespaces precisely
    when the token is the thing that is wrong.
    """

    from .mcp.auth import AuthorizationError
    from .mcp.tenancy import TenancyError, isolation_enabled, resolve_caller

    try:
        if not isolation_enabled():
            return None
        return resolve_caller().id
    except (AuthorizationError, TenancyError):
        return None


def _emit_tenancy_error(exc: Exception) -> None:
    from .mcp.tenancy import TenancyError

    if isinstance(exc, TenancyError):
        typer.echo(json.dumps({"error": exc.to_dict()}, indent=2, sort_keys=True), err=True)
        raise typer.Exit(code=1)
    raise exc


@tenant_app.command("adopt")
def mcp_tenant_adopt(
    caller: str = typer.Option(..., "--caller", help="Caller id that adopts the store"),
    source: Optional[str] = typer.Option(
        None, "--from", help="Store to copy (default: settings.database)"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report the plan; write nothing"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Copy the legacy store into a caller namespace and prove the copy."""

    from .mcp.tenancy import TenancyError, adopt_caller_store

    settings = load_settings()
    try:
        plan = adopt_caller_store(
            settings.home,
            caller,
            source or settings.database,
            dry_run=dry_run,
        )
    except TenancyError as exc:
        _emit_tenancy_error(exc)
        return
    payload = plan.as_dict()
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    change = "would adopt" if plan.dry_run else "adopted"
    typer.echo(
        f"{change} {plan.source} -> {plan.target} "
        f"({len(plan.tables)} tables, {payload['rows']} rows, "
        f"schema v{plan.schema_version}, audit {plan.audit_head[:12]})"
    )


@tenant_app.command("list")
def mcp_tenant_list(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List caller namespaces, their stores and which one is active."""

    from .mcp.tenancy import tenant_namespaces

    settings = load_settings()
    rows = tenant_namespaces(settings.home, active_caller=_active_caller_id())
    if as_json:
        typer.echo(json.dumps(rows, indent=2, sort_keys=True))
        return
    if not rows:
        typer.echo(f"no caller stores under {settings.home / 'callers'}")
        return
    for row in rows:
        state = "active" if row["active"] else ""
        if not row["exists"]:
            typer.echo(f"{row['caller_id']}  no store yet  {state}".rstrip())
            continue
        typer.echo(
            f"{row['caller_id']}  schema=v{row['schema_version']}  "
            f"digest={row['store_digest']}  audit={str(row['audit_head'])[:12]}  {state}".rstrip()
        )


@tenant_app.command("status")
def mcp_tenant_status(
    caller: str = typer.Option(..., "--caller", help="Caller id to inspect"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show one caller namespace, including the first-run state."""

    from .mcp.tenancy import TenancyError, tenant_status

    settings = load_settings()
    try:
        row = tenant_status(settings.home, caller, active_caller=_active_caller_id())
    except TenancyError as exc:
        _emit_tenancy_error(exc)
        return
    if as_json:
        typer.echo(json.dumps(row, indent=2, sort_keys=True))
        return
    if not row["exists"]:
        typer.echo(f"{row['caller_id']}  no store yet  {row['path']}")
        return
    typer.echo(
        f"{row['caller_id']}  schema=v{row['schema_version']}  "
        f"digest={row['store_digest']}  audit={str(row['audit_head'])[:12]}  "
        f"{'active' if row['active'] else 'inactive'}"
    )


@mcp_audit_app.callback(invoke_without_command=True)
def mcp_audit(
    ctx: typer.Context,
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    decision: str = typer.Option(
        "all", "--decision", help="Allowed, denied, or all (default: all)"
    ),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum rows"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the append-only MCP audit trail.

    ``--decision allowed`` selects successful reads (#424); ``denied`` selects
    every row that is not an allowed read, a successful execution or an
    approval, so a refusal cannot be filtered out of the record by accident.
    Ordering stays ``(recorded_at, seq)`` and ``--as-of`` bounds it. With no
    arguments, this is the listing; ``stats`` reports the retention counters.
    """

    if ctx.invoked_subcommand is not None:
        return
    chosen = decision.strip().lower()
    if chosen not in {"allowed", "denied", "all"}:
        raise typer.BadParameter("--decision must be allowed, denied, or all")
    stamp = _stamp_option(as_of) if as_of else None
    store, authorizer = _scoped_authorizer(db)
    try:
        rows = authorizer.audit(stamp, limit, None if chosen == "all" else chosen)
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(rows, indent=2, sort_keys=True))
    else:
        for row in rows:
            typer.echo(
                f"{row['recorded_at']}  {row['decision']:<18}  "
                f"{row['tool']}  {row['caller_id']}  {row['code'] or ''}"
            )


@mcp_audit_app.command("stats")
def mcp_audit_stats(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the audit row count, the cap, and how many rows were pruned.

    ``pruned_total`` is read from ``mcp_audit_meta``, so a restart does not
    reset the evidence that pruning happened (#496 AC3). A table held above the
    cap by non-allowed rows says so instead of pretending it fits.
    """

    store, authorizer = _scoped_authorizer(db)
    try:
        stats = authorizer.audit_stats()
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(stats, indent=2, sort_keys=True))
        return
    typer.echo(
        f"rows={stats['rows']} allowed={stats['allowed']} other={stats['other']} "
        f"max_rows={stats['max_rows']} pruned_total={stats['pruned_total']}"
    )
    if stats["rows"] > stats["max_rows"]:
        typer.echo(
            f"above max: remaining={stats['rows']} > max={stats['max_rows']} "
            "(only allowed rows are pruned)"
        )


@team_app.command("init")
def team_init(
    home: Optional[Path] = typer.Option(
        None, "--home", help="Workspace directory (default: settings home)"
    ),
    name: str = typer.Option("", "--name", help="Workspace label"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Create the workspace marker without creating an account or a service."""

    from .team import TeamError, init_workspace

    target = home or load_settings().home
    try:
        workspace = init_workspace(target, name=name)
    except TeamError as exc:
        typer.echo(f"team init: {exc.detail}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(workspace)
        return
    typer.echo(
        f"workspace {workspace['workspace_id']} name={workspace['name']} home={target}"
    )


@team_app.command("add-caller")
def team_add_caller(
    caller_id: str = typer.Argument(..., help="Lowercase caller id, e.g. alice"),
    home: Optional[Path] = typer.Option(None, "--home", help="Workspace directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Register a caller and name ``<home>/callers/<id>/janus.db``; never share a store.

    The database file is created when the store is opened, not here; a caller
    directory that already records another id is refused as a collision.
    """

    from .team import TeamError, add_caller

    target = home or load_settings().home
    try:
        row = add_caller(target, caller_id)
    except TeamError as exc:
        typer.echo(f"team add-caller: {exc.detail}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(row)
        return
    typer.echo(
        f"{row['caller_id']} store={row['store']} exists={'yes' if row['exists'] else 'no'}"
    )


@team_app.command("list")
def team_list(
    home: Optional[Path] = typer.Option(None, "--home", help="Workspace directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List callers and the store each one owns."""

    from .team import TeamError, list_callers

    target = home or load_settings().home
    try:
        rows = list_callers(target)
    except TeamError as exc:
        typer.echo(f"team list: {exc.detail}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json({"callers": rows})
        return
    if not rows:
        typer.echo("no callers; run 'janus team add-caller <id>'")
        return
    for row in rows:
        typer.echo(
            f"{row['caller_id']}  store={row['store']}  "
            f"exists={'yes' if row['exists'] else 'no'}"
        )


@team_app.command("verify")
def team_verify(
    home: Optional[Path] = typer.Option(None, "--home", help="Workspace directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Check that every caller resolves to its own store, not the shared one."""

    from .team import TeamError, verify_workspace

    target = home or load_settings().home
    try:
        report = verify_workspace(target)
    except TeamError as exc:
        typer.echo(f"team verify: {exc.detail}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(report)
    else:
        typer.echo(
            f"workspace {report['workspace']['workspace_id']} "
            f"callers={len(report['callers'])} ok={'yes' if report['ok'] else 'no'}"
        )
        for problem in report["problems"]:
            typer.echo(f"problem: {problem}", err=True)
    if not report["ok"]:
        raise typer.Exit(code=1)


@team_app.command("approvals")
def team_approvals(
    home: Optional[Path] = typer.Option(None, "--home", help="Workspace directory"),
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List pending write approvals across every caller store, read-only.

    ``janus mcp approvals`` sees only the store the current token points at. A
    shared workspace has one store per caller, so this reads all of them
    ``mode=ro``: no database is created and no schema is migrated. A caller
    whose store is absent is named ``store_missing`` on stderr and skipped;
    a file that cannot be read as a Janus store is named ``store_unreadable``.
    """

    from .team import TeamError
    from .team_approvals import list_pending

    stamp = _stamp_option(as_of) if as_of else None
    target = home or load_settings().home
    try:
        rows, notes = list_pending(target, as_of=stamp)
    except TeamError as exc:
        typer.echo(f"team approvals: {exc.detail}", err=True)
        raise typer.Exit(code=1) from exc
    for note in notes:
        typer.echo(note, err=True)
    if as_json:
        _emit_json(rows)
        return
    if not rows:
        typer.echo("no pending approvals")
        return
    for row in rows:
        typer.echo(
            f"{row['id']}  {row['caller_id']}  {row['tool']}  "
            f"expires={row['expires_at']}  store={row['store']}"
        )


@team_app.command("decide")
def team_decide(
    approval_id: str = typer.Argument(..., help="Approval id, e.g. apv-..."),
    approve: bool = typer.Option(False, "--approve", help="Approve the pending write"),
    deny: bool = typer.Option(False, "--deny", help="Deny the pending write"),
    by: str = typer.Option(..., "--by", help="Caller id recording the decision"),
    allow_self_approval: bool = typer.Option(
        False,
        "--allow-self-approval",
        help="Documented downgrade: let the requesting caller decide its own write",
    ),
    home: Optional[Path] = typer.Option(None, "--home", help="Workspace directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Decide one pending approval in the store that owns it.

    The decision is written back into the owning caller's store and recorded in
    that store's audit trail. ``--by`` equal to the requesting caller is refused
    with exit 2 unless ``--allow-self-approval`` is given; the override is named
    in the audit detail because a documented downgrade still has to leave a
    trace (#735 AC2).
    """

    from .team import TeamError
    from .team_approvals import TeamApprovalError, decide

    if approve == deny:
        raise typer.BadParameter("choose exactly one of --approve and --deny")
    target = home or load_settings().home
    try:
        row = decide(
            target,
            approval_id,
            "approved" if approve else "denied",
            by,
            allow_self_approval=allow_self_approval,
        )
    except TeamApprovalError as exc:
        typer.echo(f"error [{exc.code}]: {exc.detail}", err=True)
        raise typer.Exit(code=2 if exc.code == "self_approval_refused" else 1) from exc
    except TeamError as exc:
        typer.echo(f"team decide: {exc.detail}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(row)
        return
    typer.echo(f"{row['decision']} {row['id']} ({row['tool']}) by {row['decided_by']}")


@team_audit_app.command("export")
def team_audit_export(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Write the manifest here (default: stdout)"
    ),
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    home: Optional[Path] = typer.Option(None, "--home", help="Workspace directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON only"),
) -> None:
    """Project every caller store's MCP audit rows into one deterministic export.

    The export is read-only (``mode=ro``, no ``open_store``), so it never
    creates a database, migrates a schema, or drops an audit row. A caller
    whose store or ``mcp_audit`` table is absent is named ``no_audit_table`` in
    the manifest instead of vanishing; a store whose retention window pruned
    rows is reported through ``incomplete`` and ``pruned_total``, so a partial
    trail is not read as a complete one (#818).
    """

    from .team import TeamError
    from .team_export import export_audit

    stamp = _stamp_option(as_of) if as_of else None
    target = home or load_settings().home
    try:
        manifest = export_audit(target, out=out, as_of=stamp)
    except TeamError as exc:
        typer.echo(f"team audit export: {exc.detail}", err=True)
        raise typer.Exit(code=1) from exc
    if out is None or as_json:
        _emit_json(manifest)
    if manifest["incomplete"]:
        typer.echo(
            f"incomplete: pruned={manifest['pruned_total']} "
            f"missing={manifest['missing_stores']} "
            f"unreadable={manifest['unreadable_stores']}"
        )


def _stamp_option(
    value: str,
    option: str = "--as-of",
    *,
    window: bool = False,
    end_of_day: bool = False,
) -> datetime:
    """Parse a point-in-time argument, rejecting a naive timestamp.

    A naive timestamp is ambiguous: coercing it to UTC silently answers a
    different question than the user asked, sometimes on a different day. Every
    CLI entry point that takes a point in time goes through this helper so the
    failure is one typed usage error everywhere instead of a per-command
    behaviour.

    A bare ``YYYY-MM-DD`` is accepted only for an ingestion window bound
    (``window=True``), where it means midnight UTC at the start and the last
    instant of that UTC day at the end because the option is documented as
    inclusive. A timestamp that carries a time but no offset is still refused:
    the same bytes would name two different instants.
    """

    try:
        text = value
        if window and len(value) == 10:
            text = (
                f"{value}T23:59:59.999999+00:00"
                if end_of_day
                else f"{value}T00:00:00+00:00"
            )
        stamp = datetime.fromisoformat(text)
    except ValueError as exc:
        if window:
            raise typer.BadParameter(
                f"{option}: use an ISO timestamp or YYYY-MM-DD"
            ) from exc
        raise typer.BadParameter(f"{option}: use an ISO timestamp") from exc
    if stamp.tzinfo is None:
        if window:
            raise typer.BadParameter(
                f"{option} must include a timezone offset, or be a YYYY-MM-DD date"
            )
        raise typer.BadParameter(
            f"{option} must include a timezone offset, e.g. 2026-02-01T00:00:00+00:00"
        )
    return stamp


def _as_of_option(value: str) -> datetime:
    return _stamp_option(value, "--as-of")


def _window_option(value: str, option: str, *, end_of_day: bool = False) -> datetime:
    """Parse an ingestion window bound through the one timestamp helper."""

    return _stamp_option(value, option, window=True, end_of_day=end_of_day)


def _as_of_callback(value: Optional[str]) -> Optional[str]:
    """Validate ``--as-of`` while the option is parsed, not in the body.

    Click formats a callback's :class:`BadParameter` as ``Invalid value for
    '--as-of': ...`` and exits 2 before the command body can open a store. The
    raw string is returned so the body keeps its ``_as_of_option`` call and the
    type stays unchanged; a value that reaches the body has already parsed.
    """

    if value is not None:
        _as_of_option(value)
    return value


def _audit_as_of_callback(ctx: typer.Context, value: Optional[str]) -> Optional[str]:
    """Refuse a prefix cut combined with whole-store flags during parsing.

    ``--checkpoint`` and ``--require-complete`` are eager, so their values are
    already in ``ctx.params`` when this runs. Raising here keeps the refusal in
    Click's usage-error path (exit 2) instead of a body exception whose message
    can be reflowed away from the option names.
    """

    value = _as_of_callback(value)
    if value is not None:
        if ctx.params.get("require_complete"):
            raise typer.BadParameter(
                "--as-of and --require-complete cannot be combined: "
                "completeness on a prefix is not defined"
            )
        if ctx.params.get("checkpoint") is not None:
            raise typer.BadParameter(
                "--as-of and --checkpoint cannot be combined: "
                "a checkpoint commits a head, not a prefix"
            )
    return value


def _utc_stamp(stamp: datetime) -> str:
    """Render one instant as ISO-8601 UTC ending in ``Z``.

    The point-in-time commands echo the cut they answered at; one spelling
    keeps the echo comparable across commands and keeps the JSON key stable
    while the store may hand back naive or offset-carrying values.
    """

    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _grace_seconds_option(value: object) -> int:
    """Reject an out-of-range or boolean grace window before any file is read."""

    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3600:
        raise typer.BadParameter("--grace-seconds must be an integer in 0..3600")
    return value


_READ_MODES = ("published", "observed")


def _consensus_mode(value: str) -> str:
    """Reject an unknown --mode before any store is opened.

    The store's own rejection happens after `_open_store`, which creates and
    migrates a SQLite file — a state change for a request that was never valid.
    """

    if value not in _READ_MODES:
        raise typer.BadParameter("mode must be 'published' or 'observed'")
    return value


@security_app.command("resolve")
def security_resolve(
    symbol: str = typer.Argument(..., help="Ticker or symbol"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    exchange: Optional[str] = typer.Option(None, "--exchange", help="Exchange filter"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Resolve a symbol as it existed at one time."""

    stamp = _stamp_option(as_of)
    load_settings()
    security = SecurityMaster(_open_store(db)).resolve(symbol, stamp, exchange=exchange)
    if security is None:
        typer.echo(f"security not found: {symbol}", err=True)
        raise typer.Exit(code=1)
    if as_json:
        typer.echo(json.dumps(security.to_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(
            f"{security.id} {security.symbol} entity={security.entity_id} "
            f"exchange={security.exchange or '-'} {security.valid_from.isoformat()}"
        )


@security_app.command("history")
def security_history(
    symbol: str = typer.Argument(..., help="Ticker or symbol"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Point-in-time timestamp (default: now)",
        callback=_as_of_callback,
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show every security-master row for a symbol, optionally at a cut.

    The window is half-open like ``universe members``: a row starting exactly
    at the cut is in, one ending exactly at it is out. Two different empties
    stay distinguishable — a symbol never seen is an error, a symbol with no
    row valid at the cut is a successful empty view (#521).
    """

    # Parse before anything opens the store (tests/test_cli_timestamps.py): a
    # naive value must be the typed usage error, not an unrelated store failure.
    stamp = _as_of_option(as_of) if as_of else None
    load_settings()
    # Without the flag the view stays unbounded exactly as before (#521 AC5);
    # the echoed instant is then the read clock, not a filter.
    echoed = stamp if stamp is not None else datetime.now(timezone.utc)
    master = SecurityMaster(_open_store(db))
    rows = master.history(symbol, as_of=stamp)
    if not rows:
        if not master.history(symbol):
            typer.echo(f"security not found: {symbol}", err=True)
            raise typer.Exit(code=1)
        message = f"no security rows valid at {_utc_stamp(echoed)} for {symbol}"
        typer.echo(message, err=as_json)
        if not as_json:
            return
    payload = [row.to_dict() for row in rows]
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for row in payload:
            typer.echo(
                f"{row['id']} {row['symbol']} {row['valid_from']} -> {row['valid_to'] or 'open'}"
            )
        typer.echo(f"as_of={_utc_stamp(echoed)}")


@universe_app.command("members")
def universe_members(
    universe: str = typer.Argument(..., help="Universe name, e.g. SPX"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Return the members that existed in a universe at one time."""

    stamp = _stamp_option(as_of)
    load_settings()
    rows = SecurityMaster(_open_store(db)).members(universe, stamp)
    payload = [row.to_dict() for row in rows]
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for row in payload:
            typer.echo(f"{row['symbol']} {row['id']}")


@actions_app.command("list")
def actions_list(
    security_id: Optional[str] = typer.Option(None, "--security", help="Security id"),
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List corporate actions in effective-time order."""

    stamp = _stamp_option(as_of) if as_of else None
    load_settings()
    rows = CorporateActionLedger(_open_store(db)).list(security_id, as_of=stamp)
    payload = [row.to_dict() for row in rows]
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for row in payload:
            typer.echo(f"{row['effective_at']} {row['security_id']} {row['action_type']}")


@actions_app.command("adjust")
def actions_adjust(
    security_id: str = typer.Argument(..., help="Security id"),
    raw_price: float = typer.Option(..., "--price", help="Raw price"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Adjust a raw price and print the explicit basis."""

    stamp = _stamp_option(as_of)
    load_settings()
    payload = CorporateActionLedger(_open_store(db)).adjust_price(security_id, raw_price, stamp)
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(
            f"{security_id} raw={payload['raw_price']} "
            f"adjusted={payload['adjusted_price']:.6f} basis={payload['basis']}"
        )


@actions_app.command("check")
def actions_check(
    market: str = typer.Option(..., "--market", help="Market MIC or exchange alias"),
    security_id: Optional[str] = typer.Option(None, "--security", help="Security id"),
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    calendar_dir: Optional[Path] = typer.Option(
        None,
        "--calendar-dir",
        help="Calendar fixture root; default is $JANUS_CALENDAR_DIR or examples/calendars",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Check corporate-action ex-dates against a market calendar."""

    from zoneinfo import ZoneInfo

    from .data.calendars import CalendarStore
    from .markets import MarketCalendarError, resolve_market

    stamp = _stamp_option(as_of) if as_of else None
    load_settings()
    calendars = CalendarStore(calendar_dir) if calendar_dir is not None else None
    try:
        resolved = resolve_market(market, calendars=calendars)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="'--market'") from exc
    ledger = CorporateActionLedger(_open_store(db))
    try:
        actions = ledger.validate_calendar(
            resolved.mic, security_id=security_id, as_of=stamp, calendars=calendars
        )
    except MarketCalendarError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=3) from exc
    zone = ZoneInfo(resolved.timezone)
    payload: dict[str, Any] = {
        "market": resolved.mic,
        "checked": len(actions),
        "actions": [
            {
                "id": action.id,
                "security_id": action.security_id,
                "action_type": action.action_type,
                "effective_at": action.effective_at.isoformat(),
                "local_date": action.effective_at.astimezone(zone).date().isoformat(),
                "trading_day": True,
            }
            for action in actions
        ],
    }
    if as_json:
        _emit_json(payload)
    else:
        for row in payload["actions"]:
            typer.echo(
                f"{row['id']} {resolved.mic} {row['local_date']} "
                f"{row['security_id']} {row['action_type']}"
            )


@spans_app.command("list")
def spans_list(
    observation_id: str = typer.Argument(..., help="Observation id"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List exact source spans for one observation."""

    load_settings()
    rows = SpanStore(_open_store(db)).list(observation_id)
    payload = [row.to_dict() for row in rows]
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    elif not payload:
        typer.echo("no source spans")
    else:
        for row in payload:
            typer.echo(f"{row['id']} {row['locator']} {row['excerpt'][:80]}")


@app.command()
def citation(
    observation_id: str = typer.Argument(..., help="Observation id"),
    span_id: Optional[str] = typer.Option(None, "--span", help="Specific span id"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print a citation backed by an exact source span."""

    load_settings()
    try:
        result = SpanStore(_open_store(db)).citation(observation_id, span_id=span_id)
    except KeyError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(result.text)


@audit_app.command("verify")
def audit_verify(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    checkpoint: Optional[str] = typer.Option(
        None,
        "--checkpoint",
        help="Exported audit JSON or signed anchor to compare against",
        is_eager=True,
    ),
    public_key: Optional[str] = typer.Option(
        None,
        "--public-key",
        help="Verify a signed anchor with this Ed25519 public key (PEM or raw)",
        is_eager=True,
    ),
    require_complete: bool = typer.Option(
        False,
        "--require-complete",
        help="Also fail when a prediction/outcome has no audit entry",
        is_eager=True,
    ),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Verify only the prefix recorded at or before this instant",
        callback=_audit_as_of_callback,
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Recompute the audit chain and check live rows against it.

    With ``--as-of`` the verdict is about a prefix, so the reported head and
    count are the prefix's, not the chain's global ones (#523). ``--checkpoint``
    and ``--require-complete`` are refused rather than silently reinterpreted:
    a checkpoint commits a head, and "complete" has no defined meaning on a
    prefix.
    """

    stamp = _as_of_option(as_of) if as_of else None
    load_settings()
    chain = AuditChain(_open_existing_store(db))
    try:
        if public_key is not None and checkpoint is None:
            raise typer.BadParameter(
                "--public-key requires --checkpoint naming a signed anchor"
            )
        expected: Optional[AuditCheckpoint] = None
        if checkpoint and public_key is not None:
            from .memory.audit_sign import read_anchor, verify_checkpoint_anchor

            anchor = read_anchor(checkpoint)
            expected = verify_checkpoint_anchor(anchor, public_key)
        else:
            expected = AuditChain.checkpoint_from_file(checkpoint) if checkpoint else None
        report = chain.verify(
            checkpoint=expected, require_complete=require_complete, as_of=stamp
        )
    except (AuditError, EncryptionError) as exc:
        # A sealed payload that no longer decrypts is a chain failure, not a
        # crash: the entry is unreadable, which is exactly what INVALID means.
        typer.echo(f"audit chain INVALID: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    payload = {
        "status": "ok",
        "count": report.count,
        "head_seq": report.head_seq,
        "head_hash": report.head_hash,
        "backfilled": report.backfilled,
    }
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        marker = " (backfilled)" if report.backfilled else ""
        if stamp is not None:
            typer.echo(
                f"audit chain OK: {report.count} entries as of "
                f"{_utc_stamp(stamp)}, head {report.head_hash[:12]}{marker}"
            )
        else:
            typer.echo(
                f"audit chain OK: {report.count} entries, "
                f"head {report.head_hash[:12]}{marker}"
            )


def _audit_watchlist(raw: Optional[str]) -> tuple[str, ...]:
    """Parse ``--watchlist`` for the audit, refusing empty items.

    The brief filters empty items silently because it is a view; the audit is a
    gate, so an empty item is a usage error instead of a quietly different
    watchlist.
    """

    if raw is None:
        return tuple(_brief_watchlist(None))
    items = [item.strip() for item in raw.split(",")]
    if any(not item for item in items):
        raise typer.BadParameter("--watchlist contains an empty item")
    return tuple(items)


@audit_app.command("citations")
def audit_citations(
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp with a timezone offset"
    ),
    watchlist: Optional[str] = typer.Option(
        None, "--watchlist", help="Comma-separated entities for the brief"
    ),
    benchmark: str = typer.Option(
        "SPY", "--benchmark", help="Entity whose price history defines the regime"
    ),
    min_coverage: float = typer.Option(
        0.66, "--min-coverage", help="Required cited-claim coverage in [0, 1]"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Audit every fact line in the four-section brief for citation coverage.

    Citation traceability is not correctness, and this is not investment
    advice. Exit codes: 0 when coverage clears the threshold and no claim has
    an unresolved ref or lookahead; 3 when the audit fails; 2 for a bad
    argument; 1 when the store cannot be opened.
    """

    from .brief.render import BriefRangeError
    from .eval.citation_audit import audit_brief

    stamp = _stamp_option(as_of)
    if not math.isfinite(min_coverage) or not (0.0 <= min_coverage <= 1.0):
        raise typer.BadParameter("--min-coverage must be between 0 and 1")
    entities = _audit_watchlist(watchlist)
    load_settings()
    try:
        audit = audit_brief(
            _open_store(db), stamp, watchlist=entities, benchmark=benchmark
        )
    except BriefRangeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    payload = audit.to_dict()
    if as_json:
        _emit_json(payload)
    else:
        coverage = payload.get("coverage")
        score = payload.get("strength_score")
        coverage_text = "no_claims" if coverage is None else f"{coverage:.6f}"
        score_text = "no_claims" if score is None else f"{score:.6f}"
        typer.echo(
            f"claims={payload['claims']} cited={payload['cited']} "
            f"coverage={coverage_text} strength_score={score_text} "
            f"status={payload['status']}"
        )
        for claim in payload["claim_details"]:
            kinds = ",".join(ref["kind"] for ref in claim["refs"]) or "-"
            issues = ",".join(claim["issues"]) or "-"
            conflict = " conflict=true" if claim["conflict"] else ""
            typer.echo(
                f"{claim['section']} {claim['text_digest']} "
                f"strength={claim['strength']} kinds={kinds} issues={issues}{conflict}"
            )
        for item in payload["insufficient"]:
            typer.echo(f"insufficient {item['section']} {item['text_digest']}")

    reasons: list[str] = []
    coverage_value = payload.get("coverage")
    if coverage_value is None:
        if payload["lookahead"] == 0:
            reasons.append("no claims to audit")
    elif coverage_value < min_coverage:
        detail = ""
        if payload["uncited_claims"]:
            first = payload["uncited_claims"][0]
            detail = f" (first uncited: {first['section']}/{first['text_digest']})"
        reasons.append(
            f"coverage {coverage_value:.6f} below --min-coverage "
            f"{min_coverage:.6f}{detail}"
        )
    unresolved = payload["unresolved_claims"]
    if unresolved:
        first = unresolved[0]
        reasons.append(f"unresolved refs in {first['section']}/{first['text_digest']}")
    lookahead = payload["lookahead_claims"]
    if lookahead:
        first = lookahead[0]
        reasons.append(f"lookahead in {first['section']}/{first['text_digest']}")
    if reasons:
        typer.echo("citation audit FAILED: " + "; ".join(reasons), err=True)
        raise typer.Exit(code=3)


@audit_app.command("backfill")
def audit_backfill(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Plan the backfill without writing the chain"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Chain prediction/outcome rows written before the audit migration.

    Back up the database before the first run. Rows chained here are attested
    after the fact: their payload is the live source row, but history before
    the backfill has weaker guarantees than rows chained at write time. The
    command is idempotent and each entry is committed as it is appended, so an
    interrupted run resumes without duplicates.
    """

    load_settings()
    chain = AuditChain(_open_store(db))
    try:
        report = chain.backfill(dry_run=dry_run)
    except (AuditError, EncryptionError) as exc:
        # Same reason as ``audit verify``: a decrypt failure while reading a
        # legacy row is a failed backfill, reported, not a traceback.
        typer.echo(f"audit backfill FAILED: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    payload = {
        "status": "ok",
        "dry_run": report.dry_run,
        "appended": [
            {
                "kind": row.kind,
                "ref_id": row.ref_id,
                "seq": row.seq,
                "recorded_at": row.recorded_at.isoformat(),
            }
            for row in report.appended
        ],
        "skipped": [
            {"kind": kind, "ref_id": ref_id} for kind, ref_id in report.skipped
        ],
        "count": len(report.appended),
        "skipped_count": len(report.skipped),
        "backfill_started_at": report.started_at,
        "head_seq": report.head_seq,
        "head_hash": report.head_hash,
    }
    if as_json:
        _emit_json(payload)
        return
    verb = "would append" if report.dry_run else "appended"
    typer.echo(
        f"audit backfill {'dry run' if report.dry_run else 'complete'}: "
        f"{verb} {len(report.appended)} entries, "
        f"skipped {len(report.skipped)} already chained; "
        f"head {report.head_hash[:12]}"
    )


@audit_app.command("export")
def audit_export(
    out: Path = typer.Option(..., "--out", help="Destination JSON file"),
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
) -> None:
    """Export the chain and its head checkpoint for offline verification."""

    stamp = _stamp_option(as_of) if as_of else None
    load_settings()
    chain = AuditChain(_open_store(db))
    checkpoint = chain.export(out, as_of=stamp)
    typer.echo(f"exported {checkpoint.count} entries to {out}")


def _audit_signing_key(key: Optional[str]) -> tuple[str, str]:
    """Resolve the signing key path and key id, refusing an anonymous key."""

    source = key or os.environ.get("JANUS_AUDIT_KEY")
    if not source:
        raise typer.BadParameter(
            "provide --key or set JANUS_AUDIT_KEY to a file holding an Ed25519 "
            "private key (PEM or raw 32-byte seed)"
        )
    return source, os.environ.get("JANUS_AUDIT_KEY_ID") or "local"


@audit_app.command("checkpoint")
def audit_checkpoint(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Destination anchor JSON file"
    ),
    schedule: Optional[Path] = typer.Option(
        None,
        "--schedule",
        help="Schedule file whose optional [audit_checkpoint] table is used",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview the checkpoint without signing or writing"
    ),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Anchor only the prefix recorded at or before this instant",
        callback=_audit_as_of_callback,
    ),
    key: Optional[str] = typer.Option(
        None,
        "--key",
        help="Ed25519 private key file (PEM or raw seed); defaults to JANUS_AUDIT_KEY",
    ),
    key_id: Optional[str] = typer.Option(
        None, "--key-id", help="Key id recorded in the anchor"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Sign the chain head with Ed25519 and write an offline anchor.

    The anchor is small enough to publish, email or copy to object storage. A
    verifier needs only the public key, so possession of the store is no longer
    enough to rewrite history unseen. With ``--schedule`` the optional
    ``[audit_checkpoint]`` table supplies the wall-clock target, key id and
    output path; the key itself still comes from ``--key`` or the environment.
    """

    from .logging import log_event
    from .memory.audit_sign import sign_checkpoint, write_anchor

    if out is not None and schedule is not None:
        raise typer.BadParameter(
            "--out and --schedule are mutually exclusive; provide exactly one"
        )
    if out is None and schedule is None:
        raise typer.BadParameter("provide exactly one of --out or --schedule")
    scheduled = None
    if schedule is not None:
        try:
            scheduled = load_audit_checkpoint_schedule(schedule)
        except RetentionScheduleError as exc:
            raise typer.BadParameter(str(exc)) from exc
        target = scheduled.out_path
    else:
        if out is None:
            raise typer.BadParameter("provide exactly one of --out or --schedule")
        target = out
    stamp = _as_of_option(as_of) if as_of else None
    run_at = datetime.now(timezone.utc)
    cut = stamp if stamp is not None else run_at
    source: Optional[str] = None
    fallback_key_id = "local"
    if not dry_run:
        source, fallback_key_id = _audit_signing_key(key)
    effective_key_id = (
        key_id
        or (scheduled.key_id if scheduled is not None else fallback_key_id)
    )
    load_settings()
    chain = AuditChain(_open_store(db))
    try:
        checkpoint = chain.checkpoint(as_of=cut)
        anchor = None
        if not dry_run:
            if source is None:
                raise typer.BadParameter(
                    "provide --key or set JANUS_AUDIT_KEY to a file holding an "
                    "Ed25519 private key"
                )
            anchor = sign_checkpoint(
                checkpoint,
                source,
                key_id=effective_key_id,
            )
    except AuditError as exc:
        typer.echo(f"audit checkpoint refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if anchor is not None:
        write_anchor(anchor, target)
    log_event(
        "audit_checkpoint_run",
        at=_utc_stamp(run_at),
        as_of=_utc_stamp(cut),
        head_seq=checkpoint.head_seq,
        head_hash=checkpoint.head_hash,
        count=checkpoint.count,
        out=str(target),
        timezone=scheduled.timezone if scheduled is not None else "",
        dry_run=dry_run,
    )
    payload = {
        "status": "dry_run" if dry_run else "signed",
        "algorithm": anchor["algorithm"] if anchor is not None else "ed25519",
        "key_id": anchor["key_id"] if anchor is not None else effective_key_id,
        "count": checkpoint.count,
        "head_seq": checkpoint.head_seq,
        "head_hash": checkpoint.head_hash,
        "out": str(target),
    }
    if schedule is not None or dry_run:
        payload["as_of"] = _utc_stamp(cut)
        payload["dry_run"] = dry_run
        payload["timezone"] = scheduled.timezone if scheduled is not None else ""
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    elif dry_run:
        typer.echo(
            f"audit checkpoint dry-run: count={checkpoint.count} "
            f"head_seq={checkpoint.head_seq} head_hash={checkpoint.head_hash} "
            f"out={target} as_of={_utc_stamp(cut)} "
            f"timezone={payload['timezone']} dry_run=true"
        )
    else:
        typer.echo(
            f"audit anchor signed: {checkpoint.count} entries, "
            f"head {checkpoint.head_hash[:12]} key {payload['key_id']} -> {target}"
        )


@audit_app.command("anchor")
def audit_anchor(
    source: Path = typer.Option(
        ..., "--source", help="Checkpoint or audit export to re-sign"
    ),
    out: Path = typer.Option(..., "--out", help="Destination anchor JSON file"),
    key: Optional[str] = typer.Option(
        None,
        "--key",
        help="Ed25519 private key file (PEM or raw seed); defaults to JANUS_AUDIT_KEY",
    ),
    key_id: Optional[str] = typer.Option(
        None, "--key-id", help="Key id recorded in the anchor"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Sign an existing checkpoint or audit export as an offline anchor."""

    from .memory.audit_sign import sign_checkpoint, write_anchor

    key_source, default_key_id = _audit_signing_key(key)
    load_settings()
    try:
        checkpoint = AuditChain.checkpoint_from_file(source, allow_signed=True)
        anchor = sign_checkpoint(
            checkpoint,
            key_source,
            key_id=key_id or default_key_id,
        )
    except AuditError as exc:
        typer.echo(f"audit anchor refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    write_anchor(anchor, out)
    payload = {
        "status": "signed",
        "algorithm": anchor["algorithm"],
        "key_id": anchor["key_id"],
        "count": checkpoint.count,
        "head_seq": checkpoint.head_seq,
        "head_hash": checkpoint.head_hash,
        "out": str(out),
    }
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(
            f"audit anchor signed: {checkpoint.count} entries, "
            f"head {checkpoint.head_hash[:12]} key {anchor['key_id']} -> {out}"
        )


def _share_signer(key_id: str):
    from .share.signing import ShareSigner

    secret = os.environ.get("JANUS_SHARE_SECRET")
    if not secret:
        raise typer.BadParameter("set JANUS_SHARE_SECRET to sign or verify shares")
    return ShareSigner(secret, key_id=key_id)


_REVOKED_FILE_LIMIT = 1024 * 1024


def _load_revoked_json(path: Path) -> object:
    """Read ``--revoked FILE`` with a bounded read, then parse JSON (#970)."""

    try:
        with path.open("rb") as handle:
            raw = handle.read(_REVOKED_FILE_LIMIT + 1)
    except OSError as exc:
        raise typer.BadParameter(f"--revoked: cannot read {path}: {exc}") from exc
    if len(raw) > _REVOKED_FILE_LIMIT:
        raise typer.BadParameter(
            f"--revoked: {path} exceeds the {_REVOKED_FILE_LIMIT}-byte size limit"
        )
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise typer.BadParameter(f"--revoked: cannot read {path}: {exc}") from exc


def _revoked_key_ids(path: Optional[Path]) -> Optional[frozenset[str]]:
    """Load ``--revoked FILE``: a JSON array of non-empty key id strings (#934)."""

    if path is None:
        return None
    document = _load_revoked_json(path)
    if not isinstance(document, list) or not all(
        isinstance(item, str) and item for item in document
    ):
        raise typer.BadParameter(
            f"--revoked: {path} must be a JSON array of non-empty strings"
        )
    return frozenset(document)


def _revoked_fingerprints(path: Optional[Path]) -> Optional[frozenset[str]]:
    """Load ``--revoked FILE`` for ``gate accept``: signer fingerprints (#931)."""

    from .share.keys import FINGERPRINT_HEX_LENGTH

    if path is None:
        return None
    document = _load_revoked_json(path)
    if not isinstance(document, list) or not all(
        isinstance(item, str)
        and len(item) == FINGERPRINT_HEX_LENGTH
        and all(char in "0123456789abcdef" for char in item)
        for item in document
    ):
        raise typer.BadParameter(
            f"--revoked: {path} must be a JSON array of "
            f"{FINGERPRINT_HEX_LENGTH}-character lowercase hex fingerprints"
        )
    return frozenset(document)


def _share_service(db: Optional[str], key_id: str):
    from .share.service import ShareService

    return ShareService(
        _open_store(db), _share_signer(key_id), settings=load_settings()
    )


@share_app.command("request")
def share_request(
    kind: str = typer.Option(..., "--kind", help="thesis, forecast, brief, ..."),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    snapshot_hash: str = typer.Option(..., "--snapshot-hash", help="As-of snapshot hash"),
    payload: Optional[str] = typer.Option(None, "--payload", help="JSON payload"),
    payload_file: Optional[Path] = typer.Option(None, "--payload-file", help="JSON file"),
    requested_by: str = typer.Option("local", "--requested-by", help="Requester"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Create a pending share request and print its approval card."""

    from .share.service import ShareService

    if (payload is None) == (payload_file is None):
        raise typer.BadParameter("provide exactly one of --payload or --payload-file")
    try:
        if payload is not None:
            body = json.loads(payload)
        else:
            if payload_file is None:  # explicit narrowing; assert is stripped under -O
                raise typer.BadParameter("provide exactly one of --payload or --payload-file")
            body = json.loads(payload_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, TypeError, OSError) as exc:
        raise typer.BadParameter("payload must be valid JSON") from exc
    stamp = _stamp_option(as_of)
    try:
        service = ShareService(_open_store(db), settings=load_settings())
        request = service.request(
            kind=kind,
            payload=body,
            as_of=stamp,
            snapshot_hash=snapshot_hash,
            requested_by=requested_by,
        )
    except LicenseExportDenied as exc:
        typer.echo(f"{exc.code}: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    card = request.card().to_dict()
    if as_json:
        typer.echo(json.dumps(card, indent=2, sort_keys=True))
        return
    typer.echo(f"request: {card['request_id']} ({card['status']})")
    typer.echo(f"{card['title']} as_of={card['as_of']} snapshot={card['snapshot_hash']}")
    typer.echo(f"payload_hash: {card['payload_hash']}")
    for warning in card["warnings"]:
        typer.echo(f"! {warning}")
    typer.echo(f"approve with: janus share approve {card['request_id']} --approver <name>")


@share_app.command("approve")
def share_approve(
    request_id: str = typer.Argument(..., help="Share request id"),
    approver: str = typer.Option("local", "--approver", help="Approver identity"),
    key_id: str = typer.Option("local", "--key-id", help="Bot-social key id"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Approve and sign a pending share request."""

    service = _share_service(db, key_id)
    try:
        request = service.approve(request_id, approver=approver)
    except (KeyError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    envelope = request.envelope or {}
    if as_json:
        typer.echo(json.dumps(envelope, indent=2, sort_keys=True))
        return
    typer.echo(f"approved {request.id} by {request.approved_by}")
    typer.echo(f"signature: {envelope.get('signature')}")


@share_app.command("reject")
def share_reject(
    request_id: str = typer.Argument(..., help="Share request id"),
    approver: str = typer.Option("local", "--approver", help="Approver identity"),
    reason: str = typer.Option("", "--reason", help="Rejection reason"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
) -> None:
    """Reject a pending share request without signing."""

    from .share.service import ShareService

    service = ShareService(_open_store(db))
    try:
        request = service.reject(request_id, approver=approver, reason=reason)
    except (KeyError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"rejected {request.id} by {request.approved_by}")


@share_app.command("list")
def share_list(
    status: Optional[str] = typer.Option(None, "--status", help="pending, approved, rejected"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List share requests."""

    from .share.service import ShareService

    service = ShareService(_open_store(db))
    requests = [request.to_dict() for request in service.list(status)]
    if as_json:
        typer.echo(json.dumps(requests, indent=2, sort_keys=True, default=str))
        return
    if not requests:
        typer.echo("no share requests")
        return
    for request in requests:
        typer.echo(
            f"{request['id']} {request['status']} {request['kind']} "
            f"as_of={request['as_of']} by={request['requested_by']}"
        )


@share_app.command("verify")
def share_verify(
    envelope_file: Path = typer.Argument(..., help="Signed share envelope JSON"),
    request_id: str = typer.Option(..., "--request-id", help="Request id the envelope must bind"),
    key_id: str = typer.Option("local", "--key-id", help="Bot-social key id"),
    revoked_file: Optional[Path] = typer.Option(
        None, "--revoked", help="JSON array of revoked key ids"
    ),
) -> None:
    """Verify a signed share envelope against the request it claims to approve.

    Authenticates without consuming: ``janus share accept`` is the command that
    records the nonce, so verifying the same envelope twice stays possible.
    """

    try:
        envelope = json.loads(envelope_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise typer.BadParameter("envelope must be valid JSON") from exc
    revoked = _revoked_key_ids(revoked_file)
    signer = _share_signer(key_id)
    if revoked is None:
        if signer.verify(envelope, request_id=request_id):
            typer.echo("valid signature")
            return
        typer.echo("invalid signature")
        raise typer.Exit(code=1)
    verdict = signer.check(
        envelope, request_id=request_id, revoked_key_ids=revoked
    )
    if verdict.valid:
        typer.echo("valid signature")
        return
    if verdict.status == "revoked":
        typer.echo("revoked")
        raise typer.Exit(code=4)
    typer.echo("invalid signature")
    raise typer.Exit(code=1)


@share_app.command("accept")
def share_accept(
    envelope_file: Path = typer.Argument(..., help="Signed share envelope JSON"),
    request_id: str = typer.Option(..., "--request-id", help="Request id the envelope must bind"),
    key_id: str = typer.Option("local", "--key-id", help="Bot-social key id"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    revoked_file: Optional[Path] = typer.Option(
        None, "--revoked", help="JSON array of revoked key ids"
    ),
) -> None:
    """Accept a signed envelope once: record its nonce, refuse a replay."""

    try:
        envelope = json.loads(envelope_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise typer.BadParameter("envelope must be valid JSON") from exc
    # Parse --revoked before the store is opened: a bad file must write nothing.
    revoked = _revoked_key_ids(revoked_file)
    service = _share_service(db, key_id)
    try:
        verdict = service.accept(
            envelope, request_id=request_id, revoked_key_ids=revoked
        )
    except (KeyError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    _gate_exit(verdict)


gate_app = typer.Typer(help="File-based approval gate for signed share bundles.")
share_app.add_typer(gate_app, name="gate")

GATE_EXIT_CODES = {
    "valid": 0,
    "malformed": 2,
    "unknown_signer": 3,
    "invalid_signature": 4,
    "expired": 4,
    "revoked": 4,
    "replayed": 4,
    "snapshot_mismatch": 4,
    "approval_verified": 0,
    "approval_verified_self": 0,
    "approval_mismatch": 2,
    "self_approval": 2,
}
DEFAULT_AUDIT_LOG = "~/.janus/share/audit.jsonl"


def _share_gate(out: Optional[str], audit_log: Optional[str]) -> tuple[Path, Any]:
    from .share.audit import AuditLog

    return (
        Path(out).expanduser() if out else Path.cwd(),
        AuditLog(Path(audit_log).expanduser() if audit_log else Path(DEFAULT_AUDIT_LOG).expanduser()),
    )


def _trusted_keys(path: Path) -> dict[str, str]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise typer.BadParameter(f"--trusted: cannot read {path}: {exc}") from exc
    if not isinstance(document, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in document.items()
    ):
        raise typer.BadParameter(f"--trusted: {path} must map fingerprint to public key")
    return document


def _gate_exit(verdict: object) -> None:
    status = getattr(verdict, "status", "malformed")
    reason = getattr(verdict, "reason", "")
    typer.echo(f"{status}{': ' + reason if reason else ''}")
    code = GATE_EXIT_CODES.get(status, 2)
    if code:
        raise typer.Exit(code=code)


@gate_app.command("request")
def gate_request(
    kind: str = typer.Option(..., "--kind", help="thesis or forecast"),
    subject: str = typer.Option(..., "--subject", help="Subject id the share is about"),
    payload: str = typer.Option(..., "--payload", help="JSON object or @file"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    requested_by: str = typer.Option("local", "--requested-by", help="Requester"),
    requested_at: Optional[str] = typer.Option(
        None, "--requested-at", help="Request instant (default: now)"
    ),
    out: Optional[str] = typer.Option(None, "--out", help="Share directory"),
    audit_log: Optional[str] = typer.Option(None, "--audit-log", help="JSONL audit log"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Stage a share request as pending; nothing is signed yet."""

    from .share.bundle import BundleRequest
    from .share.flow import request_share

    stamp = _as_of_option(as_of)
    raw = Path(payload[1:]).read_text(encoding="utf-8") if payload.startswith("@") else payload
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"--payload: not valid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise typer.BadParameter("--payload must be a JSON object")
    directory, audit = _share_gate(out, audit_log)
    try:
        request = BundleRequest.new(
            kind=kind,
            subject_id=subject,
            as_of=stamp,
            payload=body,
            requested_by=requested_by,
            requested_at=(
                _stamp_option(requested_at, "--requested-at")
                if requested_at is not None
                else None
            ),
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    try:
        path = request_share(request, directory, audit)
    except (KeyError, ValueError, OSError) as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        typer.echo(json.dumps({"id": request.id, "path": str(path)}, sort_keys=True))
        return
    typer.echo(f"pending {request.id} at {path}")


@gate_app.command("approve")
def gate_approve(
    request_id: str = typer.Argument(..., help="Pending share request id"),
    by: Optional[str] = typer.Option(None, "--by", help="Approver label (default: signer fingerprint)"),
    out: Optional[str] = typer.Option(None, "--out", help="Share directory"),
    audit_log: Optional[str] = typer.Option(None, "--audit-log", help="JSONL audit log"),
    identity: Optional[Path] = typer.Option(None, "--identity", help="Ed25519 seed PEM"),
    allow_self_approval: bool = typer.Option(False, "--allow-self-approval", help="Record an approval of your own request"),
) -> None:
    """Approve one pending request."""

    from .share.flow import approve
    from .share.keys import Identity

    directory, audit = _share_gate(out, audit_log)
    if identity is None:
        typer.echo("error [identity_required]: gate approve needs --identity <pem>", err=True)
        raise typer.Exit(code=2)
    try:
        key = Identity.load(identity)
    except (OSError, ValueError) as exc:
        typer.echo(f"error [identity]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    try:
        approve(request_id, by if by is not None else key.fingerprint(), directory, audit, identity=key, allow_self_approval=allow_self_approval)
    except (KeyError, ValueError, OSError) as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"approved {request_id}")


@gate_app.command("reject")
def gate_reject(
    request_id: str = typer.Argument(..., help="Pending share request id"),
    by: str = typer.Option(..., "--by", help="Approver identity"),
    reason: str = typer.Option(..., "--reason", help="Why it was rejected"),
    out: Optional[str] = typer.Option(None, "--out", help="Share directory"),
    audit_log: Optional[str] = typer.Option(None, "--audit-log", help="JSONL audit log"),
) -> None:
    """Reject one pending request; no bundle is written."""

    from .share.flow import reject

    directory, audit = _share_gate(out, audit_log)
    try:
        reject(request_id, by, reason, directory, audit)
    except (KeyError, ValueError, OSError) as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"rejected {request_id}")


@gate_app.command("sign")
def gate_sign(
    request_id: str = typer.Argument(..., help="Approved share request id"),
    out: Optional[str] = typer.Option(None, "--out", help="Share directory"),
    audit_log: Optional[str] = typer.Option(None, "--audit-log", help="JSONL audit log"),
    identity: Optional[Path] = typer.Option(None, "--identity", help="Ed25519 seed PEM"),
    at: Optional[str] = typer.Option(None, "--at", help="Signing instant (default: now)"),
) -> None:
    """Sign an approved, unexpired request with the local Ed25519 identity."""

    from .share.flow import sign_approved
    from .share.keys import Identity

    directory, audit = _share_gate(out, audit_log)
    try:
        key = Identity.load_or_create(identity)
    except (OSError, ValueError) as exc:
        typer.echo(f"error [identity]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    moment = _stamp_option(at, "--at") if at is not None else None
    try:
        signed = sign_approved(request_id, key, directory, audit, at=moment)
    except (KeyError, ValueError, OSError) as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"signed {request_id} fingerprint={signed.signer['fingerprint']}")


@gate_app.command("accept")
def gate_accept(
    bundle: Path = typer.Argument(..., help="Signed bundle JSON"),
    trusted: Path = typer.Option(..., "--trusted", help="Fingerprint to public key map"),
    audit_log: Optional[str] = typer.Option(None, "--audit-log", help="JSONL audit log"),
    now: Optional[str] = typer.Option(None, "--now", help="Verification instant"),
    approval: Optional[Path] = typer.Option(None, "--approval", help="Signed approval stamp to verify with the bundle"),
    revoked: Optional[Path] = typer.Option(
        None, "--revoked", help="JSON array of revoked signer fingerprints"
    ),
) -> None:
    """Verify a bundle, record one accepted line, refuse a replay."""

    from .share.flow import accept_file

    # Parse --revoked before verification or any audit write: a bad file must
    # be a usage error (exit 2) with nothing written.
    revoked_fingerprints = _revoked_fingerprints(revoked)
    directory, audit = _share_gate(None, audit_log)
    moment = _stamp_option(now, "--now") if now is not None else None
    try:
        verdict = accept_file(
            bundle,
            _trusted_keys(trusted),
            audit,
            now=moment,
            approval=approval,
            revoked_fingerprints=revoked_fingerprints,
        )
    except (KeyError, ValueError, OSError) as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    _gate_exit(verdict)


@entity_app.command("resolve")
def entity_resolve(
    alias: str = typer.Argument(..., help="Ticker, CIK, or name alias"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Resolve an alias to one entity."""

    entity = EntityGraph(_open_store(db)).resolve(alias)
    if entity is None:
        typer.echo(f"entity not found: {alias}", err=True)
        raise typer.Exit(code=1)
    if as_json:
        typer.echo(json.dumps(entity.to_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(
            f"{entity.id} {entity.name} ticker={entity.ticker or '-'} cik={entity.cik or '-'}"
        )


@entity_app.command("show")
def entity_show(
    entity_id: str = typer.Argument(..., help="Entity id"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show an entity and its aliases."""

    graph = EntityGraph(_open_store(db))
    entity = graph.get(entity_id)
    if entity is None:
        typer.echo(f"entity not found: {entity_id}", err=True)
        raise typer.Exit(code=1)
    payload = {
        **entity.to_dict(),
        "aliases": [alias.to_dict() for alias in graph.aliases(entity_id)],
    }
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(f"{entity.id} {entity.name}")
        for alias in payload["aliases"]:
            typer.echo(f"- {alias['alias']} ({alias['source']})")


@entity_app.command("audit-ids")
def entity_audit_ids(
    strict: bool = typer.Option(
        False, "--strict", help="Exit 3 when any stored entity id is outside the charset"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Read-only audit of stored entity_id values outside the charset."""

    report = audit_entity_ids(_open_existing_store(db))
    if as_json:
        typer.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        for item in report["tables"]:
            samples = ", ".join(repr(value) for value in item["samples"]) or "-"
            typer.echo(
                f"{item['table']} rows={item['rows']} "
                f"nonconforming={item['nonconforming']} samples={samples}"
            )
        typer.echo(
            f"total rows={report['total_rows']} "
            f"nonconforming={report['total_nonconforming']}"
        )
    if strict and report["total_nonconforming"] > 0:
        raise typer.Exit(code=3)


@entity_app.command("list")
def entity_list(
    limit: int = typer.Option(200, "--limit", help="Maximum entities"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List entities in the graph."""

    try:
        entities = EntityGraph(_open_store(db)).list(limit)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    payload = [entity.to_dict() for entity in entities]
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    elif not payload:
        typer.echo("no entities")
    else:
        for entity in payload:
            typer.echo(f"{entity['id']} {entity['name']} ticker={entity['ticker'] or '-'}")


def _retention_rule(value: str) -> RetentionRule:
    parts = value.split(":")
    if len(parts) != 3:
        raise typer.BadParameter("rules use SOURCE:KIND:DAYS, e.g. rss:news:30")
    source, kind, days = parts
    try:
        return RetentionRule(source=source, kind=kind, max_age_days=int(days))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@retention_app.command("apply")
def retention_apply(
    as_of: str = typer.Option(..., "--as-of", help="Retention cutoff timestamp"),
    rule: Optional[list[str]] = typer.Option(None, "--rule", help="SOURCE:KIND:DAYS (repeatable)"),
    default_days: Optional[int] = typer.Option(
        None, "--default-days", help="Fallback max age for unmatched rows"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report without deleting"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Delete observations whose retention window has expired."""

    stamp = _stamp_option(as_of)
    policy = None
    if rule or default_days is not None:
        policy = RetentionPolicy(
            rules=tuple(_retention_rule(item) for item in (rule or [])),
            default_max_age_days=default_days,
        )
    settings = load_settings()
    result = apply_retention(
        _open_store(db),
        as_of=stamp,
        policy=policy,
        settings=settings,
        dry_run=dry_run,
    )
    if as_json:
        typer.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(f"scanned={result.scanned} deleted={result.deleted} kept={result.kept}")


@retention_app.command("run")
def retention_run(
    schedule: Optional[Path] = typer.Option(
        None,
        "--schedule",
        help="Schedule file with the maintenance time and policy",
    ),
    rule: Optional[list[str]] = typer.Option(
        None, "--rule", help="SOURCE:KIND:DAYS (repeatable; replaces the file's rules)"
    ),
    default_days: Optional[int] = typer.Option(
        None,
        "--default-days",
        help="Fallback max age for unmatched rows (overrides the file)",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Force the cutoff timestamp instead of the run instant"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report without deleting"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Apply the scheduled retention policy once, as an outside scheduler would."""

    try:
        loaded = load_schedule(schedule)
        policy = None
        if rule or default_days is not None:
            policy = RetentionPolicy(
                rules=(tuple(_retention_rule(item) for item in rule) if rule else loaded.rules),
                default_max_age_days=(
                    default_days if default_days is not None else loaded.default_max_age_days
                ),
            )
        stamp = _stamp_option(as_of) if as_of is not None else None
        load_settings()
        result = run_scheduled_retention(
            _open_store(db),
            schedule=loaded,
            now=stamp,
            dry_run=dry_run,
            policy=policy,
        )
    except RetentionScheduleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(f"scanned={result.scanned} deleted={result.deleted} kept={result.kept}")


def _scrub_rotation(
    rotated_by: Optional[str],
    rotated_at: Optional[str],
    rotation_ref: Optional[str],
) -> Optional[RotationRecord]:
    given = (rotated_by, rotated_at, rotation_ref)
    if all(value is None for value in given):
        return None
    if any(value is None for value in given):
        raise typer.BadParameter("--rotated-by, --rotated-at and --rotation-ref go together")
    return RotationRecord(
        rotated_by=str(rotated_by),
        rotated_at=str(rotated_at),
        reference=str(rotation_ref),
    )


@deadletter_app.command("scrub")
def dead_letter_scrub(
    apply: bool = typer.Option(
        False, "--apply", help="Rewrite the reported rows (needs --report and --backup)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report every row that would change; writes nothing"
    ),
    report: Optional[Path] = typer.Option(
        None, "--report", help="Archived dry-run report (required with --apply)"
    ),
    out: Optional[Path] = typer.Option(None, "--out", help="Write the dry-run report to this path"),
    backup_path: Optional[Path] = typer.Option(
        None, "--backup", help="Backup destination (required with --apply)"
    ),
    rotated_by: Optional[str] = typer.Option(
        None, "--rotated-by", help="Who rotated the exposed credential"
    ),
    rotated_at: Optional[str] = typer.Option(
        None, "--rotated-at", help="When the credential was rotated (ISO 8601)"
    ),
    rotation_ref: Optional[str] = typer.Option(
        None, "--rotation-ref", help="Rotation ticket or reference"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
) -> None:
    """Report or rewrite credentials persisted in pre-fix dead-letter rows.

    The dry-run writes nothing and is deterministic; its report names every
    row, the rule that matched and a masked preview. ``--apply`` refuses to run
    without rotation evidence in the archived report and refuses when the store
    no longer matches that report. The real store is an Operator action.
    """

    if dry_run == apply:
        typer.echo("choose exactly one of --dry-run or --apply", err=True)
        raise typer.Exit(code=2)

    load_settings()
    store = _open_store(db)
    if dry_run:
        rotation = _scrub_rotation(rotated_by, rotated_at, rotation_ref)
        result = dead_letter_dry_run(store, rotation=rotation)
        if out is not None:
            write_scrub_report(result, out)
        typer.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return

    if report is None or backup_path is None:
        typer.echo("--apply needs --report and --backup", err=True)
        raise typer.Exit(code=2)
    archived = load_report(report)
    flags_rotation = _scrub_rotation(rotated_by, rotated_at, rotation_ref)
    if flags_rotation is not None:
        if archived.rotation is None:
            typer.echo(
                "the archived report carries no rotation evidence; re-run the "
                "dry-run with --rotated-by/--rotated-at/--rotation-ref",
                err=True,
            )
            raise typer.Exit(code=2)
        if flags_rotation != archived.rotation:
            typer.echo(
                "rotation flags do not match the archived report: "
                f"flags={flags_rotation.to_dict()} "
                f"report={archived.rotation.to_dict()}",
                err=True,
            )
            raise typer.Exit(code=2)
    try:
        applied = apply_scrub(
            store,
            report=archived,
            rotation=archived.rotation,
            backup_path=backup_path,
        )
    except (OSError, ValueError) as exc:
        typer.echo(f"scrub refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(applied.to_dict(), indent=2, sort_keys=True))


@deadletter_app.command("drill")
def dead_letter_drill(
    out: Optional[Path] = typer.Option(None, "--out", help="Write the drill JSON here"),
    workdir: Optional[Path] = typer.Option(
        None, "--workdir", help="Scratch directory (a temp dir is used by default)"
    ),
) -> None:
    """Exercise seed -> scrub -> restore on a scratch store, never a real one."""

    directory = workdir or Path(tempfile.mkdtemp(prefix="janus-dead-letter-drill-"))
    result = run_drill(directory)
    payload = result.to_dict()
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    if not result.ok:
        raise typer.Exit(code=1)


@retention_app.command("export")
def retention_export(
    entity: str = typer.Argument(..., help="Entity id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    out: Path = typer.Option(..., "--out", help="JSONL output path"),
    field: Optional[list[str]] = typer.Option(
        None, "--field", help="Field name to redact (repeatable)"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
) -> None:
    """Export one entity's as-of observations with selected fields redacted."""

    stamp = _stamp_option(as_of)
    settings = load_settings()
    store = _open_store(db)
    rows = store.query_observations_as_of(entity, stamp, mode="published")
    try:
        guard_outbound(
            chain=AuditChain(store),
            sources=(row.source for row in rows),
            capability="export",
            path="retention export",
            settings=settings,
        )
    except LicenseExportDenied as exc:
        typer.echo(f"{exc.code}: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    target = export_redacted(rows, out, fields=field or [])
    typer.echo(f"wrote {len(rows)} redacted observation(s) to {target}")


@db_app.command("check")
def db_check(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Run SQLite integrity and foreign-key checks on a possibly corrupt file."""

    settings = load_settings()
    report = integrity_check(db or settings.database)
    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(
            f"ok={report.ok} integrity={', '.join(report.integrity)} "
            f"foreign_key_errors={len(report.foreign_key_errors)}"
        )
    if not report.ok:
        raise typer.Exit(code=1)


@db_app.command("backup")
def db_backup(
    out: Path = typer.Argument(..., help="Backup destination"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing non-empty target"),
) -> None:
    """Write a consistent SQLite backup."""

    try:
        target = backup(_open_store(db), out, force=force)
    except (BackupError, FileExistsError, RestoreError, OSError, sqlite3.Error) as exc:
        typer.echo(f"backup failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"wrote {target}")


@db_app.command("verify")
def db_verify(
    backup_file: Path = typer.Argument(..., help="Backup file to verify"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Verify a backup read-only: integrity, foreign keys and schema version."""

    report = verify_backup(backup_file)
    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(
            f"ok={report.ok} path={report.path} bytes={report.bytes} "
            f"schema={report.schema_version} "
            f"code_schema={report.code_schema_version} "
            f"future_schema={str(report.future_schema).lower()} "
            f"integrity={', '.join(report.integrity)} "
            f"foreign_key_errors={len(report.foreign_key_errors)}"
        )
    if not report.ok:
        raise typer.Exit(code=1)


@db_app.command("restore")
def db_restore(
    backup_file: Path = typer.Argument(..., help="Verified backup to restore"),
    to: Path = typer.Option(..., "--to", help="Destination database path"),
    force: bool = typer.Option(
        False, "--force", help="Overwrite an existing non-empty destination"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Restore a verified backup; close any store using the destination first."""

    try:
        payload = restore(backup_file, to, force=force)
    except (RestoreError, OSError, sqlite3.Error) as exc:
        typer.echo(f"restore failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(
            f"restored {payload['backup']} -> {payload['restored']} "
            f"bytes={payload['bytes']} schema={payload['schema_version']}"
        )


@db_app.command("vacuum")
def db_vacuum(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
) -> None:
    """Reclaim unused SQLite space."""

    try:
        vacuum(_open_store(db))
    except RuntimeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo("vacuum complete")


@db_app.command("stats")
def db_stats(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show row counts, file size, and schema version."""

    payload = stats(_open_store(db))
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(
            f"path={payload['path']} bytes={payload['bytes']} "
            f"rows={payload['total_rows']} schema={payload['schema_version']}"
        )


@forecast_app.command("list")
def forecast_list(
    thesis_id: Optional[str] = typer.Option(None, "--thesis-id", help="Filter by thesis"),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Only forecasts recorded at or before this instant"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List recorded forecasts."""

    stamp = _as_of_option(as_of) if as_of is not None else None
    # The operator's CLI is not the MCP boundary (#492): it keeps printing every
    # row, so it reads the store directly rather than taking the tool's page.
    service = _service(db)
    payload = [
        prediction.model_dump(mode="json")
        for prediction in service.store.list_predictions(
            thesis_id=thesis_id, as_of=stamp
        )
    ]
    if as_json:
        _emit_json(payload)
        return
    if not payload:
        typer.echo("no forecasts")
        return
    for row in payload:
        typer.echo(
            f"{row['id']} {row['target']} p={row['probability']} "
            f"as_of={row['as_of']} model={row['model_version']} "
            f"{level_span(row.get('quantiles') or {})}"
        )


@forecast_app.command("create")
def forecast_create(
    thesis_id: str = typer.Option(..., "--thesis-id", help="Thesis id"),
    target: str = typer.Option("direction", "--target", help="Forecast target"),
    horizon: str = typer.Option("1M", "--horizon", help="Forecast horizon"),
    probability: float = typer.Option(..., "--probability", help="P(up), 0..1"),
    model_version: str = typer.Option(..., "--model-version", help="Model version"),
    features_hash: str = typer.Option(..., "--features-hash", help="Feature vector hash"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    quantiles: Optional[str] = typer.Option(None, "--quantiles", help="JSON quantiles"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Record a forecast before its outcome exists."""

    parsed_quantiles = _parse_quantile_map(quantiles) if quantiles else None
    stamp = _stamp_option(as_of)
    try:
        payload = _service(db).create_forecast(
            thesis_id=thesis_id,
            target=target,
            horizon=horizon,
            as_of=stamp,
            probability=probability,
            model_version=model_version,
            features_hash=features_hash,
            quantiles=parsed_quantiles,
        )
    except (KeyError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(f"forecast {payload['id']} p={payload['probability']}")


@forecast_app.command("combine")
def forecast_combine(
    thesis_id: str = typer.Argument(..., help="Thesis id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    horizon: Optional[str] = typer.Option(None, "--horizon", help="Only this horizon"),
    max_weight: float = typer.Option(
        0.5, "--max-weight", help="Cap on any single member's weight"
    ),
    min_members: int = typer.Option(
        2, "--min-members", help="Minimum number of members"
    ),
    min_history: int = typer.Option(
        10, "--min-history", help="Settled outcomes required per member"
    ),
    brier_floor: float = typer.Option(
        0.01, "--brier-floor", help="Lower bound for the inverse-Brier weight"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Combine a thesis's member forecasts by calibrated weight."""

    stamp = _as_of_option(as_of)
    if not 0.0 < max_weight <= 1.0:
        raise typer.BadParameter("--max-weight must be in (0, 1]")
    if min_members < 1:
        raise typer.BadParameter("--min-members must be positive")
    if min_history < 1:
        raise typer.BadParameter("--min-history must be positive")
    if brier_floor <= 0.0:
        raise typer.BadParameter("--brier-floor must be positive")

    try:
        payload = _service(db).combine_forecasts(
            thesis_id,
            stamp,
            horizon=horizon,
            max_weight=max_weight,
            min_members=min_members,
            min_history=min_history,
            brier_floor=brier_floor,
        )
    except (KeyError, ValueError) as exc:
        code = getattr(exc, "code", "")
        prefix = f"{code}: " if code else ""
        typer.echo(f"combine: {prefix}{exc}", err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"combined p={payload['probability']:.6f} "
        f"effective={payload['effective_members']:.2f} "
        f"disagreement={payload['disagreement']:.4f} "
        f"ensemble_brier={payload['ensemble_brier']:.4f} "
        f"digest={payload['digest'][:16]}"
    )
    for member in payload["members"]:
        capped = " capped" if member["capped"] else ""
        family = f" family={member['family']}" if member.get("family") else ""
        typer.echo(
            f"- {member['member']} weight={member['weight']:.4f} "
            f"p={member['probability']:.4f} brier={member['brier']:.4f} "
            f"samples={member['samples']}{family}{capped}"
        )
    for entry in payload.get("excluded", []):
        typer.echo(f"- {entry['member']} excluded: {entry['reason']}")
    families = payload.get("families") or {}
    for entry in families.get("missing", []):
        typer.echo(f"- {entry['family']} family missing: {entry['reason']}")


@forecast_app.command("settle")
def forecast_settle(
    prediction_id: str = typer.Argument(..., help="Prediction id"),
    start_price: float = typer.Option(..., "--start-price", help="Start price"),
    end_price: float = typer.Option(..., "--end-price", help="End price"),
    realized_at: str = typer.Option(..., "--realized-at", help="Outcome timestamp"),
    source: str = typer.Option("cli", "--source", help="Outcome source"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Settle a P(up) forecast against a price pair."""

    for label, price in (("--start-price", start_price), ("--end-price", end_price)):
        if not math.isfinite(price) or price <= 0:
            raise typer.BadParameter(f"{label} must be a finite positive number")
    try:
        payload = _service(db).settle_forecast(
            prediction_id=prediction_id,
            start_price=start_price,
            end_price=end_price,
            realized_at=realized_at,
            source=source,
        )
    except (KeyError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(f"settled {prediction_id} score={payload['score']}")


@forecast_app.command("coverage")
def forecast_coverage(
    horizon: Optional[str] = typer.Option(
        None, "--horizon", help="Only this horizon (all horizons by default)"
    ),
    min_n: int = typer.Option(
        20, "--min-n", help="Settled forecasts needed before a verdict"
    ),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Only forecasts stamped at or before this instant",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score stored quantile intervals against settled price returns."""

    if min_n < 1:
        raise typer.BadParameter("--min-n must be at least 1")
    stamp = _as_of_option(as_of) if as_of is not None else None
    try:
        payload = quantile_coverage_report(
            _open_store(db), horizon=horizon, min_n=min_n, as_of=stamp
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    if as_json:
        _emit_json(payload)
        return
    if payload["rows_examined"] == 0:
        typer.echo("no settled quantile forecasts")
        return
    typer.echo(
        f"rows_examined={payload['rows_examined']} "
        f"rows_used={payload['rows_used']} skipped={len(payload['skipped'])}"
    )
    for label, stat in payload["by_level"].items():
        typer.echo(
            f"{label} n={stat['n']} hits={stat['hits']} "
            f"coverage={stat['coverage']:.6f} nominal={stat['nominal']:.6f} "
            f"wilson=[{stat['wilson_lo']:.6f},{stat['wilson_hi']:.6f}] "
            f"verdict={stat['verdict']}"
        )


@review_app.command("debrief")
def review_debrief(
    prediction_id: str = typer.Argument(..., help="Prediction id"),
    features: str = typer.Option(..., "--features", help="JSON feature object"),
    regime: Optional[str] = typer.Option(None, "--regime", help="Regime label"),
    calibration: Optional[float] = typer.Option(None, "--calibration", help="Calibration score"),
    lessons: str = typer.Option("", "--lessons", help="Lessons learned"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Record a debrief for a settled prediction."""

    parsed = _parse_number_map(features, "--features")
    if calibration is not None and (
        not math.isfinite(calibration) or not 0.0 <= calibration <= 1.0
    ):
        raise typer.BadParameter("--calibration must be a finite number in [0, 1]")
    try:
        payload = _service(db).debrief(
            prediction_id=prediction_id,
            features=parsed,
            regime=regime,
            calibration=calibration,
            lessons=lessons,
        )
    except (KeyError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(f"review {payload['id']} for {prediction_id}")


@review_app.command("narrate")
def review_narrate(
    prediction_id: str = typer.Argument(..., help="Prediction id"),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Point-in-time timestamp (default: now)",
        callback=_as_of_callback,
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Render a citation-required offline narrative debrief (read-only)."""

    from .review.narrate import NarrativeError, narrate_prediction

    stamp = _as_of_option(as_of) if as_of is not None else datetime.now(timezone.utc)
    store = _open_existing_store(db)
    try:
        payload = narrate_prediction(store, prediction_id, as_of=stamp)
    except NarrativeError as exc:
        typer.echo(f"error [narrate]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"narrative prediction={payload['prediction_id']} review={payload['review_id']} "
        f"as_of={payload['as_of']}"
    )
    for sentence in payload["sentences"]:
        typer.echo(f"{sentence['text']} [{', '.join(sentence['citations'])}]")


@review_app.command("calibration")
def review_calibration(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Point-in-time timestamp (default: now)",
        callback=_as_of_callback,
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the calibration report over settled predictions.

    The trust number always names the cut it was read at: with ``--as-of`` a
    settlement after that instant cannot move it (#520); without it the cut is
    the read instant and is printed rather than implied.
    """

    stamp = _as_of_option(as_of) if as_of else datetime.now(timezone.utc)
    payload = _service(db).calibrate(as_of=stamp, serve_text=False)
    payload["as_of"] = _utc_stamp(stamp)
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"n={payload.get('n')} brier={payload.get('brier')} "
        f"ece={payload.get('ece')} log_loss={payload.get('log_loss')}"
    )
    typer.echo(f"as_of={payload['as_of']}")


@review_app.command("drift")
def review_drift(
    as_of: str = typer.Option(
        ...,
        "--as-of",
        help="Point-in-time timestamp (timezone-aware)",
        callback=_as_of_callback,
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    window_days: int = typer.Option(30, "--window-days", help="Recent window in days"),
    baseline_days: int = typer.Option(
        90, "--baseline-days", help="Baseline window in days before recent"
    ),
    min_samples: int = typer.Option(
        20, "--min-samples", help="Minimum settled samples per window"
    ),
    thresholds: list[str] = typer.Option(
        [], "--threshold", help="METRIC=VALUE override; repeatable"
    ),
    regime_map: Optional[Path] = typer.Option(
        None, "--regime-map", help="JSON file mapping prediction ids to regime labels"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Compare recent and baseline calibration drift at an explicit cut."""

    from .forecast.drift import METRICS, DriftError, InsufficientHistory
    from .mcp.service import RegimeMapError

    def _drift_error(message: str) -> NoReturn:
        typer.echo(f"error [review drift]: {message}", err=True)
        raise typer.Exit(code=2)

    stamp = _as_of_option(as_of)
    if window_days < 1:
        _drift_error("--window-days must be positive")
    if baseline_days < 1:
        _drift_error("--baseline-days must be positive")
    if min_samples < 1:
        _drift_error("--min-samples must be positive")

    configured: dict[str, float] = {}
    for raw in thresholds:
        metric, sep, text = raw.partition("=")
        metric = metric.strip()
        if not sep or not metric or not text.strip():
            _drift_error(f"--threshold expects METRIC=VALUE, got {raw!r}")
        if metric not in METRICS:
            _drift_error(
                f"--threshold: unknown metric {metric!r}; expected one of brier, log_loss, ece"
            )
        try:
            value = float(text)
        except ValueError:
            _drift_error(f"--threshold {metric}: value must be a finite non-negative number")
        if not math.isfinite(value) or value < 0.0:
            _drift_error(f"--threshold {metric}: value must be a finite non-negative number")
        configured[metric] = value

    supplied_map: Optional[dict[str, str]] = None
    if regime_map is not None:
        try:
            raw_map = regime_map.read_text(encoding="utf-8")
        except OSError as exc:
            _drift_error(f"--regime-map: cannot read {regime_map}: {exc}")
        try:
            parsed = json.loads(raw_map, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            _drift_error(f"--regime-map: invalid JSON: {exc}")
        if not isinstance(parsed, dict):
            _drift_error("--regime-map must be a JSON object {prediction_id: regime}")
        supplied_map = parsed

    try:
        payload = _service(db).calibration_drift_report(
            stamp,
            window_days=window_days,
            baseline_days=baseline_days,
            min_samples=min_samples,
            thresholds=configured,
            regime_map=supplied_map,
            serve_text=False,
        )
    except InsufficientHistory as exc:
        typer.echo(f"error [review drift]: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except RegimeMapError as exc:
        _drift_error(f"--regime-map: {exc}")
    except DriftError as exc:
        _drift_error(str(exc))
    except sqlite3.Error as exc:
        _drift_error(str(exc))

    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"status={payload['status']} as_of={payload['as_of']} digest={payload['digest']}"
    )
    typer.echo(f"alerts={len(payload['alerts'])}")
    for alert in payload["alerts"]:
        slice_info = alert["slice"]
        typer.echo(
            f"- slice={slice_info['kind']}:{slice_info['label']} metric={alert['metric']} "
            f"baseline={alert['baseline']:.6f} recent={alert['recent']:.6f} "
            f"delta={alert['delta']:.6f} threshold={alert['threshold']:.6f}"
        )


@review_app.command("audit")
def review_audit(
    decision: str = typer.Option(..., "--decision", help="Prediction id"),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Point-in-time timestamp (default: now)"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Emit the audit bundle for one decision at a point in time."""

    from .review.audit import AuditError, build_bundle

    stamp = _as_of_option(as_of) if as_of is not None else datetime.now(timezone.utc)
    try:
        bundle = build_bundle(_open_store(db), decision, as_of=stamp)
    except AuditError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        _emit_json(bundle)
        return
    present = ",".join(
        name
        for name in ("thesis", "forecast", "outcome", "review")
        if bundle.get(name) is not None
    )
    typer.echo(
        f"audit {decision} at {bundle['as_of']} "
        f"digest={bundle['digest']['components'][:12]} "
        f"present={present} evidence={len(bundle['evidence'])}"
    )


@thesis_app.command("list")
def thesis_list(
    status: Optional[str] = typer.Option(
        None, "--status", help="Only theses in this lifecycle status"
    ),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Only theses whose visibility instant and status are as of this instant "
        "(default: now)",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List recorded theses, newest first."""

    from .memory.models import ThesisStatus

    allowed = {member.value for member in ThesisStatus}
    if status is not None and status not in allowed:
        raise typer.BadParameter(
            f"--status must be one of {sorted(allowed)}", param_hint="--status"
        )
    stamp = _as_of_option(as_of) if as_of is not None else datetime.now(timezone.utc)
    service = _service(db)
    # Same reason as `forecast list`: the CLI reads everything, not one page.
    visible = [
        thesis.model_dump(mode="json")
        for thesis in service.store.list_theses()
        if thesis.as_of <= stamp
    ]
    # The row's `status` column is the lifecycle head at *now*; answering with it
    # here would leak a later transition into a query about the past. Ask the
    # lifecycle log for the status visible at the cut, the same value
    # `janus thesis status --as-of` reports.
    try:
        for row in visible:
            row["status"] = service.thesis_status(row["id"], stamp)["status"]
    except LifecycleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if status is not None:
        visible = [row for row in visible if row["status"] == status]
    visible.sort(key=lambda row: (_as_of_option(row["as_of"]), row["id"]), reverse=True)
    if as_json:
        _emit_json(visible)
        return
    if not visible:
        typer.echo("no theses")
        return
    for row in visible:
        typer.echo(
            f"{row['as_of']} {row['id']} {row['status']} {row['entity_id']} "
            f"{row['horizon']} {row['statement']}"
        )


@thesis_app.command("transition")
def thesis_transition(
    thesis_id: str = typer.Argument(..., help="Thesis id"),
    status: str = typer.Option(..., "--status", help="New status"),
    reason: str = typer.Option(..., "--reason", help="Why the status changed"),
    evidence: Optional[list[str]] = typer.Option(
        None, "--evidence", help="Observation id (repeatable)"
    ),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    transition_id: Optional[str] = typer.Option(
        None, "--transition-id", help="Explicit transition id"
    ),
    expected_digest: Optional[str] = typer.Option(
        None, "--expected-digest", help="Current chain head, when appending"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Append a cited, reversible thesis status transition."""

    stamp = _as_of_option(as_of)
    if not evidence:
        # A plain stderr line, not a ``typer.BadParameter``: Typer renders that
        # through rich, which wraps the sentence inside a box at the console
        # width, so the message a caller (and a test) reads is not stable.
        typer.echo("at least one --evidence observation id is required", err=True)
        raise typer.Exit(code=2)
    try:
        payload = _service(db).thesis_transition(
            thesis_id,
            status=status,
            reason=reason,
            evidence=evidence,
            as_of=stamp,
            transition_id=transition_id,
            expected_digest=expected_digest,
        )
    except LifecycleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"{payload['thesis_id']} status={payload['status']} "
        f"since={payload['since']} transitions={len(payload['history'])} "
        f"head={payload['next_expected_digest']}"
    )


@thesis_app.command("status")
def thesis_status(
    thesis_id: str = typer.Argument(..., help="Thesis id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the lifecycle status visible at a point in time."""

    stamp = _as_of_option(as_of)
    try:
        payload = _service(db).thesis_status(thesis_id, stamp)
    except LifecycleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"{payload['thesis_id']} status={payload['status']} "
        f"since={payload['since']} transitions={len(payload['history'])}"
    )
    for item in payload["history"]:
        typer.echo(
            f"- {item['as_of']} {item['from_status']}->{item['status']} "
            f"{item['transition_id']} {item['reason']}"
        )


@thesis_app.command("verify")
def thesis_verify(
    thesis_id: str = typer.Argument(..., help="Thesis id"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Recompute a lifecycle chain and its evidence against the store."""

    try:
        payload = _service(db).thesis_verify(thesis_id)
    except LifecycleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(
            f"{payload['thesis_id']} ok={payload['ok']} "
            f"status={payload['status']} transitions={payload['transitions']}"
        )
        for error in payload["errors"]:
            typer.echo(f"- {error}")
    if not payload["ok"]:
        raise typer.Exit(code=1)


@app.command()
def conformal(
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    alpha: float = typer.Option(
        0.1, "--alpha", help="Miscoverage rate; coverage level is 1 - alpha"
    ),
    min_calibration: int = typer.Option(
        20, "--min-calibration", help="Minimum calibration samples"
    ),
    min_evaluation: int = typer.Option(
        10, "--min-evaluation", help="Minimum held-out evaluation samples"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Split-conformal direction sets and intervals from settled forecasts."""

    stamp = _as_of_option(as_of)
    if not 0.0 < alpha < 1.0:
        raise typer.BadParameter("--alpha must be strictly between 0 and 1")
    if min_calibration < 1 or min_evaluation < 1:
        raise typer.BadParameter(
            "--min-calibration and --min-evaluation must be positive"
        )

    payload = _service(db).conformal_report(
        stamp,
        alpha=alpha,
        min_calibration=min_calibration,
        min_evaluation=min_evaluation,
    )
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(
            f"conformal as_of={payload['as_of']} alpha={payload['alpha']:.2f} "
            f"status={payload['status']} eligible={payload['eligible_settled']}"
        )
        for key, label in (("direction", "direction"), ("intervals", "intervals")):
            section = payload[key]
            if section["status"] != "ok":
                typer.echo(
                    f"{label}: insufficient_data "
                    f"samples={section['samples']} need={section['required']} "
                    f"skipped={section['skipped']}"
                )
                continue
            evaluation = section["evaluation"]
            calibration = section["calibration"]
            width = (
                f" half_width={calibration['half_width']:.4f}"
                if "half_width" in calibration
                else ""
            )
            typer.echo(
                f"{label}: calibration={calibration['n']} "
                f"evaluation={evaluation['n']} "
                f"coverage={evaluation['coverage']:.4f} "
                f"alpha={calibration['alpha']:.2f}{width}"
            )
    if payload["status"] == "insufficient_data":
        raise typer.Exit(code=1)


@calibration_app.callback(invoke_without_command=True)
def calibration(
    ctx: typer.Context,
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Point-in-time timestamp"),
    half_life_days: float = typer.Option(
        90.0, "--half-life-days", help="Weight halves every N days"
    ),
    min_effective: float = typer.Option(
        10.0, "--min-effective", help="Minimum effective sample size"
    ),
    drift_window_days: float = typer.Option(
        180.0, "--drift-window-days", help="Recent cohort window in days"
    ),
    drift_threshold: float = typer.Option(
        0.05, "--drift-threshold", help="Brier delta that raises the alarm"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Decay-weighted recalibration and a recent-vs-reference drift alarm.

    Also serves as the parent for `janus calibration recalibrate`; without a
    subcommand it behaves exactly like the old flat command.
    """

    if ctx.invoked_subcommand is not None:
        return
    if as_of is None:
        raise typer.BadParameter("--as-of is required")
    stamp = _as_of_option(as_of)
    if half_life_days <= 0.0:
        raise typer.BadParameter("--half-life-days must be positive")
    if min_effective <= 0.0:
        raise typer.BadParameter("--min-effective must be positive")
    if drift_window_days <= 0.0:
        raise typer.BadParameter("--drift-window-days must be positive")
    if drift_threshold < 0.0:
        raise typer.BadParameter("--drift-threshold must be non-negative")

    payload = _service(db).online_calibration_report(
        stamp,
        half_life_days=half_life_days,
        min_effective=min_effective,
        drift_window_days=drift_window_days,
        drift_threshold=drift_threshold,
    )
    if as_json:
        _emit_json(payload)
    else:
        drift = payload["drift"]
        alarm = "ALARM" if drift["alarm"] else "ok"
        typer.echo(
            f"calibration as_of={payload['as_of']} "
            f"half_life={payload['half_life_days']:g}d "
            f"samples={payload['samples']} skipped={payload['skipped']} "
            f"excluded_after_as_of={payload['excluded_after_as_of']}"
        )
        pooled = payload["pooled"]
        if pooled is None:
            typer.echo("pooled: insufficient_data")
        else:
            typer.echo(
                f"pooled: effective={pooled['effective_samples']:.2f} "
                f"a={pooled['a']:.4f} b={pooled['b']:.4f} "
                f"weighted_brier={pooled['weighted_brier_before']:.4f}"
                f"->{pooled['weighted_brier_after']:.4f}"
            )
        regimes = payload["by_regime"]
        for regime in regimes:
            section = regimes[regime]
            if section["status"] != "ok":
                typer.echo(
                    f"regime {regime}: insufficient_data "
                    f"samples={section['samples']} "
                    f"effective={section['effective_samples']:.2f}"
                )
                continue
            fitted = section["calibration"]
            typer.echo(
                f"regime {regime}: effective={section['effective_samples']:.2f} "
                f"a={fitted['a']:.4f} b={fitted['b']:.4f}"
            )
        delta = drift["delta"]
        delta_text = "n/a" if delta is None else f"{delta:.4f}"
        typer.echo(
            f"drift: status={drift['status']} recent={drift['recent_samples']} "
            f"reference={drift['reference_samples']} delta={delta_text} "
            f"threshold={drift['threshold']:.2f} alarm={alarm}"
        )
    if payload["status"] != "ok":
        raise typer.Exit(code=1)


@calibration_app.command("recalibrate")
def calibration_recalibrate(
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    window_days: int = typer.Option(
        180, "--window-days", help="Sample window in days ending at --as-of"
    ),
    min_samples: int = typer.Option(
        20, "--min-samples", help="Minimum settled samples in the window"
    ),
    half_life_days: str = typer.Option(
        "90.0", "--half-life-days", help="Weight halves every N days"
    ),
    min_effective: str = typer.Option(
        "10.0", "--min-effective", help="Minimum effective sample size"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Pin one calibrator version from the settled window at --as-of.

    The version rows are append-only and keyed by a digest over the window and
    its evidence: re-running the same inputs adds nothing, and a changed window
    adds a new version instead of mutating the old one.
    """

    from .forecast.recalibration import (
        MAX_WINDOW_DAYS,
        InsufficientRecalibration,
        RecalibrationError,
    )

    def _knob_error(message: str) -> None:
        """Refuse a misconfigured knob with exit 2 and a stable typed message.

        The message is written here rather than through ``BadParameter`` so the
        option name is always echoed, independent of the Typer/Click version
        that renders the error panel.
        """

        typer.echo(f"error [calibration]: {message}", err=True)
        raise typer.Exit(code=2)

    def _positive_float(flag: str, raw: str) -> float:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            _knob_error(f"{flag} must be a number")
        if not math.isfinite(value) or value <= 0.0:
            _knob_error(f"{flag} must be finite and positive")
        return value

    stamp = _as_of_option(as_of)
    if window_days < 1:
        _knob_error("--window-days must be positive")
    if window_days > MAX_WINDOW_DAYS:
        _knob_error(f"--window-days must be at most {MAX_WINDOW_DAYS}")
    if min_samples < 1:
        _knob_error("--min-samples must be positive")
    half_life = _positive_float("--half-life-days", half_life_days)
    effective = _positive_float("--min-effective", min_effective)

    try:
        payload = _service(db).recalibrate(
            stamp,
            window_days=window_days,
            min_samples=min_samples,
            half_life_days=half_life,
            min_effective=effective,
        )
    except InsufficientRecalibration as exc:
        typer.echo(f"recalibration: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except RecalibrationError as exc:
        typer.echo(f"recalibration: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except sqlite3.Error as exc:
        typer.echo(f"error [calibration]: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if as_json:
        _emit_json(payload)
    else:
        calibrator = payload["calibrator"]
        typer.echo(
            f"recalibration as_of={payload['as_of']} "
            f"window_start={payload['window_start']} "
            f"window_days={payload['window_days']} "
            f"samples={payload['samples']} "
            f"effective={payload['effective_samples']:.2f} "
            f"a={calibrator['a']:.4f} b={calibrator['b']:.4f} "
            f"digest={payload['digest']} status={payload['status']}"
        )


@app.command()
def report(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    out: Optional[Path] = typer.Option(None, "--out", help="Write Markdown to a file"),
    limit: int = typer.Option(50, "--limit", help="Maximum evidence rows"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Build a deterministic as-of research report."""

    stamp = _stamp_option(as_of)
    if limit < 1 or limit > 10000:
        raise typer.BadParameter("limit must be between 1 and 10000")
    try:
        result = build_research_report(_open_store(db), entity, stamp, limit=limit)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        typer.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True, default=str))
        return
    markdown = result.to_markdown()
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
        typer.echo(f"wrote {out}")
    else:
        typer.echo(markdown, nl=False)


@app.command()
def quality(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    limit: Optional[int] = typer.Option(
        500, "--limit", help="Newest observations to inspect (1-5000)"
    ),
    max_age_days: int = typer.Option(7, "--max-age-days", help="Staleness threshold in days"),
    all_rows: bool = typer.Option(
        False, "--all", help="Inspect every observation published at or before as-of"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Run duplicate/provenance/price/staleness checks over an as-of view."""

    stamp = _stamp_option(as_of)
    from .mcp.service import JanusService

    try:
        payload = JanusService(_open_store(db)).quality_report(
            entity,
            stamp,
            limit=None if all_rows else limit,
            max_age_days=max_age_days,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return
    window = payload["window"]
    typer.echo(
        f"{entity} as_of={payload['as_of']} checked={payload['checked']} "
        f"errors={len(payload['errors'])} warnings={len(payload['warnings'])} "
        f"truncated={payload['truncated']} "
        f"window={window['from']}..{window['to']}"
    )
    for issue in payload["errors"] + payload["warnings"]:
        typer.echo(f"- {issue['severity']}: {issue['code']} {issue['message']}")


@app.command()
def liquidity(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    window: int = typer.Option(20, "--window", help="ADV window in trading days"),
    participation: Optional[str] = typer.Option(
        None,
        "--participation",
        help="Comma-separated participation rates, e.g. 0.01,0.05,0.10",
    ),
    source: Optional[str] = typer.Option(
        None, "--source", help="Only use price observations from this source"
    ),
    max_staleness_days: int = typer.Option(
        5, "--max-staleness-days", help="Reject a newest bar older than this"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Compute as-of ADV, spread proxies, impact and position capacity."""

    stamp = _as_of_option(as_of)
    rates: Optional[list[float]] = None
    if participation is not None:
        try:
            rates = [float(item) for item in participation.split(",") if item.strip()]
        except ValueError as exc:
            raise typer.BadParameter(
                "--participation must be comma-separated numbers"
            ) from exc
        if not rates:
            raise typer.BadParameter("--participation cannot be empty")

    from .mcp.service import JanusService

    try:
        payload = JanusService(_open_store(db)).liquidity_profile(
            entity,
            stamp,
            window=window,
            participation_rates=rates,
            source=source,
            max_staleness_days=max_staleness_days,
        )
    except ValueError as exc:
        typer.echo(f"liquidity: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return
    typer.echo(
        f"{entity} as_of={payload['as_of']} adv=${payload['adv_usd']:,.0f} "
        f"latest=${payload['latest_dollar_volume_usd']:,.0f} "
        f"turnover={payload['turnover_ratio']:.2f}x "
        f"spread_hl={payload['spread_high_low']:.4f} "
        f"spread_roll={payload['spread_roll']:.4f} "
        f"vol_daily={payload['volatility_daily']:.4f}"
    )
    for band in payload["capacity_bands"]:
        typer.echo(
            f"- {band['participation_rate']:.1%} of ADV -> "
            f"${band['max_notional_usd']:,.0f}, "
            f"impact {band['impact_bps']:.2f} bps"
        )
    typer.echo(
        f"provenance: {payload['observations']} bars "
        f"({payload['first_published_at']}..{payload['last_published_at']}) "
        f"from {', '.join(payload['sources']) or '-'}"
    )


def _load_execution_orders(path: Path) -> list[ExecutionOrder]:
    """Read the orders file for ``janus exec simulate``, naming the file on error."""

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"--orders: file not found: {path}") from exc
    except OSError as exc:
        raise typer.BadParameter(f"--orders: cannot read {path}: {exc}") from exc

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(
            f"--orders: {path} is not valid JSON: {exc.msg} at line {exc.lineno}"
        ) from exc

    if not isinstance(payload, list):
        raise typer.BadParameter(f"--orders: {path} must contain a JSON array of orders")

    parsed: list[ExecutionOrder] = []
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise typer.BadParameter(f"--orders: {path} order {index} must be an object")
        missing = [
            key for key in ("entity_id", "side", "notional_usd") if key not in item
        ]
        if missing:
            raise typer.BadParameter(
                f"--orders: {path} order {index} is missing {', '.join(missing)}"
            )
        try:
            parsed.append(
                ExecutionOrder(
                    entity_id=item["entity_id"],
                    side=item["side"],
                    notional_usd=item["notional_usd"],
                )
            )
        except ExecutionInputError as exc:
            raise typer.BadParameter(f"--orders: {path} order {index}: {exc}") from exc
    return parsed


@exec_app.command("simulate")
def exec_simulate(
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    orders: Path = typer.Option(
        ..., "--orders", help="JSON file: [{entity_id, side, notional_usd}]"
    ),
    holding_days: int = typer.Option(
        ..., "--holding-days", help="Holding period in days for the borrow assumption"
    ),
    participation: float = typer.Option(
        0.10, "--participation", help="Participation cap as a fraction of ADV, in (0, 1]"
    ),
    borrow_bps_annual: Optional[float] = typer.Option(
        None,
        "--borrow-bps-annual",
        help="Annual borrow bps; omitted records an explicit 0.0 assumption",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Simulate fills, unfilled notional and costs for a batch of orders."""

    stamp = _stamp_option(as_of)
    try:
        config = ExecutionConfig(
            participation_rate=participation,
            borrow_bps_annual=borrow_bps_annual,
            holding_days=holding_days,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    batch = _load_execution_orders(orders)

    from .mcp.service import JanusService

    service = JanusService(_open_store(db))
    rates = tuple(sorted({0.01, 0.05, 0.10, config.participation_rate}))
    profiles: dict[str, EntityLiquidity] = {}
    try:
        for entity_id in sorted({order.entity_id for order in batch}):
            payload = service.liquidity_profile(
                entity_id, stamp, participation_rates=list(rates)
            )
            profiles[entity_id] = EntityLiquidity(
                as_of=stamp,
                adv_usd=payload["adv_usd"],
                spread_roll=payload["spread_roll"],
                capacity_bands=tuple(
                    CapacityBand(
                        participation_rate=band["participation_rate"],
                        max_notional_usd=band["max_notional_usd"],
                        impact_bps=band["impact_bps"],
                    )
                    for band in payload["capacity_bands"]
                ),
            )
        report = simulate_execution(batch, profiles, stamp, config)
    except ValueError as exc:
        typer.echo(f"exec: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2, sort_keys=True, default=str))
        return
    for row in report.rows:
        typer.echo(
            f"{row.entity_id} {row.side} filled=${row.filled_notional_usd:,.2f} "
            f"unfilled=${row.unfilled_notional_usd:,.2f} "
            f"participation={row.participation:.2%} "
            f"cost=${row.total_cost_usd:,.2f}"
            f"{' truncated' if row.truncated else ''}"
            f"{' band-capped' if row.band_capped else ''}"
        )
    typer.echo(
        f"no-cost filled=${report.no_cost.filled_notional_usd:,.2f}; "
        f"costed filled=${report.costed.filled_notional_usd:,.2f} "
        f"cost=${report.costed.total_cost_usd:,.2f} "
        f"net=${report.net_filled_notional_usd:,.2f}"
    )
    for line in report.assumptions:
        typer.echo(f"assumption: {line}")


@app.command()
def provenance(
    observation_id: str = typer.Argument(..., help="Observation id"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Refuse evidence published after this instant",
        callback=_as_of_callback,
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Resolve an observation id to its citation and source span.

    ``--as-of`` refuses evidence the world could not have cited at that
    instant: an observation published after the cut is not a citation yet
    (#524). ``<=`` is visible, the same rule the audit prefix uses.
    """

    stamp = _as_of_option(as_of) if as_of else None
    load_settings()
    tracer = ProvenanceTracer(_open_store(db))
    try:
        traced = tracer.require(observation_id, as_of=stamp)
    except ProvenanceError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(traced.to_dict(), indent=2, sort_keys=True, default=str))
    else:
        typer.echo(traced.citation)


@app.command()
def counterfactual(
    prediction_id: str = typer.Argument(..., help="Prediction id to replay"),
    remove: Optional[list[str]] = typer.Option(
        None, "--remove", help="Evidence observation id to exclude (repeatable)"
    ),
    persona: Optional[str] = typer.Option(None, "--persona", help="Counterfactual persona id"),
    overrides: Optional[str] = typer.Option(
        None, "--overrides", help="JSON feature overrides, e.g. '{\"rsi_14\": 30}'"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Replay a decision with swapped evidence or persona."""

    from .review.counterfactual import CounterfactualReplay

    parsed = _parse_number_map(overrides, "overrides") if overrides else {}
    store = _open_store(db)
    try:
        report = CounterfactualReplay(store).replay(
            prediction_id,
            remove_evidence=remove or [],
            persona_id=persona,
            feature_overrides=parsed,
        )
    except KeyError as exc:
        raise typer.BadParameter(str(exc)) from exc
    payload = report.to_dict()
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return
    typer.echo(f"{payload['prediction_id']} as_of={payload['as_of']} delta={payload['delta']:+.3f}")
    typer.echo(
        f"original: {payload['original']['probability']:.3f} ({payload['original']['reasoning']})"
    )
    typer.echo(
        f"counterfactual: {payload['counterfactual']['probability']:.3f} "
        f"({payload['counterfactual']['reasoning']})"
    )
    typer.echo(payload["explanation"])


@persona_app.command("list")
def persona_list(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List stored personas and their weights."""

    store = _open_store(db)
    personas = [
        {
            "id": persona.id,
            "name": persona.name,
            "version": persona.version,
            "weights": persona.weights,
        }
        for persona in store.list_personas()
    ]
    if as_json:
        typer.echo(json.dumps(personas, indent=2, sort_keys=True))
    elif not personas:
        typer.echo("no personas")
    else:
        for persona in personas:
            typer.echo(f"{persona['id']} {persona['name']} ({persona['version']})")


@persona_app.command("tournament")
def persona_tournament(
    scenarios: Path = typer.Argument(..., help="Tournament scenario JSON"),
    seed: int = typer.Option(7, "--seed", help="Bootstrap seed"),
    bootstrap: int = typer.Option(1000, "--bootstrap", help="Bootstrap resamples"),
    confidence: float = typer.Option(0.95, "--confidence", help="Interval confidence"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Compare every stored persona on the same fixed scenario set."""

    from .persona.tournament import PersonaTournament

    store = _open_store(db)
    try:
        report = PersonaTournament.load(scenarios).run(
            store.list_personas(),
            seed=seed,
            bootstrap=bootstrap,
            confidence=confidence,
        )
    except (KeyError, ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    payload = report.to_dict()
    if as_json:
        try:
            typer.echo(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        return
    typer.echo(
        f"{payload['n_scenarios']} scenarios, {len(payload['personas'])} personas, "
        f"seed={payload['seed']}, bootstrap={payload['bootstrap']}"
    )
    for result in payload["personas"]:
        drawdown = f"{result['max_drawdown']:.3f}" if result["max_drawdown"] is not None else "-"
        typer.echo(
            f"{result['name']}: brier={result['brier']:.3f} "
            f"[{result['brier_ci'][0]:.3f}, {result['brier_ci'][1]:.3f}] "
            f"hit={result['hit_rate']:.3f} drawdown={drawdown}"
        )


@persona_app.command("replay")
def persona_replay(
    scenarios: Path = typer.Option(..., "--scenarios", help="Tournament scenario JSON"),
    persona: str = typer.Option(..., "--persona", help="Stored persona id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time split cut"),
    holdout_fraction: float = typer.Option(
        0.25, "--holdout-fraction", help="Minimum share the holdout must carry"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """One held-out fidelity row for one stored persona.

    Reads the scenarios from the named file, cuts them at ``--as-of``, and
    scores the train side with the existing fitness function. The holdout is
    only counted, never scored here, so a later resolution cannot move the
    number this row reports. The store is only read, never created: a missing
    ``--db`` path is refused rather than turned into an empty database.
    """

    from .persona.evolution import EvolutionError, fitness, split_windows
    from .persona.lineage import persona_digest
    from .persona.tournament import TournamentScenario

    try:
        stamp = _as_of_option(as_of)
    except typer.BadParameter as exc:
        typer.echo(f"error: window_invalid: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    store = _open_existing_store(db)
    try:
        candidate = store.get_persona(persona)
        if candidate is None:
            raise EvolutionError("window_invalid", f"unknown persona {persona!r}")
        payload = json.loads(scenarios.read_text(encoding="utf-8"))
        rows = [TournamentScenario.from_dict(row) for row in payload["scenarios"]]
        train, holdout = split_windows(rows, stamp, holdout_fraction)
        report = fitness(rows, candidate, stamp)
    except EvolutionError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        typer.echo(f"error: window_invalid: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    digest = hashlib.sha256(
        json.dumps(
            {"fitness": report, "persona_digest": persona_digest(candidate)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    row = {
        "persona_id": report["persona_id"],
        "as_of": stamp.isoformat(),
        "n": report["n"],
        "brier": report["brier"],
        "log_loss": report["log_loss"],
        "score": report["score"],
        "holdout_n": len(holdout),
        "train_n": len(train),
        "digest": digest,
    }
    if as_json:
        typer.echo(json.dumps(row, sort_keys=True, separators=(",", ":")))
        return
    typer.echo(
        f"persona_id={row['persona_id']} as_of={row['as_of']} n={row['n']} "
        f"brier={row['brier']:.6f} log_loss={row['log_loss']:.6f} "
        f"score={row['score']:.6f} holdout_n={row['holdout_n']} "
        f"train_n={row['train_n']} digest={row['digest']}"
    )


@persona_app.command("evolve")
def persona_evolve(
    scenarios: Path = typer.Argument(..., help="Tournament scenario JSON"),
    incumbent: str = typer.Option(..., "--incumbent", help="Stored persona id"),
    candidate: Optional[Path] = typer.Option(
        None, "--candidate", help="Candidate persona JSON with a fixed created_at"
    ),
    fitness_cut: str = typer.Option(
        ..., "--fitness-cut", help="End of the fitting window (exclusive)"
    ),
    as_of: str = typer.Option(..., "--as-of", help="End of the holdout window"),
    seed: int = typer.Option(7, "--seed", help="Echoed in the artifact; nothing samples"),
    proposer: str = typer.Option(
        "fixture", "--proposer", help="fixture (--candidate) or agentdescent"
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Write the promoted version to the store"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score a candidate on a held-out window and version a strict winner.

    The fitting window ends at ``--fitness-cut``; the gate scores only rows
    resolved in ``(--fitness-cut, --as-of]``. Without ``--apply`` this is a
    dry run: the report is printed and nothing is written. A
    ``no_promotion`` verdict writes nothing even with ``--apply``.
    """

    from .memory.models import Persona
    from .persona.evolution import (
        EvolutionError,
        agentdescent_artifact,
        agentdescent_propose,
        agentdescent_reward,
        agentdescent_run,
        agentdescent_tasks,
        candidate_from_agentdescent,
        evolve,
        promote,
        require_agentdescent,
    )
    from .persona.tournament import PersonaTournament

    cut = _stamp_option(fitness_cut, "--fitness-cut")
    end = _as_of_option(as_of)
    if proposer not in {"fixture", "agentdescent"}:
        raise typer.BadParameter("--proposer must be fixture or agentdescent")

    store = _open_store(db)
    incumbent_persona = store.get_persona(incumbent)
    if incumbent_persona is None:
        typer.echo(
            f"error [window_invalid]: unknown persona {incumbent!r}", err=True
        )
        raise typer.Exit(code=2)

    agentdescent_module: Any = None
    candidate_persona: Optional[Persona] = None
    if proposer == "agentdescent":
        try:
            agentdescent_module = require_agentdescent()
        except EvolutionError as exc:
            typer.echo(f"error [{exc.code}]: {exc.detail}", err=True)
            raise typer.Exit(code=1) from exc
        if candidate is not None:
            raise typer.BadParameter(
                "--candidate cannot be used with --proposer agentdescent"
            )
    else:
        if candidate is None:
            raise typer.BadParameter(
                "--candidate is required with --proposer fixture"
            )
        try:
            candidate_persona = Persona.model_validate_json(
                candidate.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(f"--candidate: {exc}") from exc

    try:
        loaded = PersonaTournament.load(scenarios)
        if proposer == "agentdescent":
            tasks = agentdescent_tasks(loaded.scenarios, fitness_cut=cut)
            result = agentdescent_module.evolve(
                tasks,
                agentdescent_reward,
                run=agentdescent_run,
                propose=agentdescent_propose,
                strategy=agentdescent_module.SingleSlot(
                    key="profile",
                    initial_value=agentdescent_artifact(
                        incumbent_persona.profile
                    ),
                ),
                rounds=3,
                n_workers=1,
                max_concurrency=1,
                seed=seed,
                verbose=False,
            )
            candidate_persona = candidate_from_agentdescent(
                result, incumbent_persona, as_of=end
            )
        if candidate_persona is None:
            raise typer.BadParameter("a candidate persona is required")
        report = evolve(
            incumbent_persona,
            candidate_persona,
            loaded.scenarios,
            seed,
            fitness_cut=cut,
            as_of=end,
        )
        written = (
            promote(store, incumbent_persona, candidate_persona, report)
            if apply and report.decision == "promote"
            else None
        )
    except EvolutionError as exc:
        typer.echo(f"error [{exc.code}]: {exc.detail}", err=True)
        raise typer.Exit(code=1 if exc.code == "promotion_conflict" else 2) from exc
    except (KeyError, ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    payload = report.to_dict()
    if as_json:
        # The artifact stays byte-identical across runs; the one non-deterministic
        # fact (whether this run created the row) is text-mode only.
        typer.echo(report.to_json())
        return
    typer.echo(
        f"decision={payload['decision']} winner={payload['winner']} "
        f"incumbent={payload['incumbent_id']} candidate={payload['candidate_id']} "
        f"delta={payload['heldout_delta']:.6f} seed={payload['seed']} "
        f"train_n={payload['train_n']} holdout_n={payload['holdout_n']} "
        f"ignored_n={payload['ignored_n']} "
        f"persona_digest={payload['persona_digest']} "
        f"versioned_id={payload['versioned_id']} "
        f"artifact_digest={payload['artifact_digest']}"
    )
    if written is not None:
        state = "created" if written["created"] else "already present"
        typer.echo(
            f"store: {written['id']} {written['version']} ({state})"
        )


@transcript_app.command("import")
def transcript_import(
    source: Path = typer.Argument(..., help="Transcript JSON file"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    document: Optional[str] = typer.Option(
        None, "--document", help="Original document to store in the blob store"
    ),
    blob_root: Optional[str] = typer.Option(
        None, "--blob-root", help="Blob store root (default: JANUS_HOME/blobs)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Import one point-in-time earnings-call transcript."""

    try:
        root: Optional[Path] = None
        if blob_root is not None:
            if not blob_root.strip():
                raise TranscriptDocumentError(
                    "--blob-root must be a non-empty directory path"
                )
            root = Path(blob_root)
        document_hash: Optional[str] = None
        document_bytes: Optional[bytes] = None
        if document is not None:
            if not document.strip():
                raise TranscriptDocumentError(
                    "--document must be a non-empty file path"
                )
            document_path = Path(document)
            if document_path.is_dir():
                raise TranscriptDocumentError(
                    f"--document must be a file, not a directory: {document_path}"
                )
            try:
                data = document_path.read_bytes()
            except OSError as exc:
                raise TranscriptDocumentError(
                    f"--document could not be read: {document_path}: {exc}"
                ) from exc
            if not data:
                raise TranscriptDocumentError(
                    f"--document is empty: {document_path}"
                )
            document_bytes = data
            document_hash = hashlib.sha256(data).hexdigest()
        payload = json.loads(source.read_text(encoding="utf-8"))
        call = parse_transcript(payload, blob_hash=document_hash)
        store = TranscriptStore(_open_store(db))
        if document_bytes is not None:
            try:
                existing = store.get_call(call.id)
            except KeyError:
                existing = None
            if existing is not None and existing.blob_hash != call.blob_hash:
                raise TranscriptConflictError(
                    call.id, existing.blob_hash, call.blob_hash
                )
            blob_path = root if root is not None else _blob_root(None)
            try:
                blob_store = LocalBlobStore(blob_path)
            except OSError as exc:
                raise TranscriptDocumentError(
                    f"--blob-root is not a usable directory: {exc}"
                ) from exc
            try:
                blob_store.put(document_bytes)
            except OSError as exc:
                raise TranscriptDocumentError(
                    f"--blob-root could not store the document: {exc}"
                ) from exc
        call = store.import_call(payload, blob_hash=document_hash)
    except (TranscriptDocumentError, TranscriptConflictError) as exc:
        typer.echo(f"error [transcript]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except (json.JSONDecodeError, TranscriptError) as exc:
        typer.echo(f"error [transcript]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(call.to_dict())
    else:
        typer.echo(
            f"imported {call.id[:12]} entity={call.entity_id} "
            f"turns={len(call.turns)} published={call.published_at.isoformat()}"
        )


@transcript_app.command("turns")
def transcript_turns(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    mode: str = typer.Option(
        "published", "--mode", help="published (what the world could know) or observed"
    ),
    speaker: Optional[str] = typer.Option(None, "--speaker", help="Speaker filter"),
    section: Optional[str] = typer.Option(None, "--section", help="Section filter"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Return transcript turns for a point in time, by published or observed clock."""

    stamp = _as_of_option(as_of)
    try:
        rows = TranscriptStore(_open_store(db)).turns(
            entity, as_of=stamp, mode=mode, speaker=speaker, section=section
        )
    except TranscriptNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json([row.to_dict() for row in rows])
    else:
        for row in rows:
            typer.echo(f"{row.ordinal} {row.speaker} [{row.section}] {row.text[:80]}")


@transcript_app.command("prune")
def transcript_prune(
    before: str = typer.Option(..., "--before", help="Cut timestamp (both clocks)"),
    entity: Optional[str] = typer.Option(None, "--entity", help="Only prune this entity"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report counts without writing"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Prune calls whose published_at and observed_at are both before --before."""

    cut = _stamp_option(before, "--before")
    if entity is not None and not entity.strip():
        raise typer.BadParameter("--entity must be a non-empty id")
    try:
        result = TranscriptStore(_open_store(db)).prune(
            before=cut, entity_id=entity, dry_run=dry_run
        )
    except TranscriptError as exc:
        typer.echo(f"error [transcript]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(result)
    elif result["dry_run"]:
        typer.echo(
            f"dry-run: would prune transcripts={result['transcripts']} "
            f"turns={result['turns']} (nothing written)"
        )
    else:
        typer.echo(f"pruned transcripts={result['transcripts']} turns={result['turns']}")


@app.command()
def migrate(
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show pending migrations only"),
) -> None:
    """Apply pending schema migrations."""

    settings = load_settings()
    path = db or settings.database
    connection = sqlite3.connect(path)
    try:
        applied = apply_migrations(connection, dry_run=dry_run)
        version = current_version(connection)
    finally:
        connection.close()
    action = "would apply" if dry_run else "applied"
    typer.echo(f"{action}: {applied or 'none'}; current version: {version}")


@model_app.command("list")
def model_list(
    as_of: Optional[str] = typer.Option(
        None,
        "--as-of",
        help="Point-in-time timestamp (default: now)",
        callback=_as_of_callback,
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List stored model artifacts, oldest first, optionally at a cut.

    ``--as-of`` keeps the artifacts that already existed at that instant, so a
    rerun can name the models it could have used. The JSON payload stays a bare
    array — the cut is an input, not a field (#522).
    """

    stamp = _as_of_option(as_of) if as_of else None
    # No flag keeps today's full list (#522 AC6); the echo is the read clock.
    echoed = stamp if stamp is not None else datetime.now(timezone.utc)
    artifacts, skipped = ModelRegistry().list_with_skipped(as_of=stamp)
    if as_json:
        typer.echo(
            json.dumps(
                [_artifact_summary(artifact) for artifact in artifacts],
                indent=2,
                sort_keys=True,
            )
        )
        if skipped:
            # A short list must never look complete to a script. The readable
            # artifacts are still printed; the exit code says the payload is
            # partial, and the paths are named on stderr.
            for path in skipped:
                typer.echo(f"artifact corrupt: {path}", err=True)
            raise typer.Exit(code=1)
        return
    for artifact in artifacts:
        typer.echo(
            f"{artifact.artifact_id[:12]}  {artifact.version}  "
            f"{artifact.created_at}  {artifact.features_hash[:12]}"
        )
    typer.echo(f"as_of={_utc_stamp(echoed)}")
    # Text mode is a human view, not a script contract: the list stays readable
    # and the exit code stays 0, but a skipped artifact is still named on
    # stderr. Dropping it here is exactly the silence this card set out to fix.
    for path in skipped:
        typer.echo(f"artifact corrupt: {path}", err=True)


@model_app.command("show")
def model_show(
    ref: str = typer.Argument(..., help="Artifact id, unique id prefix, or exact version"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show one stored model artifact."""

    try:
        artifact = ModelRegistry().load(ref)
    except ArtifactNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except ArtifactCorruptError as exc:
        typer.echo(f"artifact corrupt: {exc.path}", err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(artifact.to_dict(), indent=2, sort_keys=True))
        return
    typer.echo(f"artifact:      {artifact.artifact_id}")
    typer.echo(f"model:         {artifact.card['name']} {artifact.version}")
    typer.echo(f"created_at:    {artifact.created_at}")
    typer.echo(f"features:      {json.dumps(artifact.features, sort_keys=True)}")
    typer.echo(f"features_hash: {artifact.features_hash}")
    typer.echo(f"data_snapshot: {artifact.data_snapshot or '-'}")
    typer.echo(f"code_version:  {artifact.code_version}")
    typer.echo(f"card:          {json.dumps(artifact.card, sort_keys=True)}")


def _artifact_summary(artifact: ModelArtifact) -> dict[str, object]:
    return {
        "artifact_id": artifact.artifact_id,
        "version": artifact.version,
        "created_at": artifact.created_at,
        "features_hash": artifact.features_hash,
        "model": {
            "name": artifact.card["name"],
            "version": artifact.card["version"],
        },
    }


def main() -> None:
    app()


archive_app = typer.Typer(help="Export, import, and verify as-of snapshot archives.")
app.add_typer(archive_app, name="archive")

bundle_app = typer.Typer(help="Build and verify reproducible research artifact bundles.")
app.add_typer(bundle_app, name="bundle")


@bundle_app.command("create")
def bundle_create(
    out: Path = typer.Option(..., "--out", help="Bundle directory"),
    snapshot: Path = typer.Option(..., "--snapshot", help="Verified snapshot directory"),
    as_of: str = typer.Option(..., "--as-of", help="Bundle point-in-time timestamp"),
    code_version: str = typer.Option(..., "--code-version", help="Code version string"),
    model: Path = typer.Option(..., "--model", help="Model artifact JSON"),
    report: Path = typer.Option(..., "--report", help="Report JSON"),
    forecasts: Path = typer.Option(
        ..., "--forecasts", help="JSON list of forecast records"
    ),
    command: Optional[list[str]] = typer.Option(
        None, "--command", help="Reproduction command; repeatable"
    ),
    notes: str = typer.Option("", "--notes", help="Free-form operator notes"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Write a self-contained bundle whose manifest hashes every byte."""

    stamp = _as_of_option(as_of)
    try:
        payload = json.loads(forecasts.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        typer.echo(f"bundle: forecasts not found: {forecasts}", err=True)
        raise typer.Exit(code=1) from exc
    except json.JSONDecodeError as exc:
        typer.echo(f"bundle: forecasts are not valid JSON: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if not isinstance(payload, list):
        typer.echo("bundle: forecasts must be a JSON list", err=True)
        raise typer.Exit(code=1)
    try:
        bundle = create_bundle(
            out,
            as_of=stamp,
            code_version=code_version,
            snapshot_dir=snapshot,
            model_path=model,
            report_path=report,
            forecasts=payload,
            commands=command or (),
            notes=notes,
        )
    except BundleError as exc:
        typer.echo(f"bundle: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    result = bundle.to_dict()
    if as_json:
        _emit_json(result)
        return
    typer.echo(
        f"wrote {bundle.path} bundle={bundle.bundle_id[:16]} "
        f"snapshot={bundle.snapshot_hash[:12]} forecasts={len(bundle.forecasts)} "
        f"files={len(bundle.files)}"
    )


@bundle_app.command("verify")
def bundle_verify(
    path: Path = typer.Argument(..., help="Bundle directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Recompute every hash and check the embedded snapshot."""

    result = verify_bundle(path)
    if as_json:
        _emit_json(result.to_dict())
    elif result.ok:
        typer.echo(f"ok bundle={result.bundle_id[:16]} files={result.files}")
    else:
        for error in result.errors:
            typer.echo(error, err=True)
    if not result.ok:
        raise typer.Exit(code=1)


@archive_app.command("export")
def archive_export(
    out: Path = typer.Option(..., "--out", help="Archive directory"),
    as_of: str = typer.Option(..., "--as-of", help="Snapshot as-of timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    no_parquet: bool = typer.Option(False, "--no-parquet", help="Skip Parquet files"),
    as_json: bool = typer.Option(False, "--json", help="Emit manifest JSON"),
) -> None:
    """Write a hash-manifested as-of snapshot archive."""

    stamp = _stamp_option(as_of)
    settings = load_settings()
    store = _open_store(db)
    try:
        manifest = export_snapshot(
            store,
            out,
            as_of=stamp,
            parquet=not no_parquet,
            settings=settings,
        )
    except LicenseExportDenied as exc:
        typer.echo(f"{exc.code}: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        typer.echo(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        typer.echo(
            f"wrote {out} observations={manifest['counts']['observations']} "
            f"features={manifest['counts']['features']} "
            f"hash={manifest['snapshot_hash'][:12]}"
        )


@archive_app.command("verify")
def archive_verify(
    directory: Path = typer.Argument(..., help="Archive directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
    require_as_of: bool = typer.Option(
        False,
        "--require-as-of",
        help="Fail when the manifest has no as_of (strict point-in-time check)",
    ),
) -> None:
    """Verify an archive's bytes, and name an as_of gap instead of hiding it."""

    result = verify_snapshot(directory, require_as_of=require_as_of)
    if as_json:
        typer.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    elif result.ok:
        if result.as_of_present:
            typer.echo(f"ok snapshot={result.snapshot_hash[:12]} as_of={result.as_of}")
        else:
            typer.echo(
                f"ok snapshot={result.snapshot_hash[:12]} "
                "as_of=missing (byte integrity only)"
            )
    else:
        for error in result.errors:
            typer.echo(error, err=True)
    if not result.ok:
        raise typer.Exit(code=1)


@archive_app.command("import")
def archive_import(
    directory: Path = typer.Argument(..., help="Archive directory"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    skip_verify: bool = typer.Option(False, "--skip-verify", help="Skip manifest checks"),
) -> None:
    """Import a verified archive into a store."""

    load_settings()
    try:
        counts = import_snapshot(_open_store(db), directory, verify=not skip_verify)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"imported observations={counts['observations']} features={counts['features']}")


_CONSENSUS_INPUT_ERRORS = ("mode must be 'published' or 'observed'",)


def _consensus_call(call):
    """Run one consensus operation, mapping its errors onto CLI exits.

    Only the known user-input ``ValueError`` becomes a usage error. Anything
    else is re-raised: a type bug inside the module must not be presented to
    the user as "Invalid value", with the traceback discarded.
    """

    try:
        return call()
    except ValueError as exc:
        if str(exc) in _CONSENSUS_INPUT_ERRORS:
            raise typer.BadParameter(str(exc)) from exc
        raise
    except ConsensusError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc


@consensus_app.command("import")
def consensus_import(
    source: Path = typer.Argument(..., help="Snapshot JSON file"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Import one published consensus/guidance snapshot."""

    def load():
        payload = json.loads(source.read_text(encoding="utf-8"))
        return ConsensusStore(_open_store(db)).import_snapshot(payload)

    try:
        points = load()
    except OSError as exc:
        reason = exc.strerror or str(exc)
        typer.echo(f"error [consensus]: cannot read {source}: {reason}", err=True)
        raise typer.Exit(code=1) from exc
    except (json.JSONDecodeError, ConsensusError) as exc:
        typer.echo(f"error [consensus]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json([point.to_dict() for point in points])
    else:
        typer.echo(f"imported {len(points)} consensus point(s) entity={points[0].entity_id}")


@consensus_app.command("show")
def consensus_show(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    mode: str = typer.Option("published", "--mode", help="published or observed"),
    metric: Optional[str] = typer.Option(None, "--metric", help="eps or revenue"),
    kind: Optional[str] = typer.Option(None, "--kind", help="estimate or guidance"),
    period: Optional[str] = typer.Option(None, "--period", help="e.g. 2026Q1"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the latest consensus points at an as-of time, on one clock."""

    stamp = _as_of_option(as_of)
    mode = _consensus_mode(mode)
    points = _consensus_call(
        lambda: ConsensusStore(_open_store(db)).require(
            entity, as_of=stamp, mode=mode, metric=metric, kind=kind, period=period
        )
    )
    if as_json:
        _emit_json([point.to_dict() for point in points])
    else:
        for point in points:
            typer.echo(
                f"{point.metric} {point.period} {point.kind} mid={point.midpoint:.6g} "
                f"published={point.published_at.isoformat()} "
                f"observed={point.observed_at.isoformat()} mode={mode}"
            )


@consensus_app.command("revision")
def consensus_revision(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    metric: str = typer.Option(..., "--metric", help="eps or revenue"),
    period: str = typer.Option(..., "--period", help="e.g. 2026Q1"),
    kind: str = typer.Option("estimate", "--kind", help="estimate or guidance"),
    mode: str = typer.Option("published", "--mode", help="published or observed"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the direction and size of the latest consensus revision."""

    stamp = _as_of_option(as_of)
    mode = _consensus_mode(mode)
    result = _consensus_call(
        lambda: revision(
            ConsensusStore(_open_store(db)),
            entity,
            as_of=stamp,
            metric=metric,
            period=period,
            kind=kind,
            mode=mode,
        )
    )
    if as_json:
        _emit_json(result.to_dict())
    else:
        pct = f"{result.change_pct:.6g}" if result.change_pct is not None else "-"
        typer.echo(
            f"{result.direction} previous={result.previous:.6g} "
            f"current={result.current:.6g} change={result.change:+.6g} "
            f"change_pct={pct}"
        )


@consensus_app.command("surprise")
def consensus_surprise(
    entity: str = typer.Argument(..., help="Entity id, e.g. ACME"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    metric: str = typer.Option(..., "--metric", help="eps or revenue"),
    period: str = typer.Option(..., "--period", help="e.g. 2026Q1"),
    actual: float = typer.Option(..., "--actual", help="Reported actual"),
    kind: str = typer.Option("estimate", "--kind", help="estimate or guidance"),
    mode: str = typer.Option("published", "--mode", help="published or observed"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Compare an actual result with the latest consensus estimate."""

    stamp = _as_of_option(as_of)
    mode = _consensus_mode(mode)
    result = _consensus_call(
        lambda: surprise(
            ConsensusStore(_open_store(db)),
            entity,
            as_of=stamp,
            metric=metric,
            period=period,
            actual=actual,
            kind=kind,
            mode=mode,
        )
    )
    if as_json:
        _emit_json(result.to_dict())
    else:
        pct = f"{result.surprise_pct:.6g}" if result.surprise_pct is not None else "-"
        typer.echo(
            f"{result.direction} actual={result.actual:.6g} "
            f"estimate={result.estimate:.6g} surprise={result.surprise:+.6g} "
            f"surprise_pct={pct}"
        )


def _fx_error(exc: Exception) -> None:
    from .data.fx import FxError

    if isinstance(exc, FxError):
        typer.echo(f"error [{exc.code}]: {exc.detail}", err=True)
        raise typer.Exit(code=2)
    raise exc


@fx_app.command("add")
def fx_add(
    base: str = typer.Option(..., "--base", help="Base currency, e.g. USD"),
    quote: str = typer.Option(..., "--quote", help="Quote currency, e.g. HKD"),
    rate: float = typer.Option(..., "--rate", help="Units of quote per one base"),
    as_of: str = typer.Option(..., "--as-of", help="Publication timestamp"),
    source: str = typer.Option("manual", "--source", help="Where the rate came from"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Record one published FX rate at an explicit instant."""

    from .data.fx import FxError, FxRateStore

    stamp = _stamp_option(as_of)
    try:
        stored = FxRateStore(_open_store(db)).record(
            base, quote, stamp, rate, source=source
        )
    except FxError as exc:
        _fx_error(exc)
        return
    if as_json:
        _emit_json(stored.to_dict())
    else:
        typer.echo(
            f"{stored.base}/{stored.quote} {stored.rate:.6g} "
            f"as_of={stored.as_of.isoformat()} source={stored.source}"
        )


@fx_app.command("rate")
def fx_rate(
    base: str = typer.Option(..., "--base", help="Base currency, e.g. USD"),
    quote: str = typer.Option(..., "--quote", help="Quote currency, e.g. HKD"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    amount: Optional[float] = typer.Option(None, "--amount", help="Amount to convert"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Resolve the latest FX rate at a cut and optionally convert an amount."""

    from .data.fx import FxError, FxRateStore

    stamp = _stamp_option(as_of)
    store = FxRateStore(_open_store(db))
    try:
        if amount is None:
            rate, derived = store.rate(base, quote, stamp)
            payload = {**rate.to_dict(), "derived": derived}
        else:
            payload = store.convert(amount, base, quote, stamp)
    except FxError as exc:
        _fx_error(exc)
        return
    if as_json:
        _emit_json(payload)
    elif amount is None:
        typer.echo(
            f"{payload['base']}/{payload['quote']} {payload['rate']:.6g} "
            f"as_of={payload['as_of']} derived={payload['derived']} "
            f"source={payload['source']}"
        )
    else:
        typer.echo(
            f"{payload['amount']:.6g} {payload['base']} = "
            f"{payload['converted']:.6g} {payload['quote']} "
            f"(rate {payload['rate']:.6g} at {payload['rate_as_of']}, "
            f"{payload['derived']})"
        )


@fx_app.command("history")
def fx_history(
    base: str = typer.Option(..., "--base", help="Base currency, e.g. USD"),
    quote: str = typer.Option(..., "--quote", help="Quote currency, e.g. HKD"),
    before: Optional[str] = typer.Option(
        None, "--before", help="Only rows published at or before this instant"
    ),
    limit: int = typer.Option(20, "--limit", help="Maximum rows (newest first)"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List stored observations for one pair, newest first."""

    from .data.fx import FxError, FxRateStore

    cut = _stamp_option(before, "--before") if before else None
    try:
        rows = FxRateStore(_open_store(db)).history(
            base, quote, before=cut, limit=limit
        )
    except FxError as exc:
        _fx_error(exc)
        return
    if as_json:
        _emit_json([row.to_dict() for row in rows])
        return
    if not rows:
        typer.echo(f"no {base}/{quote} rates recorded")
        return
    for row in rows:
        typer.echo(
            f"{row.as_of.isoformat()}  {row.rate:.6g}  source={row.source}"
        )


def _require_manifest_for_json(as_json: bool, manifest: Optional[Path]) -> None:
    """Decide a usage error before any store or archive is opened.

    Kept as one block rather than a per-option check after I/O: every added
    "option X requires Y" rule goes here, so a corrupt snapshot can never mask
    the usage error it happened to be read before. Usage exits 2, distinct from
    the data errors' 1.
    """

    if as_json and manifest is None:
        typer.echo(
            "--json requires --manifest: a published score must carry the record "
            "that makes it reproducible",
            err=True,
        )
        raise typer.Exit(code=2)


def _snapshot_lineage(snapshot: Path) -> dict[str, str]:
    """Verify one archive and return the lineage the run must record.

    The hash and the as-of come from the same verification read, so a run
    cannot record a hash from one manifest and a timestamp from another.
    """

    result = verify_snapshot(snapshot)
    if not result.ok:
        detail = result.errors[0] if result.errors else "unknown error"
        typer.echo(f"snapshot verification failed for {snapshot}: {detail}", err=True)
        raise typer.Exit(code=1)
    if not result.as_of_present:
        typer.echo(missing_as_of_error(snapshot), err=True)
        raise typer.Exit(code=1)
    # One parse site for point-in-time values: a naive manifest timestamp is a
    # usage error here too, not a silently coerced UTC day.
    stamp = _stamp_option(result.as_of, "snapshot manifest as_of")
    return {
        "snapshot_hash": result.snapshot_hash,
        "as_of": stamp.isoformat(),
        "snapshot_path": str(snapshot),
    }


DEFAULT_BELIEFBENCH_PACK = Path("core/janus/eval/packs/beliefbench_core.json")


def _beliefbench_command(
    pack: Path,
    manifest: Path,
    as_json: bool,
    snapshot: Path | None = None,
    *,
    dev_pack: Path | None = None,
    allow_holdout: bool = False,
    allow_external: bool = False,
    require_clean: bool = False,
) -> str:
    """The normalized invocation recorded in the manifest.

    Built from the option values rather than ``sys.argv`` so two runs of the
    same pack record the same command under a test runner and a shell alike.

    ``--snapshot`` is part of it: the archive is what pins the data, so a
    recorded command that omits it replays a different run whenever a second
    archive exists. The holdout flags follow the same rule: a replay that drops
    ``--allow-holdout`` or ``--require-clean`` runs a different benchmark.
    ``--dev-pack`` is recorded whenever the caller passed it, on either split,
    so a dev run cannot report a command different from the one it was given.
    """

    command = f"janus eval beliefbench --pack {pack} --manifest {manifest}"
    if snapshot is not None:
        command = f"{command} --snapshot {snapshot}"
    if dev_pack is not None:
        command = f"{command} --dev-pack {dev_pack}"
    if allow_holdout:
        command = f"{command} --allow-holdout"
    if allow_external:
        command = f"{command} --allow-external"
    if require_clean:
        command = f"{command} --require-clean"
    return f"{command} --json" if as_json else command


@eval_app.command("beliefbench")
def eval_beliefbench(
    pack: Path = typer.Option(
        DEFAULT_BELIEFBENCH_PACK,
        "--pack",
        help="Scenario pack JSON",
    ),
    manifest: Optional[Path] = typer.Option(
        None,
        "--manifest",
        help="Write the reproducibility manifest to this path",
    ),
    snapshot: Optional[Path] = typer.Option(
        None,
        "--snapshot",
        help="Verified snapshot archive whose lineage this run records",
    ),
    dev_pack: Optional[Path] = typer.Option(
        None,
        "--dev-pack",
        help="Dev pack a holdout run is checked against for shared questions "
        "(default: the committed dev pack)",
    ),
    allow_holdout: bool = typer.Option(
        False,
        "--allow-holdout",
        help="Load a split=holdout pack after HOLDOUT.sha256 matches",
    ),
    allow_external: bool = typer.Option(
        False,
        "--allow-external",
        help="Load an operator-supplied real-data pack (provenance is not in-repo)",
    ),
    require_clean: bool = typer.Option(
        False,
        "--require-clean",
        help="Exit 1 when any contamination hit is reported",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON; requires --manifest"),
) -> None:
    """Run the baseline arms over a scenario pack and report its coverage."""

    try:
        bench = load_pack(
            pack,
            allow_holdout=allow_holdout,
            # A run that promises to fail on hits must be able to see them, so
            # --require-clean defers the refusal to the check below.
            enforce_contamination=not require_clean,
            allow_external=allow_external,
        )
    except BeliefBenchPackError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    # A usage error wins over a *data* error, and is decided before any archive
    # is read: with --json and no --manifest the run could never record
    # anything, so a corrupt snapshot must not mask the usage error. The pack
    # above is the exception: a malformed pack is a data error about the input
    # itself and stays rc 1, as `test_cli_refuses_a_broken_pack_with_rc_1` pins.
    _require_manifest_for_json(as_json, manifest)
    lineage = _snapshot_lineage(snapshot) if snapshot is not None else None

    digest_verified = False
    dev_bench = None
    resolved_dev_pack = dev_pack or DEFAULT_BELIEFBENCH_PACK
    if bench.split == "holdout":
        try:
            # The digest is checked before any baseline runs, and the dev pack is
            # read only to prove no question sits on both sides.
            verify_holdout_digest(pack)
            dev_bench = load_pack(resolved_dev_pack)
        except BeliefBenchPackError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        digest_verified = True

    hits = contamination_report(bench, holdout=dev_bench)
    if require_clean and hits:
        for hit in hits:
            typer.echo(
                f"contamination {hit.condition} {hit.scenario_id} {hit.field}",
                err=True,
            )
        typer.echo(
            f"{len(hits)} contamination hits; --require-clean refuses the run",
            err=True,
        )
        raise typer.Exit(code=1)

    reports = run_baselines(bench)
    coverage = pack_coverage(bench)
    data = {
        "pack_id": bench.pack_id,
        "version": bench.version,
        "split": bench.split,
        "holdout_digest_verified": digest_verified,
        "scenarios": coverage["scenarios"],
        "coverage": {
            "horizons": coverage["horizons"],
            "tags": coverage["tags"],
            "regimes": coverage["regimes"],
        },
        "contamination": [hit.to_dict() for hit in hits],
        "baselines": {name: report.to_dict() for name, report in sorted(reports.items())},
    }
    if lineage is not None:
        data["snapshot"] = lineage
    if manifest is not None:
        command = _beliefbench_command(
            pack,
            manifest,
            as_json,
            snapshot,
            dev_pack=resolved_dev_pack if bench.split == "holdout" else dev_pack,
            allow_holdout=allow_holdout,
            require_clean=require_clean,
            allow_external=allow_external,
        )
        if write_manifest(
            manifest,
            build_manifest(
                pack,
                bench,
                command=command,
                snapshot=lineage,
                holdout_digest_verified=digest_verified,
            ),
        ):
            typer.echo(
                f"manifest {manifest} differs from the previous record; "
                "the earlier scores are not comparable",
                err=True,
            )
        data["manifest"] = str(manifest)
    if as_json:
        _emit_json(data)
        return
    typer.echo(
        f"pack {data['pack_id']} version={bench.version} split={bench.split}: "
        f"{data['scenarios']} scenarios"
    )
    if lineage is not None:
        typer.echo(
            f"snapshot {lineage['snapshot_path']} as_of={lineage['as_of']} "
            f"hash={lineage['snapshot_hash']}"
        )
    for hit in hits:
        typer.echo(f"contamination {hit.condition} {hit.scenario_id} {hit.field}")
    typer.echo(
        "horizons " + " ".join(f"{name}={count}" for name, count in coverage["horizons"].items())
    )
    typer.echo("tags " + " ".join(f"{name}={count}" for name, count in coverage["tags"].items()))
    typer.echo(
        "regimes " + " ".join(f"{name}={count}" for name, count in coverage["regimes"].items())
    )
    for name, report in sorted(reports.items()):
        typer.echo(
            f"{name}: n={report.n} brier={report.brier:.6g} ece={report.ece:.6g} "
            f"directional_accuracy={report.directional_accuracy:.6g} "
            f"citation_coverage={report.citation_coverage:.6g}"
        )


@eval_app.command("beliefbench-build")
def eval_beliefbench_build(
    prices: Path = typer.Option(
        ..., "--prices", help="Long panel CSV: date,symbol,close"
    ),
    out: Path = typer.Option(..., "--out", help="Pack JSON to write"),
    pack_id: str = typer.Option(..., "--pack-id", help="Pack identity, e.g. real-core-v1"),
    version: str = typer.Option("1.0.0", "--version", help="Pack version"),
    horizon: list[str] = typer.Option(
        None,
        "--horizon",
        help="Horizon label to include; repeatable (1D/1W/1M/3M/1Y)",
    ),
    fold_every: int = typer.Option(
        21, "--fold-every", help="Sessions between as-of folds"
    ),
    sectors: Optional[Path] = typer.Option(
        None, "--sectors", help="CSV of symbol,sector for tags"
    ),
    allow_small: bool = typer.Option(
        False,
        "--allow-small",
        help="Write even when the pack misses the coverage rule (not publishable)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Build a real-data, walk-forward pack from an operator price panel.

    A scenario is fixed at ``t`` and resolved at ``t + horizon``; the outcome is
    the later close versus the close at ``t``. The pack is operator-supplied, so
    reading it later needs ``allow_external`` — it is never committed or
    redistributed here. The coverage gate matches the committed pack: a short
    panel is refused unless ``--allow-small`` says the result is for inspection.
    """

    from .analysis.factors import FactorInputError, load_panel_csv
    from .eval.beliefbench import BeliefBenchPackError, load_pack
    from .eval.real_pack import (
        HORIZONS,
        PackBuildError,
        build_walk_forward_pack,
        coverage as pack_coverage_summary,
        write_pack,
    )

    if not pack_id.strip():
        raise typer.BadParameter("--pack-id must be non-empty")
    wanted = list(horizon or HORIZONS)
    sector_of = _sector_map(sectors) if sectors is not None else None
    try:
        panel, _volumes = load_panel_csv(prices, require_volume=False)
        built = build_walk_forward_pack(
            panel,
            pack_id=pack_id,
            version=version,
            horizons=wanted,
            fold_every=fold_every,
            sectors=sector_of,
        )
        write_pack(out, built)
        bench = load_pack(
            out,
            enforce_coverage=not allow_small,
            allow_external=True,
        )
    except FactorInputError as exc:
        raise typer.BadParameter(f"--prices: {exc}") from exc
    except (PackBuildError, BeliefBenchPackError) as exc:
        typer.echo(f"beliefbench-build: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    summary = pack_coverage_summary(built)
    payload = {
        "pack_id": bench.pack_id,
        "version": bench.version,
        "split": bench.split,
        "scenarios": summary["scenarios"],
        "coverage": {
            "horizons": summary["horizons"],
            "tags": summary["tags"],
            "regimes": summary["regimes"],
        },
        "missing_regimes": summary["missing_regimes"],
        "publishable": not allow_small,
        "out": str(out),
    }
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"pack {payload['pack_id']} version={payload['version']} "
        f"scenarios={payload['scenarios']} out={out}"
    )
    typer.echo(
        "horizons " + " ".join(f"{name}={count}" for name, count in summary["horizons"].items())
    )
    typer.echo("tags " + " ".join(f"{name}={count}" for name, count in summary["tags"].items()))
    typer.echo(
        "regimes " + " ".join(f"{name}={count}" for name, count in summary["regimes"].items())
    )
    if summary["missing_regimes"]:
        typer.echo(
            "missing regimes: " + ", ".join(summary["missing_regimes"]), err=True
        )
    typer.echo(f"publishable={'yes' if payload['publishable'] else 'no'}")


@eval_app.command("leaderboard")
def eval_leaderboard(
    pack: Path = typer.Option(..., "--pack", help="Scenario pack JSON"),
    manifest: Path = typer.Option(
        ...,
        "--manifest",
        help="Reproducibility manifest for this pack (written by `eval beliefbench`)",
    ),
    out: Path = typer.Option(
        ..., "--out", "-o", help="Markdown file to write the artefact to"
    ),
    sign_key: Optional[Path] = typer.Option(
        None,
        "--sign-key",
        help="Ed25519 private key (PEM) to sign the artefact; writes <out>.sig.json",
    ),
) -> None:
    """Write a static, deterministic leaderboard for one scenario pack.

    The manifest is required: a published number without the record that makes
    it reproducible is the defect this family of cards exists to prevent. The
    artefact carries the pack sha256, the scenario count, the subset rule, the
    four structural caveats and an explicit not-advice line.

    With ``--sign-key`` the exact Markdown bytes are signed and a detached
    ``<out>.sig.json`` is written; the Markdown itself is unchanged.
    """

    from .eval.beliefbench import BeliefBenchPackError, load_pack
    from .eval.leaderboard import LeaderboardError, load_manifest, write_leaderboard
    from .eval.leaderboard_sign import (
        LeaderboardSignatureError,
        sign_leaderboard,
        write_signature,
    )

    try:
        bench = load_pack(pack)
        recorded = load_manifest(manifest)
        written = write_leaderboard(
            out,
            bench,
            recorded,
            pack_path=pack,
            manifest_path=manifest,
        )
    except (BeliefBenchPackError, LeaderboardError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    signature_path = None
    if sign_key is not None:
        from .share.keys import Identity

        try:
            identity = Identity.load_or_create(sign_key)
            envelope = sign_leaderboard(written.read_bytes(), identity)
            signature_path = write_signature(f"{written}.sig.json", envelope)
        except (LeaderboardSignatureError, OSError, ValueError) as exc:
            typer.echo(f"leaderboard signature: {exc}", err=True)
            raise typer.Exit(code=1) from exc

    typer.echo(
        f"leaderboard {out} pack={bench.pack_id} scenarios={len(bench)} "
        f"pack_sha256={recorded['pack_sha256']}"
    )
    if signature_path is not None:
        typer.echo(f"signature {signature_path}")


@eval_app.command("verify-leaderboard")
def eval_verify_leaderboard(
    leaderboard: Path = typer.Option(
        ..., "--leaderboard", help="Signed Markdown artefact"
    ),
    signature: Path = typer.Option(
        ..., "--signature", help="Detached <out>.sig.json"
    ),
    public_key: str = typer.Option(
        ...,
        "--public-key",
        help="Publisher's raw 32-byte Ed25519 public key, base64",
    ),
) -> None:
    """Verify a detached leaderboard signature offline.

    The public key is supplied by the reader, never read from the signature
    file: a signature that carries its own key only proves internal consistency.
    Exits 0 on success and 1 on any mismatch.
    """

    from .eval.leaderboard_sign import (
        LeaderboardSignatureError,
        load_signature,
        verify_leaderboard,
    )

    try:
        envelope = load_signature(signature)
        verify_leaderboard(leaderboard.read_bytes(), envelope, public_key)
    except (LeaderboardSignatureError, OSError) as exc:
        typer.echo(f"leaderboard signature: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(
        f"verified {leaderboard} key_id={envelope['key_id']} "
        f"sha256={envelope['markdown_sha256']}"
    )


@packs_app.command("verify")
def eval_packs_verify(
    registry: Path = typer.Option(..., "--registry", help="Pack registry JSON"),
    require_manifest: bool = typer.Option(
        False,
        "--require-manifest",
        help="Also fail when a listed pack has no run manifest",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Load every registered pack and verify its identity, split and manifest.

    A pack that cannot be loaded is reported by registry identity instead of
    aborting the whole registry. Exit 1 when an entry is refused; with
    ``--require-manifest``, exit 3 when a pack is listed but has no manifest.
    """

    from .eval.registry import RegistryError, load_registry, public_result, verify_registry

    try:
        entries = load_registry(registry)
    except RegistryError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    results = verify_registry(entries)

    if as_json:
        _emit_json([public_result(item) for item in results])
    else:
        for item in results:
            line = (
                f"{item['kind']} {item['id']} {item['version']} "
                f"status={item['status']}"
            )
            if "scenarios" in item:
                line += f" scenarios={item['scenarios']}"
            if item.get("reason"):
                line += f" reason={item['reason']}"
            typer.echo(line)

    refused = [item for item in results if item["status"] == "refused"]
    missing = [item for item in results if item["status"] == "manifest_missing"]
    if refused:
        typer.echo(
            "registry FAILED: " + ", ".join(item["id"] for item in refused),
            err=True,
        )
        raise typer.Exit(code=1)
    if require_manifest and missing:
        typer.echo(
            "registry FAILED: no manifest for "
            + ", ".join(item["id"] for item in missing),
            err=True,
        )
        raise typer.Exit(code=3)


@packs_app.command("leaderboard")
def eval_packs_leaderboard(
    registry: Path = typer.Option(..., "--registry", help="Pack registry JSON"),
    out: Path = typer.Option(
        ..., "--out", "-o", help="Markdown file to write the artefact to"
    ),
) -> None:
    """Write one leaderboard section per pack, grouped by kind and never mixed."""

    from .eval.registry import (
        RegistryError,
        load_registry,
        verify_registry,
        write_registry_leaderboard,
    )

    try:
        entries = load_registry(registry)
        results = verify_registry(entries)
        write_registry_leaderboard(out, results)
    except RegistryError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    counts = {kind: 0 for kind in ("synthetic", "real", "holdout")}
    for item in results:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    excluded = [item["id"] for item in results if item["status"] != "ok"]
    typer.echo(
        f"leaderboard {out} packs={len(results)} "
        + " ".join(f"{kind}={count}" for kind, count in counts.items())
    )
    if excluded:
        typer.echo("excluded: " + ", ".join(excluded))


@eval_app.command("trace")
def eval_trace(
    trace: Path = typer.Option(..., "--trace", help="JSONL trace, one step per line"),
    max_steps: int = typer.Option(
        50, "--max-steps", help="Step budget the trace is measured against"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the report as JSON"),
) -> None:
    """Score a research-agent trace: citations, leaks, budget and judge.

    A temporal leak (a cited document published after the step's ``as_of``)
    exits `1`, because that trace cannot be used as evidence regardless of its
    other scores. Uncited claims are reported but do not by themselves fail.
    """

    from .eval.trace import TraceError, evaluate_trace, load_trace, trace_payload

    try:
        steps = load_trace(trace)
        report = evaluate_trace(steps, max_steps=max_steps)
    except TraceError as exc:
        typer.echo(f"trace: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    payload = trace_payload(report)
    if as_json:
        _emit_json(payload)
    else:
        judge = payload["judge"]
        coverage = payload["citation_coverage"]
        typer.echo(
            f"steps={report.steps} claims={report.claims} "
            f"cited={report.cited_claims} uncited={report.uncited_claims} "
            f"coverage={'none' if coverage is None else f'{coverage:.6f}'} "
            f"lookahead={report.lookahead_claims} writes={report.write_steps} "
            f"repeated={report.repeated_calls} budget={report.max_steps} "
            f"budget_ok={'true' if report.budget_ok else 'false'}"
        )
        typer.echo("tools=" + (",".join(report.tools) if report.tools else "none"))
        typer.echo(
            f"judge n={judge['n']} agreement={judge['agreement']} "
            f"kappa={judge['kappa']}"
        )
        typer.echo(f"trace_hash {payload['trace_hash']}")
    if report.lookahead_claims:
        raise typer.Exit(code=1)


# `janus beliefbench` is the same command as `janus eval beliefbench`: the CLI
# UX card lists it among the six top-level groups, and a second implementation
# would be a second set of baselines.
app.command("beliefbench")(eval_beliefbench)


@options_app.command("implied")
def options_implied(
    entity: str = typer.Option(..., "--entity", help="Underlying entity id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    max_age_hours: int = typer.Option(
        DEFAULT_MAX_AGE_HOURS,
        "--max-age-hours",
        help="Refuse a chain older than this many hours against --as-of",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Read the newest option chain at or before --as-of and report its metrics."""

    stamp = _as_of_option(as_of)
    if max_age_hours < 0:
        raise typer.BadParameter("--max-age-hours must be >= 0")
    observations = _open_store(db).query_observations_as_of(
        entity, stamp, kind=ObservationKind.option_chain
    )
    try:
        snapshot = select_snapshot(observations, stamp, max_age_hours)
        result = implied_features(snapshot)
    except InsufficientData as exc:
        typer.echo(f"insufficient data — {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except OptionsError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=3) from exc

    if as_json:
        _emit_json(result)
        return
    for row in result["expiries"]:
        typer.echo(
            f"{row['expiry']}  atm_iv {row['atm_iv'] * 100:.1f}%  "
            f"skew_95_105 {row['skew_95_105'] * 100:+.1f}p  "
            f"put_call_oi {row['put_call_oi']:.2f}  "
            f"implied_move {row['implied_move_pct'] * 100:.1f}%  "
            f"contracts={row['contracts']}  snapshot {row['snapshot_id']}  "
            f"id={row['observation_id']}  published={row['published_at']}"
        )
    summary = result["summary"]
    if summary["term_slope"] is None:
        typer.echo(
            f"term_slope {summary['term_slope_note']}  front {summary['front']}  "
            f"id={summary['observation_id']}  published={summary['published_at']}"
        )
    else:
        typer.echo(
            f"term_slope {summary['term_slope'] * 100:+.1f}p  "
            f"front {summary['front']}  back {summary['back']}  "
            f"id={summary['observation_id']}  published={summary['published_at']}"
        )


@options_app.command("greeks")
def options_greeks(
    entity: str = typer.Option(..., "--entity", help="Underlying entity id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    max_age_hours: int = typer.Option(
        DEFAULT_MAX_AGE_HOURS,
        "--max-age-hours",
        help="Refuse a chain older than this many hours against --as-of",
    ),
    rate: float = typer.Option(
        0.0, "--rate", help="Flat continuously compounded risk-free rate"
    ),
    dividend_yield: float = typer.Option(
        0.0, "--dividend-yield", help="Flat continuously compounded dividend yield"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Solve implied volatility from each mid and print European BSM greeks."""

    stamp = _as_of_option(as_of)
    if max_age_hours < 0:
        raise typer.BadParameter("--max-age-hours must be >= 0")
    if not math.isfinite(rate):
        raise typer.BadParameter("--rate must be finite")
    if not math.isfinite(dividend_yield):
        raise typer.BadParameter("--dividend-yield must be finite")
    observations = _open_store(db).query_observations_as_of(
        entity, stamp, kind=ObservationKind.option_chain
    )
    try:
        snapshot = select_snapshot(observations, stamp, max_age_hours)
        spot, expiries = parse_snapshot(snapshot, validate_implied_vol=False)
        rows: list[dict[str, Any]] = []
        for expiry in expiries:
            time_to_expiry = (expiry.expiry - stamp.date()).days / 365.0
            if time_to_expiry <= 0:
                raise InsufficientData(
                    f"expiry {expiry.expiry.isoformat()} is at or before "
                    f"as_of {stamp.date().isoformat()}"
                )
            contracts = []
            for contract in expiry.contracts:
                mid = _mid(contract, expiry.expiry)
                try:
                    solved_iv = implied_volatility(
                        mid,
                        spot,
                        contract.strike,
                        time_to_expiry,
                        rate,
                        dividend_yield,
                        contract.right,
                    )
                    values = greeks(
                        spot,
                        contract.strike,
                        time_to_expiry,
                        rate,
                        dividend_yield,
                        solved_iv,
                        contract.right,
                    )
                except (
                    PricingInputError,
                    NoArbitrageViolation,
                    IVOutOfRange,
                    IVNotConverged,
                ) as exc:
                    raise type(exc)(
                        f"{contract.right} strike {contract.strike:g} expiry "
                        f"{expiry.expiry.isoformat()}: {exc}"
                    ) from exc
                contracts.append(
                    {
                        "right": contract.right,
                        "strike": contract.strike,
                        "mid": mid,
                        "solved_iv": solved_iv,
                        **values,
                    }
                )
            rows.append(
                {
                    "expiry": expiry.expiry.isoformat(),
                    "time_to_expiry_years": time_to_expiry,
                    "contracts": contracts,
                }
            )
        snapshot_id = snapshot.snapshot_id or snapshot.id
        payload = {
            "as_of": stamp.isoformat(),
            "entity_id": snapshot.entity_id,
            "snapshot_id": snapshot_id,
            "observation_id": snapshot.id,
            "published_at": snapshot.published_at.isoformat(),
            "underlying_price": spot,
            "rate": rate,
            "dividend_yield": dividend_yield,
            "expiries": rows,
        }
    except InsufficientData as exc:
        typer.echo(f"insufficient data — {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except (
        PricingInputError,
        NoArbitrageViolation,
        IVOutOfRange,
        IVNotConverged,
    ) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    except OptionsError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=3) from exc

    if as_json:
        _emit_json(payload)
        return
    for row in rows:
        for contract in row["contracts"]:
            typer.echo(
                f"{row['expiry']}  {contract['right']}  "
                f"strike={contract['strike']:g}  mid={contract['mid']:.6g}  "
                f"iv={contract['solved_iv'] * 100:.2f}%  "
                f"delta={contract['delta']:.6g}  vega={contract['vega']:.6g}  "
                f"snapshot={snapshot_id}  id={snapshot.id}  "
                f"published={snapshot.published_at.isoformat()}"
            )


@options_app.command("import")
def options_import(
    input_path: Path = typer.Option(
        ..., "--input", exists=True, dir_okay=False, readable=True,
        help="Fixture-shaped option-chain JSON document",
    ),
    db: str = typer.Option(..., "--db", help="SQLite path"),
    source: Optional[str] = typer.Option(None, "--source", help="Override the document's source"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Validate and store one local option-chain snapshot."""

    try:
        observation = load_option_chain(input_path, source_override=source)
        with closing(_open_store(db)) as store:
            existing = store.get_observation(observation.id)
            if existing is not None:
                if existing != observation:
                    raise OptionImportError(
                        f"id {observation.id!r} already exists with different content"
                    )
                status = "unchanged"
            else:
                store.insert_observation(observation)
                status = "imported"
    except OptionImportError as exc:
        typer.echo(f"error [option-import]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json({"status": status, "id": observation.id, "entity_id": observation.entity_id, "source": observation.source})
        return
    typer.echo(f"{status} {observation.id}")


@sentiment_app.command("import")
def sentiment_import_cmd(
    entity: str = typer.Option(..., "--entity", help="Entity id"),
    input_path: Path = typer.Option(
        ..., "--input", exists=True, dir_okay=False, readable=True,
        help="Local JSON list of sentiment items"),
    db: str = typer.Option(..., "--db", help="SQLite path"),
    source: str = typer.Option(DEFAULT_IMPORT_SOURCE, "--source", help="Observation provenance"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Validate and store one local JSON list of sentiment rows."""

    try:
        observations = load_sentiment_observations(input_path, entity_id=entity, source=source)
        with closing(_open_store(db)) as store:
            imported, unchanged = store_sentiment_observations(store, observations)
    except SentimentImportError as exc:
        typer.echo(f"error [sentiment-import]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    payload = {"entity_id": entity, "source": source,
               "status": "imported" if imported else "unchanged",
               "imported": imported, "unchanged": unchanged,
               "ids": sorted(observation.id for observation in observations)}
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(f"{payload['status']} {len(observations)} sentiment row(s) for {entity} "
                   f"({imported} new, {unchanged} unchanged)")


@sentiment_app.command("features")
def sentiment_features_cmd(
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    input_path: Optional[Path] = typer.Option(
        None, "--input", help="Local JSON list of sentiment items"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path for stored rows"),
    entity: Optional[str] = typer.Option(None, "--entity", help="Entity id for stored rows"),
    half_life_hours: float = typer.Option(
        SENTIMENT_HALF_LIFE_HOURS,
        "--half-life-hours",
        help="Exponential half-life in hours (default 24)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score local or stored sentiment rows published at or before --as-of."""

    stamp = _as_of_option(as_of)
    if input_path is not None and (db is not None or entity is not None):
        raise typer.BadParameter("--input is mutually exclusive with --db/--entity")
    if input_path is None and (db is None) != (entity is None):
        missing = "--entity" if entity is None else "--db"
        raise typer.BadParameter(f"--db and --entity must be used together; missing {missing}")
    if input_path is None and db is None:
        raise typer.BadParameter("pass either --input or both --db and --entity")
    try:
        # Loading is part of reading the input: a malformed fixture is a usage
        # error (exit 2), not an escaping traceback. The loader takes the
        # --as-of cut, so a future row cannot fail on a field that postdates it.
        if input_path is not None:
            items = load_sentiment_items(input_path, as_of=stamp)
        else:
            if db is None or entity is None:
                raise typer.BadParameter("--db and --entity must be used together")
            with closing(_open_existing_store(db)) as store:
                items = load_stored_sentiment_items(store, entity, as_of=stamp)
        result = sentiment_features(items, as_of=stamp, half_life_hours=half_life_hours)
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"--input: no such file: {input_path}") from exc
    except OSError as exc:
        typer.echo(f"invalid sentiment input — cannot read {input_path}: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except SentimentInputError as exc:
        typer.echo(f"invalid sentiment input — {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if as_json:
        _emit_json(result)
        return
    if result["sentiment_score"] is None:
        typer.echo("sentiment_score none — no usable items at or before as_of")
    else:
        typer.echo(f"sentiment_score {result['sentiment_score']:.6g}")
    coverage = result["coverage"]
    typer.echo(
        f"items {coverage['items_used']} used, "
        f"{coverage['items_dropped_future']} future dropped, "
        f"{coverage['items_dropped_aged']} aged dropped, "
        f"half_life {result['sentiment_half_life_hours']:g}h, "
        f"sources {' '.join(coverage['sources']) or 'none'}"
    )


@short_interest_app.command("import")
def short_interest_import_cmd(
    input_path: Path = typer.Option(
        ..., "--input", exists=True, dir_okay=False, readable=True,
        help="Fixture-shaped short-interest JSON document",
    ),
    db: str = typer.Option(..., "--db", help="SQLite path"),
    source: Optional[str] = typer.Option(None, "--source", help="Override the document's source"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Validate and store one local short-interest snapshot."""

    try:
        observation = load_short_interest(input_path, source_override=source)
        with closing(_open_store(db)) as store:
            existing = store.get_observation(observation.id)
            if existing is not None:
                if (
                    existing.kind != observation.kind
                    or existing.entity_id != observation.entity_id
                    or existing.value != observation.value
                    or existing.raw_hash != observation.raw_hash
                ):
                    raise ShortInterestImportError(
                        f"id {observation.id!r} already exists with different content"
                    )
                status = "unchanged"
            else:
                store.insert_observation(observation)
                status = "imported"
    except ShortInterestImportError as exc:
        typer.echo(f"error [short-interest-import]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json({"status": status, "id": observation.id,
                    "entity_id": observation.entity_id, "source": observation.source})
        return
    typer.echo(f"{status} {observation.id}")


@short_interest_app.command("features")
def short_interest_features_cmd(
    entity: str = typer.Option(..., "--entity", help="Entity id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    max_age_days: int = typer.Option(
        SHORT_INTEREST_MAX_AGE_DAYS,
        "--max-age-days",
        help="Refuse a snapshot older than this many days against --as-of",
    ),
    db: str = typer.Option(..., "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Read the newest stored short-interest snapshot at or before --as-of."""

    stamp = _as_of_option(as_of)
    if not 0 <= max_age_days <= SHORT_INTEREST_MAX_AGE_DAYS_LIMIT:
        raise typer.BadParameter(
            "--max-age-days must be between 0 and "
            f"{SHORT_INTEREST_MAX_AGE_DAYS_LIMIT}"
        )
    with closing(_open_existing_store(db)) as store:
        observations = store.query_observations_as_of(
            entity, stamp, kind=ObservationKind.short_interest
        )
    try:
        result = short_interest_features(
            observations, entity_id=entity, as_of=stamp, max_age_days=max_age_days
        )
    except ShortInterestInsufficient as exc:
        typer.echo(f"insufficient data — {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except ShortInterestError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=3) from exc
    if as_json:
        _emit_json(result)
        return
    typer.echo(
        f"short_interest_pct {result['short_interest_pct']:.6g}  "
        f"days_to_cover {result['days_to_cover']:g}  "
        f"settlement {result['settlement_date']}  "
        f"age_days {result['age_days']:.2f}  "
        f"id={result['observation_id']}  published={result['published_at']}"
    )


@eval_app.command("financebench")
def eval_financebench(
    dataset: Path = typer.Option(
        ..., "--dataset", help="Local dataset JSON; benchmark content is never committed"
    ),
    limit: int = typer.Option(
        DEFAULT_LIMIT, "--limit", help="First N items in the dataset's released order"
    ),
    arm: str = typer.Option(
        "gold", "--arm", help="gold (dataset self-check) or baseline (majority answer)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score an operator-supplied FinanceBench file over the documented subset."""

    try:
        items = load_financebench(dataset, limit=limit)
        report = run_arm(items, arm=arm, limit=limit, dataset=str(dataset))
    except FinanceBenchError as exc:
        typer.echo(f"error [financebench]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(report)
    else:
        typer.echo(
            f"arm={report['arm']} dataset={report['dataset']} limit={report['limit']} "
            f"n={report['n']} correct={report['correct']} "
            f"accuracy={report['accuracy']:.4f}"
        )
        typer.echo("items: " + ", ".join(report["id_list"]))


@factors_app.command("exposure")
def factors_exposure(
    input_path: Path = typer.Option(..., "--input", help="Panel CSV with date,symbol,close,volume"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Compute cross-sectional momentum, low-vol, and liquidity exposures."""

    stamp = _as_of_option(as_of)
    try:
        prices, volumes = load_panel_csv(input_path)
        panel = factor_exposures(prices, volumes, as_of=stamp)
    except FactorInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except FactorDataError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    payload = panel.to_dict()
    if as_json:
        _emit_json(payload)
        return
    primary = FACTORS_V1[0].name
    for symbol in sorted(panel.rows, key=lambda name: (-panel.rows[name][primary].z, name)):
        parts = []
        for factor in FACTORS_V1:
            value = panel.rows[symbol][factor.name]
            parts.append(
                f"{factor.name} raw={value.raw:.6f} "
                f"winsorized={value.winsorized:.6f} z={value.z:.4f}"
            )
        typer.echo(f"{symbol} " + " ".join(parts))
    typer.echo(f"factors_hash {payload['factors_hash']}")
    typer.echo(
        f"input {input_path} as_of {payload['as_of']} "
        f"winsorized={str(payload['winsorized']).lower()}"
    )
    typer.echo(
        "sessions " + " ".join(f"{symbol}={count}" for symbol, count in payload["sessions"].items())
    )
    typer.echo(
        "factor_versions "
        + " ".join(f"{name}={version}" for name, version in payload["factor_versions"].items())
    )
@events_app.command("template")
def events_template(
    events_path: Path = typer.Option(..., "--events", help="Event CSV"),
    prices_path: Path = typer.Option(..., "--prices", help="Long panel CSV (date,symbol,close)"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    out: Path = typer.Option(..., "--out", help="Write the template JSON to this path"),
    windows: str = typer.Option("1,5", "--windows", help="Comma-separated session windows"),
    min_n: int = typer.Option(
        DEFAULT_MIN_N, "--min-n", help="Minimum observations for a usable cell"
    ),
    surprise_threshold_pct: float = typer.Option(
        DEFAULT_SURPRISE_THRESHOLD_PCT,
        "--surprise-threshold",
        help="Absolute surprise, in percent, that separates outlier buckets",
    ),
    benchmark: Optional[str] = typer.Option(
        None, "--benchmark", help="Panel symbol whose same-window return is subtracted"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Build a point-in-time event impact template from explicit events and prices."""

    stamp = _as_of_option(as_of)
    try:
        parsed = tuple(sorted({int(part) for part in windows.split(",") if part.strip()}))
    except ValueError as exc:
        raise typer.BadParameter("--windows must be comma-separated session counts") from exc
    try:
        events = load_events_csv(events_path)
        prices, _ = load_panel_csv(prices_path, require_volume=False)
        template = build_templates(
            events,
            prices,
            as_of=stamp,
            windows=parsed or DEFAULT_WINDOWS,
            min_n=min_n,
            benchmark=benchmark,
            surprise_threshold_pct=surprise_threshold_pct,
        )
    except EventTemplateInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except (FactorInputError, FactorDataError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except EventTemplateDataError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    payload = template.to_dict()
    out.write_text(
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    if as_json:
        _emit_json(payload)
        return
    excluded = payload["provenance"]["excluded"]
    typer.echo(f"template_hash {payload['template_hash']}")
    typer.echo(
        f"events {payload['provenance']['events']} cells {len(payload['cells'])} "
        f"windows {' '.join(str(window) for window in payload['windows'])}"
    )
    typer.echo(
        "excluded "
        + " ".join(
            [f"after_as_of={template.after_as_of}"]
            + [f"{reason}={count}" for reason, count in sorted(excluded.items())]
        )
    )
    typer.echo(f"wrote {out}")


@events_app.command("apply")
def events_apply(
    template_path: Path = typer.Option(..., "--template", help="Template JSON to read"),
    event_type: str = typer.Option(..., "--event-type", help="Event type bucket"),
    regime: str = typer.Option(..., "--regime", help="Regime bucket"),
    surprise_pct: float = typer.Option(..., "--surprise-pct", help="Surprise, in percent"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Read one template cell; a missing or thin cell exits 3 instead of guessing."""

    try:
        template = load_template(template_path)
        impact = apply_template(
            template,
            event_type=event_type,
            regime=regime,
            surprise_pct=surprise_pct,
        )
    except EventTemplateInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except EventTemplateDataError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    payload = impact.to_dict()
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"{payload['event_type']} regime={payload['regime']} "
        f"surprise_bucket={payload['surprise_bucket']}"
    )
    for window in payload["windows"]:
        quantiles = window["quantiles"]
        typer.echo(
            f"window {window['window']} n={window['n']} mean={window['mean']:.6f} "
            f"p10={quantiles['p10']:.6f} p50={quantiles['p50']:.6f} "
            f"p90={quantiles['p90']:.6f}"
        )
    typer.echo(f"template_hash {payload['template_hash']}")


@eval_app.command("leakage")
def eval_leakage(
    fixture: Path = typer.Option(
        ..., "--fixture", help="JSON fixture with a rows list"
    ),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    seed: int = typer.Option(0, "--seed", help="Shuffle seed"),
    leaked: bool = typer.Option(
        False,
        "--leaked",
        help="Run the deliberately broken guard; the suite must report leaks",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Attack a point-in-time guard with future, restated, duplicate, and shuffled rows."""

    stamp = _as_of_option(as_of)
    try:
        rows = load_temporal_rows(fixture)
        report = fuzz_temporal_guard(
            rows,
            as_of=stamp,
            guard=leaky_guard if leaked else published_guard,
            seed=seed,
        )
    except LeakageError as exc:
        typer.echo(f"leakage: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    payload = report.to_dict()
    if as_json:
        _emit_json(payload)
    else:
        for attack in payload["attacks"]:
            state = "ok" if attack["passed"] else "LEAK"
            typer.echo(f"{attack['attack']}: {state} ({attack['detail']})")
        typer.echo(
            f"rows={payload['rows']} attacks={len(payload['attacks'])} "
            f"ok={str(payload['ok']).lower()} digest={payload['digest'][:16]}"
        )
    if not report.ok:
        leaked_ids = ", ".join(report.leaked) or "none"
        typer.echo(
            f"leakage: guard failed the suite; leaked rows: {leaked_ids}", err=True
        )
        raise typer.Exit(code=1)


@eval_app.command("finben")
def eval_finben(
    dataset: Path = typer.Option(
        ..., "--dataset", help="Local dataset JSON; benchmark content is never committed"
    ),
    limit: int = typer.Option(
        DEFAULT_LIMIT, "--limit", help="First N items in the dataset's released order"
    ),
    arm: str = typer.Option(
        "gold", "--arm", help="gold (dataset self-check) or baseline (majority answer)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score an operator-supplied FinBen file over the documented subset."""

    try:
        report = evaluate_finben(dataset, arm=arm, limit=limit)
    except FinanceBenchError as exc:
        typer.echo(f"error [finben]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(report)
    else:
        typer.echo(
            f"arm={report['arm']} dataset={report['dataset']} limit={report['limit']} "
            f"n={report['n']} correct={report['correct']} "
            f"accuracy={report['accuracy']:.4f} excluded={report['excluded']}"
        )
        typer.echo("items: " + ", ".join(report["id_list"]))


@eval_app.command("stockbench")
def eval_stockbench_command(
    dataset: Path = typer.Option(
        ..., "--dataset", help="Local dataset JSON; benchmark content is never committed"
    ),
    limit: int = typer.Option(
        DEFAULT_LIMIT, "--limit", help="First N items in the dataset's released order"
    ),
    arm: str = typer.Option(
        "gold", "--arm", help="gold (dataset self-check) or baseline (majority answer)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score an operator-supplied StockBench file over the documented subset."""

    try:
        report = evaluate_stockbench(dataset, arm=arm, limit=limit)
    except FinanceBenchError as exc:
        typer.echo(f"error [stockbench]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(report)
        return
    typer.echo(
        f"harness={report['harness']} arm={report['arm']} dataset={report['dataset']} "
        f"limit={report['limit']} n={report['n']} correct={report['correct']} "
        f"accuracy={report['accuracy']:.4f}"
    )
    typer.echo("items: " + ", ".join(report["id_list"]))
    typer.echo("excluded: " + (", ".join(report["excluded"]) or "none"))


def _health_line(health) -> str:
    def number(value, spec: str) -> str:
        return "n/a" if value is None else format(value, spec)

    return (
        f"{health.source} status={health.status} "
        f"last_success_age={number(health.last_success_age_hours, '.6f')} "
        f"failure_count={number(health.failure_count, 'd')} "
        f"error_rate={number(health.error_rate, '.6f')} "
        f"recency={number(health.recency, '.6f')} "
        f"reliability={number(health.reliability, '.6f')} "
        f"availability={number(health.availability, '.6f')} "
        f"empty_feed={'true' if health.empty_feed else 'false'} "
        f"score={number(health.score, '.6f')}"
    )


def _poll_plan_line(row) -> str:
    def number(value, spec: str) -> str:
        return "n/a" if value is None else format(value, spec)

    due = "n/a" if row["due"] is None else ("true" if row["due"] else "false")
    return (
        f"{row['source']} status={row['status']} "
        f"score={number(row['score'], '.6f')} "
        f"consecutive_failures={number(row['consecutive_failures'], 'd')} "
        f"interval_seconds={number(row['interval_seconds'], 'd')} "
        f"next_poll_at={row['next_poll_at'] if row['next_poll_at'] is not None else 'n/a'} "
        f"due={due}"
    )


@sources_app.command("health")
def sources_health(
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score each source from its ingestion runs, or report insufficient data."""

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        loaded: LoadedRuns = load_runs(store, as_of=stamp)
    except SourceHealthError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if not loaded.sources:
        typer.echo(
            "error: insufficient data — no sources at or before "
            f"{stamp.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
            err=True,
        )
        raise typer.Exit(code=3)

    try:
        health = [
            insufficient_health(source)
            if source in loaded.invalid
            else health_score(loaded.runs.get(source, []), as_of=stamp, source=source)
            for source in loaded.sources
        ]
    except SourceHealthError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    health.sort(key=lambda item: (item.score is None, item.score or 0.0, item.source))
    if as_json:
        _emit_json([item.to_dict() for item in health])
        return
    for item in health:
        typer.echo(_health_line(item))


@sources_app.command("poll-plan")
def sources_poll_plan(
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    db: Optional[str] = typer.Option(None, help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Plan each source's next poll from its ingestion runs (read-only)."""

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    from .data.scheduler import IngestionScheduler

    try:
        plan = IngestionScheduler(store).poll_plan(as_of=stamp)
    except SourceHealthError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if not plan:
        typer.echo(
            "error: insufficient data — no sources at or before "
            f"{stamp.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
            err=True,
        )
        raise typer.Exit(code=3)
    if as_json:
        _emit_json(plan)
        return
    for row in plan:
        typer.echo(_poll_plan_line(row))


@sources_app.command("poll-run")
def sources_poll_run(
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    source_filter: Optional[list[str]] = typer.Option(
        None, "--source", help="Run only this source; repeat for more than one"
    ),
    lookback_hours: Optional[int] = typer.Option(
        None, "--lookback-hours", help="Hours before --as-of (default 72)"
    ),
    entities: Optional[str] = typer.Option(
        None, "--entities", help="Comma-separated entity ids; required unless --dry-run"
    ),
    feed: Optional[list[str]] = typer.Option(
        None, "--feed", help="RSS/Atom feed URL; repeat for more than one"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the due plan and write nothing"
    ),
    db: Optional[str] = typer.Option(
        None, "--db", help="SQLite path (default: from config)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Run every due source once against its rolling window.

    Only ``poll_plan(as_of)`` rows with ``due is True`` are selected, optionally
    narrowed by ``--source``. A real run requires ``--entities`` with at least
    one entity id, since every adapter fetches per entity; ``--dry-run`` may
    omit it to preview the plan. All selected adapters are built before the
    first run, so a missing provider key or unknown source leaves the store
    untouched. ``--dry-run`` reads the plan but constructs no adapter and
    writes nothing.
    """

    from .data.gdelt_enrich import ingest_window
    from .data.licensing import LicenseRefusal
    from .data.registry import SOURCE_NAMES, SourceUnavailable, build_source
    from .data.scheduler import IngestionScheduler

    stamp = _as_of_option(as_of)
    hours = 72 if lookback_hours is None else lookback_hours
    if hours < 1:
        raise typer.BadParameter("--lookback-hours must be a positive integer")
    wanted = _parse_entities(entities) if entities is not None else []

    selected_filter: Optional[set[str]] = None
    if source_filter:
        names: list[str] = []
        for raw in source_filter:
            key = raw.strip().lower()
            if key not in SOURCE_NAMES:
                raise typer.BadParameter(
                    f"unknown source {raw!r}; choose from {', '.join(SOURCE_NAMES)}"
                )
            if key not in names:
                names.append(key)
        selected_filter = set(names)

    if not dry_run and not wanted:
        raise typer.BadParameter("--entities is required unless --dry-run is used")

    first, last = ingest_window(stamp, hours)
    start_text = first.astimezone(timezone.utc).isoformat()
    end_text = last.astimezone(timezone.utc).isoformat()
    settings = load_settings()
    store = _open_store(db or settings.database)
    try:
        try:
            plan = IngestionScheduler(store).poll_plan(as_of=stamp)
        except SourceHealthError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        selected = [
            row
            for row in plan
            if row["due"] is True
            and (
                selected_filter is None
                or str(row["source"]).strip().lower() in selected_filter
            )
        ]
        if not selected:
            if as_json:
                _emit_json([])
            else:
                typer.echo("no sources due")
            return

        if dry_run:
            dry_rows = [
                {
                    "source": str(row["source"]),
                    "start": start_text,
                    "end": end_text,
                    "due": True,
                    "dry_run": True,
                }
                for row in selected
            ]
            if as_json:
                _emit_json(dry_rows)
            else:
                for row in dry_rows:
                    typer.echo(
                        f"{row['source']} start={row['start']} end={row['end']} "
                        f"due=true dry_run=true"
                    )
            return

        adapters: dict[str, object] = {}
        try:
            for row in selected:
                name = str(row["source"])
                try:
                    adapters[name] = build_source(name, settings, feeds=feed)
                except SourceUnavailable as exc:
                    raise typer.BadParameter(f"source {name!r}: {exc}") from exc
                except OSError as exc:
                    raise typer.BadParameter(
                        f"source {name!r}: cannot prepare the source cache: {exc}"
                    ) from exc
        except BaseException:
            for adapter in adapters.values():
                close = getattr(adapter, "close", None)
                if callable(close):
                    close()
            raise

        rows: list[dict[str, object]] = []
        remaining = dict(adapters)
        try:
            for row in selected:
                name = str(row["source"])
                adapter = remaining.pop(name)
                result = _ingest_once(
                    adapter,
                    store=store,
                    entities=wanted,
                    first=first,
                    last=last,
                    retries=3,
                    concurrency=1,
                    settings=settings,
                )
                if isinstance(result, LicenseRefusal):
                    rows.append(
                        {
                            "source": result.source,
                            "start": start_text,
                            "end": end_text,
                            "status": "refused",
                            "run_id": result.run_id,
                            "fetched": 0,
                            "stored": 0,
                            "failed": 0,
                            "dead_letters": 0,
                            "store_failed": 0,
                            "refused": True,
                            "refusal_code": result.code,
                        }
                    )
                    continue
                rows.append(
                    {
                        "source": result.source,
                        "start": start_text,
                        "end": end_text,
                        "status": (
                            "failed"
                            if result.store_failed
                            else "partial"
                            if result.failed
                            else "completed"
                        ),
                        "run_id": result.run_id,
                        "fetched": result.fetched,
                        "stored": result.stored,
                        "failed": result.failed,
                        "dead_letters": result.dead_letters,
                        "store_failed": result.store_failed,
                        "refused": False,
                    }
                )
        finally:
            for adapter in remaining.values():
                close = getattr(adapter, "close", None)
                if callable(close):
                    close()

        if as_json:
            _emit_json(rows)
        else:
            for row in rows:
                line = (
                    f"{row['source']} start={row['start']} end={row['end']} "
                    f"status={row['status']} run_id={row['run_id']} "
                    f"fetched={row['fetched']} stored={row['stored']} "
                    f"failed={row['failed']} dead_letters={row['dead_letters']} "
                    f"store_failed={row['store_failed']} "
                    f"refused={'true' if row['refused'] else 'false'}"
                )
                if row["refused"]:
                    line += f" refusal_code={row['refusal_code']}"
                typer.echo(line)

        if any(row["refused"] for row in rows):
            raise typer.Exit(code=3)
        if any(row["failed"] or row["store_failed"] for row in rows):
            raise typer.Exit(code=1)
    finally:
        store.close()


@macro_app.command("calendar")
def macro_calendar_command(
    start: str = typer.Option(..., "--from", help="First release date, inclusive (YYYY-MM-DD)"),
    end: str = typer.Option(..., "--to", help="Last release date, inclusive (YYYY-MM-DD)"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    series: Optional[list[str]] = typer.Option(
        None, "--series", help="Series expected in the range; each absent one gets a line"
    ),
    mode: str = typer.Option(
        "published", "--mode", help="published (world knowledge) or observed (ingested)"
    ),
    db: Optional[str] = typer.Option(None, help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Which macro releases were stored for a range, and where each value came from."""

    try:
        first = parse_release_date(start, label="--from")
        last = parse_release_date(end, label="--to")
    except MacroInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if first > last:
        typer.echo("error: --from must not be after --to", err=True)
        raise typer.Exit(code=2)

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        observations = load_macro_observations(store, as_of=stamp, mode=mode)
    except MacroInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    calendar = macro_calendar(
        observations,
        start=first,
        end=last,
        series=series or (),
    )
    if as_json:
        _emit_json(
            {
                "as_of": stamp.isoformat(),
                "from": first.isoformat(),
                "to": last.isoformat(),
                "mode": mode,
                "rows": [row.to_dict() for row in calendar.rows],
                "gaps": list(calendar.gaps),
            }
        )
        return
    for row in calendar.rows:
        typer.echo(
            f"{row.series_id} release_date={row.release_date} "
            f"period={row.period if row.period is not None else 'n/a'} "
            f"value={row.value:g} unit={row.unit or 'n/a'} "
            f"observation_id={row.observation_id}"
        )
    for gap in calendar.gaps:
        typer.echo(gap)


@macro_app.command("vintages")
def macro_vintages_command(
    series_id: str = typer.Argument(..., help="Macro series id, e.g. CPIAUCSL"),
    period: str = typer.Option(
        ..., "--period", help="Reference period (YYYY-MM-DD); a vintage chain is (series, period)"
    ),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    mode: str = typer.Option(
        "published", "--mode", help="published (world knowledge) or observed (ingested)"
    ),
    db: Optional[str] = typer.Option(None, help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """The revision history of one (series, period) as it was known at a point in time."""

    try:
        wanted = parse_release_date(period, label="--period")
    except MacroInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    stamp = _as_of_option(as_of)
    store = _open_store(db)
    known = store.connection.execute(
        "SELECT 1 FROM observation WHERE kind = ? AND entity_id = ? LIMIT 1",
        ("macro", series_id),
    ).fetchone()
    if known is None:
        typer.echo(f"error: unknown macro series {series_id}", err=True)
        raise typer.Exit(code=1)

    try:
        observations = load_macro_observations(
            store, as_of=stamp, series_id=series_id, mode=mode
        )
    except MacroInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    points = macro_vintages(observations, series_id=series_id, period=wanted)
    if not points:
        typer.echo(
            f"insufficient data — no vintages for {series_id} period={wanted} at or before "
            f"{stamp.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        )
        return
    value_in_force = points[-1].value
    if as_json:
        _emit_json(
            {
                "series_id": series_id,
                "period": wanted.isoformat(),
                "as_of": stamp.isoformat(),
                "mode": mode,
                "value_in_force": value_in_force,
                "vintages": [point.to_dict() for point in points],
            }
        )
        return
    for point in points:
        typer.echo(
            f"{point.series_id} published_at="
            f"{point.published_at.strftime('%Y-%m-%dT%H:%M:%SZ')} "
            f"period={point.period if point.period is not None else 'n/a'} "
            f"value={point.value:g} revision={point.render_revision()} "
            f"observation_id={point.observation_id}"
        )
    typer.echo(f"value_in_force={value_in_force:g}")


def _panel_input(input_path: Optional[Path], prices_path: Optional[Path]) -> Path:
    if (input_path is None) == (prices_path is None):
        raise typer.BadParameter("give exactly one of --input or --prices")
    return input_path if input_path is not None else prices_path  # type: ignore[return-value]


def _factor_specs(values: Sequence[str], transforms: Sequence[str]) -> list[FactorSpec]:
    pairs: list[tuple[str, str]] = []
    for value in values:
        if "=" not in value:
            raise typer.BadParameter(f"--factor must be name=series, got {value!r}")
        name, series = (part.strip() for part in value.split("=", 1))
        if not name or not series:
            raise typer.BadParameter(f"--factor must be name=series, got {value!r}")
        pairs.append((name, series))

    names = [name for name, _ in pairs]
    chosen: dict[str, str] = {}
    for value in transforms:
        if "=" not in value:
            raise typer.BadParameter(f"--transform must be name=diff|pct, got {value!r}")
        name, transform = (part.strip() for part in value.split("=", 1))
        if name not in names:
            raise typer.BadParameter(f"--transform names unknown factor {name!r}")
        chosen[name] = transform

    specs: list[FactorSpec] = []
    for name, series in pairs:
        try:
            specs.append(FactorSpec(name, series, chosen.get(name, "diff")))
        except MacroBetaInputError as exc:
            raise typer.BadParameter(str(exc)) from exc
    return specs


def _read_sector_file(path: Path) -> dict[str, str]:
    import csv

    try:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if not {"symbol", "sector"} <= set(reader.fieldnames or ()):
                raise typer.BadParameter("--sector-file must have symbol,sector columns")
            mapping: dict[str, str] = {}
            for line, row in enumerate(reader, start=2):
                symbol = str(row.get("symbol") or "").strip()
                sector = str(row.get("sector") or "").strip()
                if not symbol or not sector:
                    raise typer.BadParameter(
                        f"--sector-file line {line}: symbol and sector are required"
                    )
                if symbol in mapping:
                    raise typer.BadParameter(
                        f"--sector-file line {line}: duplicate symbol {symbol!r}"
                    )
                mapping[symbol] = sector
    except OSError as exc:
        raise typer.BadParameter(f"--sector-file: cannot read {path}: {exc}") from exc
    if not mapping:
        raise typer.BadParameter("--sector-file has no rows")
    return mapping


def _beta_text(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:.10f}"


@macro_app.command("betas")
def macro_betas_command(
    input_path: Optional[Path] = typer.Option(
        None, "--input", help="Long panel CSV with date,symbol,close,volume"
    ),
    prices_path: Optional[Path] = typer.Option(
        None, "--prices", help="Alias for --input (give exactly one)"
    ),
    factor: list[str] = typer.Option(
        ..., "--factor", help="name=series_id (repeatable), e.g. rates=DGS10"
    ),
    transform: list[str] = typer.Option(
        [], "--transform", help="name=diff|pct (repeatable); default diff"
    ),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    window: int = typer.Option(126, "--window", help="Sessions in the estimate window"),
    min_observations: int = typer.Option(
        60, "--min-observations", help="Minimum common sessions before a beta is reported"
    ),
    max_staleness_days: int = typer.Option(
        10, "--max-staleness-days", help="Flag a factor whose latest release is older"
    ),
    mode: str = typer.Option(
        "published", "--mode", help="published (world knowledge) or observed (ingested)"
    ),
    sector_file: Optional[Path] = typer.Option(
        None, "--sector-file", help="CSV with symbol,sector columns"
    ),
    db: Optional[str] = typer.Option(None, help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Point-in-time factor betas for panel entities and explicitly mapped sectors."""

    panel_path = _panel_input(input_path, prices_path)
    stamp = _as_of_option(as_of)
    specs = _factor_specs(factor, transform)
    try:
        config = MacroBetaConfig(
            window=window,
            min_observations=min_observations,
            max_staleness_days=max_staleness_days,
        )
    except MacroBetaInputError as exc:
        raise typer.BadParameter(str(exc)) from exc
    sector_of = _read_sector_file(sector_file) if sector_file is not None else None
    try:
        prices, _volumes = load_panel_csv(panel_path)
    except FactorInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    store = _open_store(db)
    for spec in specs:
        known = store.connection.execute(
            "SELECT 1 FROM observation WHERE kind = ? AND entity_id = ? LIMIT 1",
            ("macro", spec.series_id),
        ).fetchone()
        if known is None:
            typer.echo(f"error: unknown macro series {spec.series_id}", err=True)
            raise typer.Exit(code=3)

    try:
        series = load_factor_series(store, specs, as_of=stamp, mode=mode)
    except MacroBetaSeriesMissing as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except MacroBetaInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    try:
        report = macro_betas(
            prices,
            series,
            as_of=stamp,
            factors=specs,
            config=config,
            sector_of=sector_of,
        )
    except MacroBetaInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except MacroBetaDataError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    for warning in report.warnings:
        typer.echo(f"warning: {warning}", err=True)

    payload = report.to_dict()
    if as_json:
        _emit_json(payload)
    else:
        for row in report.rows:
            typer.echo(
                f"{row.kind} {row.name} {row.factor} beta={_beta_text(row.beta)} "
                f"t={_beta_text(row.t)} r2={_beta_text(row.r2)} n={row.n} "
                f"status={row.status} stale={str(row.stale).lower()}"
            )
        typer.echo(f"beta_hash {payload['beta_hash']}")
    estimable = sum(1 for row in report.rows if row.status == STATUS_OK)
    if estimable == 0:
        typer.echo(
            f"error: no estimable rows: 0 of {len(report.rows)} "
            f"(need n >= {config.min_observations} common sessions per row)",
            err=True,
        )
        raise typer.Exit(code=3)


@eval_app.command("investorbench")
def eval_investorbench(
    dataset: Path = typer.Option(
        ..., "--dataset", help="Local dataset JSON; benchmark content is never committed"
    ),
    limit: int = typer.Option(
        DEFAULT_LIMIT, "--limit", help="First N items in the dataset's released order"
    ),
    arm: str = typer.Option(
        "gold", "--arm", help="gold (dataset self-check) or baseline (majority answer)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Score an operator-supplied InvestorBench file over the documented subset."""

    try:
        report = evaluate_investorbench(dataset, arm=arm, limit=limit)
    except FinanceBenchError as exc:
        typer.echo(f"error [investorbench]: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        _emit_json(report)
    else:
        typer.echo(
            f"arm={report['arm']} dataset={report['dataset']} limit={report['limit']} "
            f"n={report['n']} correct={report['correct']} "
            f"accuracy={report['accuracy']:.4f} excluded={report['excluded']} "
            f"derived_ids={report['derived_ids']}"
        )
        typer.echo("items: " + ", ".join(report["id_list"]))


@hierarchical_app.command("fit")
def forecast_hierarchical_fit(
    dataset: str = typer.Option(..., "--dataset", help="Dataset JSON path"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    out: str = typer.Option(..., "--out", help="Artifact JSON path"),
    tau: float = typer.Option(hierarchical.DEFAULT_TAU, "--tau", help="Offset prior sd"),
    as_json: bool = typer.Option(False, "--json", help="Emit the artifact"),
) -> None:
    """Fit the pooled model on the rows whose outcomes existed at --as-of."""

    try:
        rows = hierarchical.load_dataset(dataset)
        stamp = _stamp_option(as_of)
        hierarchical.ensure_not_future(stamp)
        model = hierarchical.fit(rows, stamp, tau=tau)
        payload = hierarchical.to_payload(model)
        hierarchical.write_artifact(payload, out)
    except hierarchical.HierarchicalError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"n_training={model.n_training} entities={len(model.levels['entity'])} "
        f"digest={payload['digest'][:16]}"
    )


@hierarchical_app.command("predict")
def forecast_hierarchical_predict(
    model: str = typer.Option(..., "--model", help="Artifact JSON path"),
    input_path: str = typer.Option(..., "--input", help="Probes JSON path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print the posterior median and the 90% interval for each probe."""

    try:
        loaded = hierarchical.read_artifact(model)
        probes = hierarchical.load_probes(input_path)
        results = hierarchical.predict(loaded, probes)
    except hierarchical.HierarchicalError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    if as_json:
        _emit_json(results)
        return
    for result in results:
        seen = all(
            (
                result["entity_seen"],
                result["sector_seen"],
                result["regime_seen"],
            )
        )
        low, high = result["ci90"]
        typer.echo(
            f"{result['entity']} {result['sector']} {result['regime']} "
            f"p={result['p_up']:.6f} ci90=[{low:.6f},{high:.6f}] "
            f"sd={result['sd']:.6f} seen={'yes' if seen else 'no'}"
        )


@hierarchical_app.command("walk-forward")
def forecast_hierarchical_walk_forward(
    dataset: str = typer.Option(..., "--dataset", help="Dataset JSON path"),
    probes: str = typer.Option(..., "--probes", help="Probes JSON path"),
    dates: str = typer.Option(..., "--dates", help="JSON list of timestamps"),
    out: str = typer.Option(..., "--out", help="JSONL output path"),
    tau: float = typer.Option(hierarchical.DEFAULT_TAU, "--tau", help="Offset prior sd"),
) -> None:
    """Refit at each date and write one JSONL line per (as_of, probe) pair."""

    try:
        rows = hierarchical.load_dataset(dataset)
        probe_rows = hierarchical.load_probes(probes)
        days = hierarchical.load_dates(dates)
        lines = hierarchical.walk_forward(rows, probe_rows, days, tau=tau)
        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "".join(
                json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n"
                for line in lines
            ),
            encoding="utf-8",
        )
    except hierarchical.HierarchicalError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    typer.echo(f"wrote {len(lines)} lines to {out}")


@fundamentals_app.command("quality")
def fundamentals_quality(
    entity_id: str = typer.Argument(..., help="Entity id, e.g. a CIK"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    periods: int = typer.Option(4, "--periods", help="Maximum quarterly periods"),
    db: Optional[str] = typer.Option(None, help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Net margin, margin stability, and restatement flags as filed."""

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    observations = store.query_observations_as_of(entity_id, stamp, ObservationKind.fundamental)
    if not observations:
        typer.echo(
            "error: insufficient data — no fundamental observation filed at or "
            f"before {stamp.date().isoformat()} for {entity_id}",
            err=True,
        )
        raise typer.Exit(code=3)

    try:
        analysis = analyze_margins(observations, as_of=stamp, periods=periods)
        stability = margin_stability(analysis.periods)
        cash_rows = cash_quality(
            observations, as_of=stamp, periods=analysis.periods
        )
        result = EarningsQuality(
            entity_id=entity_id,
            as_of=stamp,
            periods=analysis.periods,
            excluded=analysis.excluded,
            total_periods=analysis.total_periods,
            stability=stability,
            restatements=tuple(restatements(observations, as_of=stamp)),
            cash_quality=cash_rows,
            cfo_coverage=cfo_coverage(cash_rows),
        )
    except EarningsInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except EarningsDataError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    if as_json:
        _emit_json(result.to_dict())
    else:
        cash_by_period = {row.period_end: row for row in result.cash_quality}
        for period in result.periods:
            cash = cash_by_period.get(period.period_end)
            cfo = "n/a" if cash is None or cash.operating_cash_flow is None else f"{cash.operating_cash_flow:.6f}"
            accruals = "n/a" if cash is None or cash.accruals is None else f"{cash.accruals:.6f}"
            conversion = (
                "n/a"
                if cash is None or cash.cash_conversion is None
                else f"{cash.cash_conversion:.7f}"
            )
            typer.echo(
                f"{period.period_end.isoformat()} "
                f"revenue {period.revenue:.6f} net_income {period.net_income:.6f} "
                f"margin {period.margin:.7f} obs {period.observation_id} "
                f"filed {period.filed.isoformat()} "
                f"cfo {cfo} accruals {accruals} cash_conversion {conversion}"
            )
        suffix = (
            f"on {len(result.periods)} periods"
            if not result.excluded
            else f"on {len(result.periods)} of {result.total_periods} periods"
        )
        typer.echo(
            f"margin_stability {result.stability:.8f} {suffix} "
            f"cfo_coverage {result.cfo_coverage}"
        )
        if result.restatements:
            for item in result.restatements:
                percent = "n/a" if item.pct_delta is None else f"{item.pct_delta:.4f}%"
                typer.echo(
                    f"{item.concept} {item.period_end.isoformat()} "
                    f"{item.first_value} -> {item.latest_value} "
                    f"({item.delta}, {percent}) "
                    f"filed {item.first_filed.isoformat()} -> "
                    f"{item.latest_filed.isoformat()} "
                    f"obs {item.first_obs_id} -> {item.latest_obs_id}"
                )
        else:
            typer.echo(f"no restatements filed at or before {stamp.date().isoformat()}")
        for missing in result.excluded:
            typer.echo(f"excluded {missing.period_end.isoformat()} {missing.reason}")
        typer.echo(
            f"fundamentals {entity_id} as_of "
            f"{stamp.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} "
            f"quality_hash {quality_hash(result)}"
        )

    if result.excluded:
        first = result.excluded[0]
        typer.echo(
            f"error: insufficient data — {first.reason} for {entity_id} "
            f"{first.period_end.isoformat()}",
            err=True,
        )
        raise typer.Exit(code=3)


@features_app.callback(invoke_without_command=True)
def features_root(
    ctx: typer.Context,
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Read clock for the catalog view (default: now)"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List the feature catalog; the subcommands read one feature or its SLOs."""

    if ctx.invoked_subcommand is not None:
        return

    from .analysis.feature_catalog import CatalogError, FeatureCatalog

    stamp = _as_of_option(as_of) if as_of is not None else datetime.now(timezone.utc)
    try:
        catalog = FeatureCatalog(_open_store(db)).catalog(stamp)
    except CatalogError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json(
            {
                "as_of": catalog["as_of"],
                "features": catalog["entries"],
                "hidden": catalog["hidden"],
                "catalog_hash": catalog["catalog_hash"],
            }
        )
        return
    for entry in catalog["entries"]:
        typer.echo(f"{entry['name']} {entry['version']} owner={entry['owner']}")
    typer.echo(
        f"features {len(catalog['entries'])} hidden {catalog['hidden']} "
        f"catalog_hash {catalog['catalog_hash']}"
    )


@features_app.command("slo")
def features_slo(
    policy: Path = typer.Option(..., "--policy", help="Drift policy JSON"),
    input_path: Path = typer.Option(
        ..., "--input", help="Rows CSV with feature,version,entity_id,as_of,value"
    ),
    as_of: str = typer.Option(..., "--as-of", help="Reporting clock and window bound"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Evaluate feature drift, coverage, and freshness against a policy."""

    stamp = _as_of_option(as_of)
    try:
        drift_policy, policy_hash = load_policy(policy)
        rows = load_rows_csv(input_path)
        report = evaluate(rows, drift_policy, as_of=stamp)
    except DriftPolicyError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except DriftInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except DriftDataError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    if as_json:
        _emit_json(report.to_dict())
    else:
        for pair in report.pairs:
            typer.echo(metric_line(pair))
        for line in blocked_lines(report):
            typer.echo(line)
        typer.echo(f"policy {policy} sha256={policy_hash}")
        typer.echo(f"as_of {iso_z(report.as_of)}")
        for pair in report.pairs:
            typer.echo(
                f"window {pair.feature} {pair.version} "
                f"baseline {iso_z(pair.baseline_as_of)} n={pair.baseline_count} "
                f"current {iso_z(pair.current_as_of)} n={pair.current_count}"
            )
        typer.echo(f"drift_hash {drift_hash(report)}")

    if report.breached:
        raise typer.Exit(code=3)


def _features_payload(path: Path) -> dict[str, Any]:
    """Read the declared feature vector that ``features materialize`` stores."""

    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise typer.BadParameter(f"--features: cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"--features: not valid JSON: {exc}") from exc
    if not isinstance(body, dict) or not body:
        raise typer.BadParameter(
            "--features must be a non-empty JSON object of name -> value"
        )
    return body


def _pair_options(
    values: Optional[list[str]], option: str
) -> Optional[list[tuple[str, str]]]:
    """Parse repeatable ``SYMBOL=NAME`` pairs; a bare value keeps the symbol."""

    if not values:
        return None
    from .memory.entities import EntityIdError, check_entity_id

    pairs: list[tuple[str, str]] = []
    for raw in values:
        symbol, _, label = raw.partition("=")
        symbol = symbol.strip()
        label = label.strip() or symbol
        if not symbol:
            raise typer.BadParameter(f"{option}: expected SYMBOL or SYMBOL=NAME")
        try:
            symbol = check_entity_id(symbol, label=f"{option} symbol")
        except EntityIdError as exc:
            raise typer.BadParameter(str(exc)) from exc
        pairs.append((symbol, label))
    return pairs


def _symbols_option(value: Optional[str], option: str) -> Optional[list[str]]:
    if value is None:
        return None
    from .memory.entities import EntityIdError, check_entity_id

    symbols: list[str] = []
    for raw in value.split(","):
        symbol = raw.strip()
        if not symbol:
            continue
        try:
            symbol = check_entity_id(symbol, label=f"{option} symbol")
        except EntityIdError as exc:
            raise typer.BadParameter(str(exc)) from exc
        if symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        raise typer.BadParameter(f"{option} needs at least one symbol")
    return symbols


@features_app.command("materialize")
def features_materialize(
    entity_id: str = typer.Option(..., "--entity-id", help="Entity the vector is about"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time stamp of the vector"),
    features: Optional[Path] = typer.Option(
        None, "--features", help="Declared feature JSON object"
    ),
    from_store: bool = typer.Option(
        False,
        "--from-store",
        help="Compute the vector from observations already stored at --as-of",
    ),
    benchmark: Optional[str] = typer.Option(
        None, "--benchmark", help="Benchmark symbol for relative strength (default SPY)"
    ),
    market: Optional[str] = typer.Option(
        None, "--market", help="Market MIC for panel:market (default XNYS)"
    ),
    universe: Optional[str] = typer.Option(
        None,
        "--universe",
        help="Comma-separated symbols whose breadth the market vector measures",
    ),
    sector: Optional[list[str]] = typer.Option(
        None, "--sector", help="SYMBOL=NAME for the sector map; repeatable"
    ),
    index: Optional[list[str]] = typer.Option(
        None, "--index", help="SYMBOL=LABEL for market levels; repeatable"
    ),
    version: str = typer.Option("v1", "--version", help="Feature-set version"),
    source_hash: str = typer.Option(
        "", "--source-hash", help="Digest of the input snapshot the vector came from"
    ),
    allow_revision: bool = typer.Option(
        False,
        "--allow-revision",
        help="Explicitly overwrite a different vector already stored at this as-of",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Store one feature vector, either declared or computed from the store.

    ``--features FILE`` stores a vector the operator already computed.
    ``--from-store`` is the bridge from ingestion to the console: it builds
    ``panel:market``, ``panel:sector`` or a stock vector out of the price rows
    visible at ``--as-of``. The panel ids are only meaningful with
    ``--from-store``, because no JSON file can know which rows were ingested.
    """

    from .analysis.bars import IntradayGrainError
    from .analysis.feature_store import FeatureConflict, FeatureStore
    from .analysis.panel_features import (
        MARKET_PANEL_ENTITY,
        build_features,
        materialize_build,
    )
    from .memory.entities import EntityIdError

    stamp = _as_of_option(as_of)
    if market is not None and (
        not from_store or entity_id != MARKET_PANEL_ENTITY
    ):
        raise typer.BadParameter(
            "--market is only valid with --from-store and --entity-id panel:market"
        )
    if from_store and features is not None:
        raise typer.BadParameter("--features and --from-store are mutually exclusive")
    if not from_store and features is None:
        raise typer.BadParameter(
            "pass --features FILE, or --from-store to compute from observations"
        )
    if from_store and source_hash:
        raise typer.BadParameter(
            "--source-hash is derived from the visible observations with --from-store"
        )

    feature_store = FeatureStore(_open_store(db))
    if from_store:
        try:
            build = build_features(
                feature_store.store,
                entity_id,
                stamp,
                benchmark=benchmark,
                universe=_symbols_option(universe, "--universe"),
                indices=_pair_options(index, "--index"),
                sectors=_pair_options(sector, "--sector"),
                market=market if market is not None else "XNYS",
            )
        except EntityIdError as exc:
            typer.echo(f"error [entity-id]: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        except IntradayGrainError as exc:
            typer.echo(f"error [intraday-grain]: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        except ValueError as exc:
            typer.echo(f"error [features]: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        body = build.features
        resolved_source = build.source_hash()
        try:
            digest = materialize_build(
                feature_store,
                entity_id,
                stamp,
                build,
                version=version,
                allow_revision=allow_revision,
            )
        except FeatureConflict as exc:
            typer.echo(f"error [conflict]: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        except EntityIdError as exc:
            typer.echo(f"error [entity-id]: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    else:
        if features is None:  # guarded above; narrows the type for the checker
            raise typer.BadParameter("--features FILE is required without --from-store")
        body = _features_payload(features)
        resolved_source = source_hash
        try:
            digest = feature_store.materialize(
                entity_id,
                stamp,
                body,
                version=version,
                source_hash=source_hash,
                allow_revision=allow_revision,
            )
        except (EntityIdError, FeatureConflict) as exc:
            kind = "entity-id" if isinstance(exc, EntityIdError) else "conflict"
            typer.echo(f"error [{kind}]: {exc}", err=True)
            raise typer.Exit(code=1) from exc

    normalised = stamp.astimezone(timezone.utc).isoformat()
    with feature_store.store.locked():
        row = feature_store.store.connection.execute(
            "SELECT computed_at FROM feature_value "
            "WHERE entity_id = ? AND as_of = ? AND version = ? LIMIT 1",
            (entity_id, normalised, version),
        ).fetchone()
    payload = {
        "as_of": normalised,
        "version": version,
        "features_hash": digest,
        "source_hash": resolved_source,
        "computed_at": row["computed_at"] if row else "",
    }
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"materialized {entity_id} as_of {payload['as_of']} version {version} "
        f"features_hash {digest} source_hash {resolved_source or '-'} "
        f"names {len(body)}"
    )


@features_app.command("show")
def features_show(
    entity_id: str = typer.Option(..., "--entity-id", help="Entity to read"),
    as_of: str = typer.Option(..., "--as-of", help="Read at this point in time"),
    version: str = typer.Option("v1", "--version", help="Feature-set version"),
    names: Optional[str] = typer.Option(
        None, "--names", help="Comma-separated feature names to restrict the read"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print one materialized vector with its hashes and as-of stamp."""

    from .analysis.feature_store import FeatureStore

    stamp = _as_of_option(as_of)
    wanted = [name.strip() for name in names.split(",") if name.strip()] if names else None
    feature_store = FeatureStore(_open_store(db))
    snapshot = feature_store.snapshot(entity_id, stamp, names=wanted, version=version)
    if snapshot is None:
        typer.echo(
            f"not found: {entity_id} at {stamp.isoformat()} version {version}",
            err=True,
        )
        raise typer.Exit(code=1)
    if wanted:
        missing = [name for name in wanted if name not in snapshot["features"]]
        if missing:
            typer.echo(
                f"not found: {', '.join(missing)} for {entity_id} "
                f"at {stamp.isoformat()} version {version}",
                err=True,
            )
            raise typer.Exit(code=1)
    payload = {
        "as_of": snapshot["as_of"],
        "version": version,
        "features": snapshot["features"],
        "features_hash": snapshot["features_hash"],
        "source_hash": snapshot["source_hash"],
    }
    if as_json:
        _emit_json(payload)
        return
    for name in sorted(payload["features"]):
        typer.echo(f"{name} {json.dumps(payload['features'][name], sort_keys=True)}")
    typer.echo(f"features_hash {payload['features_hash']}")
    typer.echo(f"source_hash {payload['source_hash'] or '-'}")
    typer.echo(f"as_of {payload['as_of']}")


@features_app.command("history")
def features_history(
    entity_id: str = typer.Option(..., "--entity-id", help="Entity to read"),
    name: str = typer.Option(..., "--name", help="Feature name"),
    as_of: str = typer.Option(..., "--as-of", help="Return rows at or before this instant"),
    version: str = typer.Option("v1", "--version", help="Feature-set version"),
    limit: int = typer.Option(100, "--limit", help="Maximum number of rows"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print the materialization history of one feature, newest first."""

    from .analysis.feature_store import FeatureStore

    stamp = _as_of_option(as_of)
    feature_store = FeatureStore(_open_store(db))
    rows = feature_store.history(
        entity_id, name, version=version, limit=limit, as_of=stamp
    )
    if not rows:
        typer.echo(
            f"not found: {entity_id} {name} at {stamp.isoformat()} version {version}",
            err=True,
        )
        raise typer.Exit(code=1)
    if as_json:
        _emit_json(rows)
        return
    for row in rows:
        typer.echo(
            f"{row['as_of']} {json.dumps(row['value'], sort_keys=True)} "
            f"features_hash={row['features_hash']} "
            f"source_hash={row['source_hash'] or '-'}"
        )


@features_app.command("catalog")
def features_catalog(
    as_of: str = typer.Option(..., "--as-of", help="Read clock for the catalog view"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List the feature catalog as it stood at a point in time."""

    from .analysis.feature_catalog import CatalogError, FeatureCatalog

    stamp = _as_of_option(as_of)
    catalog = FeatureCatalog(_open_store(db))
    try:
        payload = catalog.catalog(stamp)
    except CatalogError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json(payload)
        return
    for entry in payload["entries"]:
        typer.echo(
            f"{entry['name']} {entry['version']} owner={entry['owner']} "
            f"slo={entry['freshness_slo_seconds']}s "
            f"last_computed_at={entry['last_computed_at'] or '-'} "
            f"stale={'yes' if entry['stale'] else 'no'}"
        )
    typer.echo(
        f"entries {len(payload['entries'])} hidden {payload['hidden']} "
        f"catalog_hash {payload['catalog_hash']}"
    )


@features_app.command("entry")
def features_entry(
    name: str = typer.Argument(..., help="Feature name"),
    version: str = typer.Option("v1", "--version", help="Feature-set version"),
    as_of: str = typer.Option(..., "--as-of", help="Read clock for this entry"),
    require_fresh: bool = typer.Option(
        False, "--require-fresh", help="Fail when the feature is older than its SLO"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print one catalog entry; unknown, deprecated and stale are typed refusals."""

    from .analysis.feature_catalog import CatalogError, CatalogInputError, FeatureCatalog

    stamp = _as_of_option(as_of)
    catalog = FeatureCatalog(_open_store(db))
    try:
        entry = catalog.show(name, stamp, version=version, require_fresh=require_fresh)
    except CatalogInputError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except CatalogError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    if as_json:
        _emit_json(entry)
        return
    typer.echo(f"name {entry['name']} version {entry['version']}")
    typer.echo(f"description {entry['description']}")
    typer.echo(f"owner {entry['owner']}")
    typer.echo(f"freshness_slo {entry['freshness_slo_seconds']}s")
    typer.echo(f"last_computed_at {entry['last_computed_at'] or '-'}")
    typer.echo(f"stale {'yes' if entry['stale'] else 'no'}")
    for source in entry["lineage"]:
        typer.echo(f"lineage {json.dumps(source, sort_keys=True)}")


@features_app.command("promote")
def features_promote(
    feature: str = typer.Option(..., "--feature", help="Catalog feature name"),
    version: str = typer.Option(..., "--version", help="Feature-set version"),
    policy: Path = typer.Option(..., "--policy", help="Drift policy JSON"),
    as_of: str = typer.Option(..., "--as-of", help="Reporting clock and window bound"),
    apply: bool = typer.Option(
        False, "--apply", help="Record a promoted row when the gate passes"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Run the drift SLO gate over materialized values and optionally promote."""

    from .analysis.feature_catalog import CatalogError
    from .analysis.feature_promotion import FeaturePromotion, PromotionConflict

    stamp = _as_of_option(as_of)
    try:
        drift_policy, policy_hash = load_policy(policy)
    except DriftPolicyError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    promotions = FeaturePromotion(_open_store(db))
    try:
        verdict = promotions.evaluate(
            feature,
            version,
            drift_policy,
            as_of=stamp,
            policy_path=str(policy),
            policy_sha256=policy_hash,
        )
    except CatalogError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except DriftDataError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except DriftInputError as exc:
        # Store rows are the caller's data, not a bad CLI argument; a row shape
        # or policy/universe mismatch is a domain refusal (exit 3).
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    if verdict.breached:
        if as_json:
            _emit_json(verdict.to_dict())
        else:
            for line in blocked_lines(verdict.report):
                typer.echo(line)
            typer.echo("decision: blocked")
            typer.echo("breached: true")
        raise typer.Exit(code=3)

    if not apply:
        if as_json:
            _emit_json(verdict.to_dict())
        else:
            typer.echo("decision: would_promote")
        return

    try:
        record = promotions.record(verdict)
    except PromotionConflict as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    if as_json:
        _emit_json(record)
        return
    for field in (
        "id",
        "feature",
        "version",
        "decision",
        "as_of",
        "policy_path",
        "policy_sha256",
        "drift_hash",
        "recorded_at",
        "record_hash",
    ):
        typer.echo(f"{field}: {record[field]}")


@features_app.command("promotions")
def features_promotions(
    feature: Optional[str] = typer.Option(
        None, "--feature", help="Only list rows for this feature"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List recorded feature promotions ordered by as_of, feature and version."""

    from .analysis.feature_promotion import FeaturePromotion

    records = FeaturePromotion(_open_store(db)).list_promotions(feature=feature)
    if as_json:
        _emit_json(records)
        return
    for record in records:
        typer.echo(
            f"{record['as_of']} {record['feature']} {record['version']} "
            f"decision={record['decision']} id={record['id']} "
            f"policy_path={record['policy_path']} "
            f"policy_sha256={record['policy_sha256']} "
            f"drift_hash={record['drift_hash']} "
            f"recorded_at={record['recorded_at']} "
            f"record_hash={record['record_hash']}"
        )


@risk_app.command("write")
def risk_write(
    file: Path = typer.Option(..., "--file", help="Risk card JSON path"),
    expect_digest: Optional[str] = typer.Option(
        None,
        "--expect-digest",
        help="Current digest required to replace a different card",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Validate and persist a model risk card without a silent overwrite."""

    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        typer.echo(f"risk: card not found: {file}", err=True)
        raise typer.Exit(code=1) from exc
    except json.JSONDecodeError as exc:
        typer.echo(f"risk: card is not valid JSON: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if not isinstance(payload, dict):
        typer.echo("risk: card must be a JSON object", err=True)
        raise typer.Exit(code=1)
    try:
        card = RiskCard.from_dict(payload)
        record = RiskStore().save(card, expected_digest=expect_digest)
    except (RiskError, KeyError, TypeError) as exc:
        typer.echo(f"risk: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(record.card.to_dict())
        return
    typer.echo(
        f"wrote {card.artifact_id} digest={card.digest} version={card.version} "
        f"approvals={len(record.approvals)}"
    )


@risk_app.command("approve")
def risk_approve(
    artifact_id: str = typer.Argument(..., help="Model artifact id"),
    reviewer: str = typer.Option(..., "--reviewer", help="Reviewer identity"),
    decision: str = typer.Option(..., "--decision", help="approve or reject"),
    rationale: str = typer.Option(..., "--rationale", help="Why this decision"),
    as_of: str = typer.Option(..., "--as-of", help="Approval timestamp"),
    approval_id: Optional[str] = typer.Option(
        None, "--approval-id", help="Explicit approval id"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Append an approval or rejection to a model card's audit chain."""

    stamp = _as_of_option(as_of)
    try:
        record = RiskStore().approve(
            artifact_id,
            reviewer=reviewer,
            decision=decision,
            rationale=rationale,
            as_of=stamp,
            approval_id=approval_id,
        )
    except RiskError as exc:
        typer.echo(f"risk: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(record.to_dict())
        return
    latest = record.approvals[-1]
    typer.echo(
        f"{artifact_id} decision={latest.decision} reviewer={latest.reviewer} "
        f"as_of={latest.as_of.isoformat()} digest={latest.digest} "
        f"chain={len(record.approvals)}"
    )


@risk_app.command("verify")
def risk_verify(
    artifact_id: str = typer.Argument(..., help="Model artifact id"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Check a stored card and its approval chain, naming a broken entry."""

    ok, errors, digest = RiskStore().verify(artifact_id)
    if as_json:
        _emit_json(
            {
                "artifact_id": artifact_id,
                "ok": ok,
                "errors": list(errors),
                "digest": digest,
            }
        )
        if not ok:
            raise typer.Exit(code=1)
        return
    if not ok:
        for message in errors:
            typer.echo(f"risk: {message}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"ok {artifact_id} digest={digest}")


# ---------------------------------------------------------------------------
# Paper portfolio (#65)
# ---------------------------------------------------------------------------

_PORTFOLIO_LIMIT_FIELDS = (
    "max_position_weight",
    "max_sector_weight",
    "max_gross_exposure",
    "max_drawdown",
    "min_cash_weight",
)


def _portfolio_ledger(store: Any):
    from .portfolio.ledger import PortfolioLedger

    return PortfolioLedger(store)


def _portfolio_json_map(path: Path, label: str) -> dict[str, float]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"{label}: file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{label}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise typer.BadParameter(f"{label}: must be a JSON object")
    result: dict[str, float] = {}
    for key, value in payload.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise typer.BadParameter(f"{label}: {key} must be a number")
        result[str(key)] = float(value)
    return result


def _portfolio_string_map(path: Path, label: str) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"{label}: file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{label}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise typer.BadParameter(f"{label}: must be a JSON object")
    return {str(key): str(value) for key, value in payload.items()}


def _print_portfolio_state(state: Any) -> None:
    typer.echo(
        f"account={state.account_id} currency={state.currency} "
        f"as_of={state.as_of.isoformat()}"
    )
    for symbol, position in sorted(state.positions.items()):
        mark = "none" if position.mark is None else f"{position.mark:.6f}"
        typer.echo(
            f"{symbol} quantity={position.quantity} "
            f"avg_cost={position.avg_cost:.6f} mark={mark} "
            f"priced={'yes' if position.priced else 'no'}"
        )
    typer.echo(
        f"cash={state.cash:.6f} nav={state.nav:.6f} "
        f"high_water_mark={state.high_water_mark:.6f} "
        f"drawdown={state.drawdown:.12f} state_hash={state.state_hash}"
    )
    if state.report_currency is not None:
        typer.echo(
            f"report_currency={state.report_currency} "
            f"nav_report={state.nav_report:.6f} "
            f"cash_report={state.cash_report:.6f}"
        )
    if state.unpriced:
        typer.echo("unpriced=" + ",".join(state.unpriced))


@portfolio_app.command("init")
def portfolio_init(
    account: str = typer.Argument(..., help="Account id"),
    cash: float = typer.Option(..., "--cash", help="Opening cash"),
    as_of: str = typer.Option(..., "--as-of", help="Opening timestamp"),
    currency: str = typer.Option("USD", "--currency", help="Account currency"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Open a paper account at an explicit point in time."""

    from .portfolio.ledger import PortfolioError

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        state = _portfolio_ledger(store).open_account(
            account, as_of=stamp, opening_cash=cash, currency=currency
        )
    except PortfolioError as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(state.to_dict())
        return
    _print_portfolio_state(state)


@portfolio_app.command("fill")
def portfolio_fill(
    account: str = typer.Argument(..., help="Account id"),
    symbol: str = typer.Argument(..., help="Symbol"),
    side: str = typer.Argument(..., help="buy or sell"),
    quantity: int = typer.Argument(..., help="Whole shares"),
    price: float = typer.Option(..., "--price", help="Fill price"),
    source: str = typer.Option(..., "--source", help="Where the fill came from"),
    fees: float = typer.Option(0.0, "--fees", help="Absolute fees, not bps"),
    as_of: str = typer.Option(..., "--as-of", help="Fill timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Record a paper fill; long-only, so a sell cannot open a short."""

    from .portfolio.ledger import PortfolioError

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        state = _portfolio_ledger(store).record_fill(
            account,
            as_of=stamp,
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            fees=fees,
            source=source,
        )
    except PortfolioError as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(state.to_dict())
        return
    _print_portfolio_state(state)


@portfolio_app.command("mark")
def portfolio_mark(
    account: str = typer.Argument(..., help="Account id"),
    symbol: str = typer.Argument(..., help="Symbol"),
    price: float = typer.Option(..., "--price", help="Mark price"),
    source: str = typer.Option(..., "--source", help="Where the mark came from"),
    as_of: str = typer.Option(..., "--as-of", help="Mark timestamp"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Record an explicit valuation; without one a position stays unpriced."""

    from .portfolio.ledger import PortfolioError

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        state = _portfolio_ledger(store).record_mark(
            account, as_of=stamp, symbol=symbol, price=price, source=source
        )
    except PortfolioError as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(state.to_dict())
        return
    _print_portfolio_state(state)


@portfolio_app.command("show")
def portfolio_show(
    account: str = typer.Argument(..., help="Account id"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    report_currency: Optional[str] = typer.Option(
        None, "--report-currency", help="Report currency code, e.g. HKD"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Replay the ledger at or before --as-of."""

    from .data.fx import FxError
    from .portfolio.ledger import PortfolioError

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        state = _portfolio_ledger(store).state(
            account, as_of=stamp, report_currency=report_currency
        )
    except PortfolioError as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except FxError as exc:
        typer.echo(f"portfolio: error [{exc.code}]: {exc.detail}", err=True)
        raise typer.Exit(code=3) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(state.to_dict())
        return
    _print_portfolio_state(state)


@portfolio_app.command("history")
def portfolio_history(
    account: str = typer.Argument(..., help="Account id"),
    as_of: str = typer.Option(..., "--as-of", help="Terminal point-in-time timestamp"),
    report_currency: Optional[str] = typer.Option(
        None, "--report-currency", help="Report currency code, e.g. HKD"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
    as_csv: bool = typer.Option(False, "--csv", help="Emit RFC4180 CSV"),
) -> None:
    """Export the NAV series at ledger event cuts plus --as-of."""

    from io import StringIO

    from .data.fx import FxError
    from .portfolio.ledger import PortfolioError

    if as_json and as_csv:
        raise typer.BadParameter("--json and --csv are mutually exclusive")
    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        payload = _portfolio_ledger(store).history(
            account, as_of=stamp, report_currency=report_currency
        )
    except PortfolioError as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except FxError as exc:
        typer.echo(f"portfolio: error [{exc.code}]: {exc.detail}", err=True)
        raise typer.Exit(code=3) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(payload)
        return
    report_active = "report_currency" in payload
    if as_csv:
        buffer = StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        header = [
            "as_of",
            "cash",
            "nav",
            "high_water_mark",
            "drawdown",
            "unpriced",
            "state_hash",
        ]
        if report_active:
            header.extend(["report_currency", "nav_report", "cash_report"])
        writer.writerow(header)
        for point in payload["points"]:
            row = [
                point["as_of"],
                point["cash"],
                point["nav"],
                point["high_water_mark"],
                point["drawdown"],
                ";".join(point["unpriced"]),
                point["state_hash"],
            ]
            if report_active:
                row.extend(
                    [
                        payload["report_currency"],
                        point["nav_report"],
                        point["cash_report"],
                    ]
                )
            writer.writerow(row)
        typer.echo(buffer.getvalue(), nl=False)
        return
    for point in payload["points"]:
        line = f"{point['as_of']} nav={point['nav']}"
        if report_active:
            line += (
                f" report_currency={payload['report_currency']} "
                f"nav_report={point['nav_report']} "
                f"cash_report={point['cash_report']}"
            )
        typer.echo(line)


@portfolio_app.command("size")
def portfolio_size(
    equity: float = typer.Option(..., "--equity", help="Account equity"),
    probability: float = typer.Option(..., "--probability", help="Recorded probability"),
    price: float = typer.Option(..., "--price", help="Current price"),
    payoff_ratio: float = typer.Option(..., "--payoff-ratio", help="Payoff ratio assumption"),
    budget_weight: float = typer.Option(..., "--budget-weight", help="Budget cap"),
    max_weight: float = typer.Option(..., "--max-weight", help="Position cap"),
    fractional_kelly: float = typer.Option(0.5, "--fractional-kelly", help="Kelly fraction"),
    adv_usd: Optional[float] = typer.Option(None, "--adv-usd", help="Average daily volume"),
    participation: Optional[float] = typer.Option(
        None, "--participation", help="Participation rate"
    ),
    min_notional: float = typer.Option(0.0, "--min-notional", help="Dust threshold"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Size one position. Pure: no store, no clock."""

    from .portfolio.sizing import SizingError, size_position

    try:
        result = size_position(
            probability=probability,
            price=price,
            payoff_ratio=payoff_ratio,
            budget_weight=budget_weight,
            max_weight=max_weight,
            equity=equity,
            fractional_kelly=fractional_kelly,
            adv_usd=adv_usd,
            participation_rate=participation,
            min_notional=min_notional,
        )
    except SizingError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        _emit_json(result.to_dict())
        return
    typer.echo(
        f"shares={result.shares} notional={result.notional:.6f} "
        f"target_weight={result.target_weight:.12f} kelly={result.kelly:.12f} "
        f"capacity_capped={'yes' if result.capacity_capped else 'no'} "
        f"below_min_notional={'yes' if result.below_min_notional else 'no'}"
    )


def _sector_map(path: Path) -> dict[str, str]:
    """Parse ``--sectors`` CSV (symbol,sector), refusing a row it cannot place."""

    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
    except OSError as exc:
        raise typer.BadParameter(f"--sectors: {exc}") from exc
    if not rows:
        raise typer.BadParameter(f"--sectors: {path} has no rows")
    header = set(rows[0])
    missing = {"symbol", "sector"} - header
    if missing:
        raise typer.BadParameter(
            f"--sectors: {path} needs symbol,sector columns; missing "
            + ", ".join(sorted(missing))
        )
    mapping: dict[str, str] = {}
    for row in rows:
        symbol = (row.get("symbol") or "").strip()
        sector = (row.get("sector") or "").strip()
        if not symbol or not sector:
            raise typer.BadParameter(
                f"--sectors: {path} has a row with an empty symbol or sector"
            )
        if symbol in mapping:
            raise typer.BadParameter(
                f"--sectors: {path}: symbol {symbol!r} appears more than once"
            )
        mapping[symbol] = sector
    return mapping


def _portfolio_forecasts(items: list[str]) -> dict[str, float]:
    """Parse repeated ``--forecast SYM=P`` options, naming the bad one."""

    parsed: dict[str, float] = {}
    for item in items:
        symbol, _, value = item.partition("=")
        symbol = symbol.strip()
        if not symbol or not value.strip():
            raise typer.BadParameter(f"--forecast: expected SYM=P, got {item!r}")
        try:
            probability = float(value)
        except ValueError as exc:
            raise typer.BadParameter(
                f"--forecast: {item!r} has a non-numeric probability"
            ) from exc
        # `float()` accepts "nan" and "inf", and neither compares, so the range
        # is checked here rather than left to `size_position`: a probability
        # outside (0, 1) is a caller mistake and exits 2 with the name, not a
        # traceback out of the sizing layer.
        if not 0.0 < probability < 1.0:
            raise typer.BadParameter(
                f"--forecast: {symbol}={value} must be in (0, 1)"
            )
        if symbol in parsed:
            raise typer.BadParameter(f"--forecast: {symbol} given twice")
        parsed[symbol] = probability
    return parsed


@portfolio_app.command("budget")
def portfolio_budget(
    prices_path: Path = typer.Option(
        ..., "--prices", help="Long panel CSV (date,symbol,close,volume)"
    ),
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp (required, no default)"
    ),
    equity: float = typer.Option(..., "--equity", help="Book equity"),
    forecast: list[str] = typer.Option(
        None,
        "--forecast",
        help="SYM=P, repeatable; an input probability, not a return forecast",
    ),
    from_ledger: bool = typer.Option(
        False,
        "--from-ledger",
        help="Read the probabilities from the forecast ledger instead of --forecast",
    ),
    ledger_horizon: Optional[str] = typer.Option(
        None,
        "--ledger-horizon",
        help="Prediction horizon to read from the ledger, e.g. 5d (required with --from-ledger)",
    ),
    db: Optional[str] = typer.Option(
        None, "--db", help="SQLite ledger path (required with --from-ledger)"
    ),
    drawdown_budget: float = typer.Option(
        0.15, "--drawdown-budget", help="Drawdown budget as a fraction of equity"
    ),
    horizon: int = typer.Option(
        20, "--horizon", help="Sessions in the parametric drawdown proxy"
    ),
    confidence: float = typer.Option(
        0.95, "--confidence", help="Confidence for the parametric drawdown"
    ),
    max_weight: float = typer.Option(
        0.10, "--max-weight", help="Per-name weight cap before the book scale"
    ),
    participation: float = typer.Option(
        0.10, "--participation", help="Share of ADV a name may absorb"
    ),
    shrinkage: str = typer.Option(
        "0.0",
        "--shrinkage",
        help="Shrink covariance toward the constant-correlation target: lambda in [0, 1] or 'auto' for the Ledoit-Wolf fit",
    ),
    sectors: Optional[Path] = typer.Option(
        None, "--sectors", help="CSV of symbol,sector; enables the sector roll-up"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of the panel"),
) -> None:
    """Spend one drawdown budget across the book: Kelly weights, covariance, scale.

    ``--from-ledger`` takes each probability from the newest open directional
    prediction for the symbol at ``--as-of``, so the report can be audited back to
    a thesis; ``--ledger-horizon`` is the *prediction* horizon and is not
    interchangeable with ``--horizon`` (the drawdown proxy's session count).

    ``dd = z(confidence) * sigma_p * sqrt(horizon)`` against ``--drawdown-budget``;
    an over-budget book has every weight multiplied by ``budget/dd`` and the
    scale is printed. ``--shrinkage`` pulls the covariance toward the
    constant-correlation target before any of that, and ``--sectors`` adds one
    line per sector. The probabilities are inputs, not a forecast of returns,
    and nothing here places an order.
    """

    from .portfolio.ledger_book import LedgerBookError, ledger_book
    from .portfolio.risk_budget import (
        BudgetInputError,
        InsufficientHistory,
        budget_digest,
        budget_payload,
        risk_budget,
    )
    from .portfolio.sizing import SizingError

    stamp = _as_of_option(as_of)
    shrinkage_value: float | Literal["auto"]
    if shrinkage == "auto":
        shrinkage_value = "auto"
    else:
        try:
            shrinkage_value = float(shrinkage)
        except ValueError as exc:
            raise typer.BadParameter(
                f"--shrinkage must be 'auto' or a number in [0, 1], got {shrinkage!r}"
            ) from exc
    typed = list(forecast or [])
    if from_ledger and typed:
        raise typer.BadParameter(
            "--forecast and --from-ledger are exclusive: type the book or read the ledger"
        )
    if from_ledger and not ledger_horizon:
        raise typer.BadParameter("--from-ledger requires --ledger-horizon H, e.g. 5d")
    if ledger_horizon and not from_ledger:
        raise typer.BadParameter("--ledger-horizon only applies with --from-ledger")
    if from_ledger and not db:
        raise typer.BadParameter("--from-ledger requires --db: the ledger to read")
    if not from_ledger and not typed:
        raise typer.BadParameter("--forecast is required unless --from-ledger is given")
    forecasts = _portfolio_forecasts(typed) if typed else {}
    try:
        panel, volumes = load_panel_csv(prices_path)
    except FactorInputError as exc:
        raise typer.BadParameter(f"--prices: {exc}") from exc

    book = None
    if from_ledger:
        # `load_panel_csv` returns the wide panel: one column per symbol.
        priced = {str(column) for column in panel.columns}
        try:
            book = ledger_book(
                _open_store(db),
                as_of=stamp,
                horizon=str(ledger_horizon),
                symbols=priced,
            )
        except LedgerBookError as exc:
            raise typer.BadParameter(str(exc)) from exc
        # A ledger row the panel cannot price is reported as `unpriced` and kept
        # out of the book: the budget would otherwise be sized on a name whose
        # volatility is unknown.
        forecasts = {
            symbol: probability
            for symbol, probability in book.forecasts.items()
            if symbol in priced
        }
        if not forecasts:
            raise typer.BadParameter(
                "the ledger holds no probability for a symbol in --prices"
            )
    try:
        report = risk_budget(
            forecasts,
            panel,
            volumes=volumes,
            as_of=stamp,
            equity=equity,
            drawdown_budget=drawdown_budget,
            horizon_days=horizon,
            confidence=confidence,
            max_weight=max_weight,
            participation_rate=participation,
            shrinkage=shrinkage_value,
            sector_of=_sector_map(sectors) if sectors is not None else None,
        )
    except InsufficientHistory as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except BudgetInputError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except SizingError as exc:  # a second line of defence behind the range check
        raise typer.BadParameter(f"--forecast: {exc}") from exc

    # The payload is the one the hash covers, so a reader verifies the report by
    # hashing what it was handed; `to_dict()`'s default keys stay out. Built once,
    # above the output branch: the text form and `--json` must print the same
    # digest, and a ledger report's digest is not the typed book's.
    payload = budget_payload(report)
    if book is not None:
        payload["ledger"] = book.payload()
        budget_hash = budget_digest(payload)
    else:
        budget_hash = report.budget_hash
    payload["budget_hash"] = budget_hash

    if as_json:
        _emit_json(payload)
        if report.status == "zero_edge":
            raise typer.Exit(code=3)
        return

    if book is not None:
        typer.echo(
            f"ledger {book.predictions} predictions at {book.as_of} (horizon {book.horizon})"
        )
        for entry in book.excluded:
            typer.echo(f"excluded: {entry['symbol']} ({entry['reason']})")
        for unpriced_symbol in book.unpriced:
            typer.echo(f"unpriced: {unpriced_symbol}")

    for name in report.names:
        typer.echo(
            f"{name.symbol} {name.weight:.6f} {name.risk_contribution:.6f} {name.status}"
        )
    for item in report.sector_weights:
        typer.echo(f"sector {item.sector} {item.weight:.6f}")
    typer.echo(
        f"sigma_p={report.sigma_p:.6f} drawdown={report.drawdown_proxy:.6f} "
        f"scale={report.scale:.6f} cash={report.cash_weight:.6f} "
        f"shrinkage={report.shrinkage_applied:.6f} status={report.status}"
    )
    typer.echo(f"budget_hash {budget_hash}")
    if report.status == "zero_edge":
        raise typer.Exit(code=3)


def _portfolio_returns(items: list[str]) -> dict[str, float]:
    """Parse repeated ``--return SYM=R`` options; R may be negative or zero."""

    parsed: dict[str, float] = {}
    for item in items:
        symbol, _, value = item.partition("=")
        symbol = symbol.strip()
        if not symbol or not value.strip():
            raise typer.BadParameter(f"--return: expected SYM=R, got {item!r}")
        try:
            expected = float(value)
        except ValueError as exc:
            raise typer.BadParameter(f"--return: {item!r} has a non-numeric value") from exc
        if not math.isfinite(expected):
            raise typer.BadParameter(f"--return: {symbol}={value} must be finite")
        if symbol in parsed:
            raise typer.BadParameter(f"--return: {symbol} given twice")
        parsed[symbol] = expected
    return parsed


@portfolio_app.command("optimize")
def portfolio_optimize(
    prices_path: Path = typer.Option(
        ..., "--prices", help="Long panel CSV (date,symbol,close)"
    ),
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp (required, no default)"
    ),
    expected: list[str] = typer.Option(
        None,
        "--return",
        help="SYM=R annualized expected return, repeatable for every symbol",
    ),
    objective: str = typer.Option(
        "mean-variance", "--objective", help="mean-variance or risk-parity"
    ),
    risk_aversion: float = typer.Option(
        1.0, "--risk-aversion", help="Mean-variance risk penalty (lambda)"
    ),
    max_weight: float = typer.Option(0.10, "--max-weight", help="Per-name cap"),
    gross: float = typer.Option(0.95, "--gross", help="Maximum invested share"),
    sectors: Optional[Path] = typer.Option(
        None, "--sectors", help="CSV of symbol,sector; enables sector caps"
    ),
    sector_cap: list[str] = typer.Option(
        None,
        "--sector-cap",
        help="SECTOR=W gross cap, repeatable; requires --sectors",
    ),
    current: Optional[Path] = typer.Option(
        None, "--current", help="JSON object of current weights for turnover"
    ),
    max_turnover: Optional[float] = typer.Option(
        None, "--max-turnover", help="One-way turnover cap in [0, 1]"
    ),
    cost_bps: float = typer.Option(
        0.0, "--cost-bps", help="Cost in basis points of traded notional"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Allocate a constrained research book; a plan, never an execution.

    ``--return SYM=R`` is the caller's annualized view and must cover every
    priced symbol. Position, sector, gross and turnover caps are enforced by
    projection; an impossible cap is a typed refusal, not a silently clipped
    weight. ``--current`` plus ``--max-turnover`` limits the move to the current
    book, and ``--cost-bps`` prices the traded notional. Nothing here places an
    order.
    """

    from .analysis.factors import FactorInputError, load_panel_csv
    from .portfolio.optimizer import (
        InsufficientOptimizerHistory,
        OptimizerError,
        covariance_from_prices,
        optimize,
    )

    stamp = _as_of_option(as_of)
    typed = list(expected or [])
    if not typed:
        raise typer.BadParameter("--return is required, e.g. --return ACME=0.08")
    forecasts = _portfolio_returns(typed)
    sector_of = _sector_map(sectors) if sectors is not None else None
    if sector_cap and sector_of is None:
        raise typer.BadParameter("--sector-cap requires --sectors")
    caps: dict[str, float] = {}
    for raw_cap in sector_cap or []:
        if "=" not in raw_cap:
            raise typer.BadParameter(f"--sector-cap must be SECTOR=W, got {raw_cap!r}")
        name, raw = raw_cap.split("=", 1)
        try:
            value = float(raw)
        except ValueError as exc:
            raise typer.BadParameter(f"--sector-cap {raw_cap!r} is not a number") from exc
        caps[name.strip()] = value
    current_map = _portfolio_json_map(current, "--current") if current is not None else None
    try:
        panel, _volumes = load_panel_csv(prices_path, require_volume=False)
        covariance, _mean = covariance_from_prices(panel, as_of=stamp)
        report = optimize(
            covariance,
            forecasts,
            as_of=stamp,
            objective=objective,
            risk_aversion=risk_aversion,
            max_weight=max_weight,
            gross=gross,
            sector_of=sector_of,
            sector_max=caps,
            current_weights=current_map,
            max_turnover=max_turnover,
            cost_bps=cost_bps,
        )
    except FactorInputError as exc:
        raise typer.BadParameter(f"--prices: {exc}") from exc
    except (InsufficientOptimizerHistory, OptimizerError) as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc

    if as_json:
        _emit_json(report.to_dict())
        return
    for item in report.weights:
        typer.echo(
            f"{item.symbol} {item.weight:.12f} {item.expected_return:.12f} "
            f"{item.risk_contribution:.12f}"
        )
    for sector, weight in report.sector_weights:
        typer.echo(f"sector {sector} {weight:.12f}")
    typer.echo(
        f"expected_return={report.expected_return:.12f} "
        f"volatility={report.volatility:.12f} cash={report.cash_weight:.12f} "
        f"turnover={report.turnover:.12f} cost={report.cost:.12f} "
        f"objective={report.objective} status={report.status}"
    )
    typer.echo(f"optimizer_hash {report.optimizer_hash}")

@portfolio_app.command("risk")
def portfolio_risk(
    prices_path: Path = typer.Option(
        ..., "--prices", help="Long panel CSV (date,symbol,close)"
    ),
    weights_path: Path = typer.Option(
        ..., "--weights", help="JSON object mapping symbol to target weight"
    ),
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp (required, no default)"
    ),
    equity: float = typer.Option(
        1_000_000.0, "--equity", help="Book equity used for currency P&L"
    ),
    confidence: float = typer.Option(
        0.95, "--confidence", help="VaR/CVaR confidence level in (0, 1)"
    ),
    horizon: int = typer.Option(
        20, "--horizon", help="Holding horizon in sessions"
    ),
    window: int = typer.Option(
        252, "--window", help="Return observations used for the estimate"
    ),
    min_observations: int = typer.Option(
        60, "--min-observations", help="Minimum aligned returns required"
    ),
    factors: Optional[Path] = typer.Option(
        None, "--factors", help="Wide factor-return CSV (date,factor1,...)"
    ),
    stress: Optional[Path] = typer.Option(
        None, "--stress", help="Stress-scenario JSON file"
    ),
    sectors: Optional[list[Path]] = typer.Option(
        None, "--sectors", help="CSV of symbol,sector; repeatable"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """VaR/CVaR, component risk, factor betas and stress tests for a book.

    A research output: weights are inputs, not recommendations, and nothing is
    executed. The printed ``risk_hash`` covers every field except itself.
    """

    from .analysis.factors import FactorInputError, load_panel_csv
    from .portfolio.risk import (
        InsufficientRiskHistory,
        RiskInputError,
        load_factor_returns,
        load_stress_file,
        risk_payload,
        risk_report,
    )
    from .portfolio.risk_budget import BudgetInputError

    stamp = _as_of_option(as_of)
    try:
        raw_weights = json.loads(weights_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise typer.BadParameter(f"--weights: cannot read {weights_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"--weights: {weights_path} is not valid JSON: {exc}") from exc
    if not isinstance(raw_weights, dict) or not raw_weights:
        raise typer.BadParameter("--weights: expected a non-empty JSON object")

    sector_of: Optional[dict[str, str]] = None
    if sectors:
        sector_of = {}
        for path in sectors:
            mapping = _sector_map(path)
            for symbol, sector_name in mapping.items():
                if symbol in sector_of:
                    raise typer.BadParameter(
                        f"--sectors: {path}: symbol {symbol!r} appears more than once"
                    )
                sector_of[symbol] = sector_name

    try:
        # A risk report needs closes, not volume.
        panel, _ = load_panel_csv(prices_path, require_volume=False)
    except FactorInputError as exc:
        raise typer.BadParameter(f"--prices: {exc}") from exc

    try:
        factor_returns = load_factor_returns(factors) if factors is not None else None
        scenarios = load_stress_file(stress) if stress is not None else None
        report = risk_report(
            raw_weights,
            panel,
            as_of=stamp,
            equity=equity,
            confidence=confidence,
            horizon_days=horizon,
            window=window,
            min_observations=min_observations,
            factor_returns=factor_returns,
            stress=scenarios,
            sector_of=sector_of,
        )
    except InsufficientRiskHistory as exc:
        typer.echo(f"portfolio risk: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except (RiskInputError, BudgetInputError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    payload = risk_payload(report)
    if as_json:
        _emit_json(payload)
        return

    for name in report.names:
        typer.echo(
            f"{name.symbol} weight={name.weight:.6f} vol={name.volatility:.6f} "
            f"component_var={name.component_var:.6f} share={name.share:.6f}"
        )
    for exposure in report.factor_exposures:
        typer.echo(f"factor {exposure.factor} beta={exposure.beta:.6f}")
    if report.factor_r2 is not None:
        typer.echo(f"factor r2={report.factor_r2:.6f}")
    for scenario in report.stress:
        typer.echo(
            f"stress {scenario.name} return={scenario.return_pct:.6f} "
            f"pnl={scenario.pnl:.2f} {scenario.description}".rstrip()
        )
    for sector in report.sectors or ():
        typer.echo(
            f"sector {sector.sector} weight={sector.weight:.6f} "
            f"component_var={sector.component_var:.6f} share={sector.share:.6f} "
            f"symbols={','.join(sector.symbols)}"
        )
    typer.echo(
        f"sigma_p={report.sigma_p:.6f} annualized_vol={report.annualized_volatility:.6f} "
        f"var={report.parametric_var:.6f} cvar={report.parametric_cvar:.6f} "
        f"historical_var={report.historical_var:.6f} "
        f"historical_cvar={report.historical_cvar:.6f} "
        f"cash={report.cash_weight:.6f} status={report.status}"
    )
    typer.echo(f"risk_hash {payload['risk_hash']}")


@portfolio_app.command("stress-replay")
def portfolio_stress_replay(
    prices_path: Path = typer.Option(..., "--prices", help="Long panel CSV (date,symbol,close)"),
    weights_path: Path = typer.Option(..., "--weights", help="JSON object mapping symbol to target weight"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp (required, no default)"),
    start: str = typer.Option(..., "--start", help="Replay window start date (YYYY-MM-DD)"),
    end: str = typer.Option(..., "--end", help="Replay window end date (YYYY-MM-DD)"),
    factors: Optional[Path] = typer.Option(None, "--factors", help="Factor JSON file with betas and returns"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Replay current weights over a historical window, optionally through factors."""
    from .analysis.factors import FactorInputError, load_panel_csv
    from .portfolio.risk import InsufficientRiskHistory, RiskInputError, historical_stress_replay, load_stress_factors
    from .portfolio.risk_budget import BudgetInputError

    stamp = _as_of_option(as_of)
    try:
        raw_weights = json.loads(weights_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise typer.BadParameter(f"--weights: cannot read {weights_path}: {exc}") from exc
    if not isinstance(raw_weights, dict) or not raw_weights:
        raise typer.BadParameter("--weights: expected a non-empty JSON object")
    try:
        panel, _ = load_panel_csv(prices_path, require_volume=False)
    except FactorInputError as exc:
        raise typer.BadParameter(f"--prices: {exc}") from exc
    try:
        factor_returns, factor_betas = load_stress_factors(factors) if factors is not None else (None, None)
        report = historical_stress_replay(
            panel, raw_weights, as_of=stamp, start=start, end=end,
            factor_returns=factor_returns, factor_betas=factor_betas,
            provenance={"prices_file": str(prices_path), "weights_file": str(weights_path),
                        "factors_file": str(factors) if factors is not None else None},
        )
    except InsufficientRiskHistory as exc:
        typer.echo(f"portfolio stress-replay: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except (RiskInputError, BudgetInputError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        _emit_json(report)
        return
    typer.echo(
        f"window {report['start']}..{report['end']} observations={report['window_observations']} "
        f"symbols={','.join(report['symbols'])}"
    )
    typer.echo(
        f"cumulative_loss={report['cumulative_loss']:.6f} worst_day={report['worst_day']} "
        f"worst_day_loss={report['worst_day_loss']:.6f}"
    )
    typer.echo(f"replay_hash {report['replay_hash']}")


@portfolio_app.command("rebalance")
def portfolio_rebalance(
    account: str = typer.Argument(..., help="Account id"),
    targets: Path = typer.Option(..., "--targets", help="Target weights JSON"),
    prices: Path = typer.Option(..., "--prices", help="Prices JSON"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    min_notional: float = typer.Option(
        0.0, "--min-trade-notional", help="Skip trades below this notional"
    ),
    max_turnover: Optional[float] = typer.Option(
        None, "--max-turnover", help="Cap turnover as a fraction of NAV"
    ),
    cost_bps: float = typer.Option(
        0.0, "--cost-bps", help="Cost in basis points of planned traded notional"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Plan trades to target weights; a plan, never an execution."""

    from .portfolio.ledger import PortfolioError
    from .portfolio.rebalance import RebalanceError, plan_rebalance

    target_map = _portfolio_json_map(targets, "--targets")
    price_map = _portfolio_json_map(prices, "--prices")
    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        state = _portfolio_ledger(store).state(account, as_of=stamp)
        plan = plan_rebalance(
            state,
            target_map,
            prices=price_map,
            min_trade_notional=min_notional,
            max_turnover=max_turnover,
            cost_bps=cost_bps,
        )
    except (PortfolioError, RebalanceError) as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(plan.to_dict())
        return
    for order in plan.orders:
        typer.echo(
            f"order {order.symbol} {order.side} {order.quantity} "
            f"notional={order.notional:.6f} "
            f"delta_weight={order.delta_weight:.12f}"
        )
    for item in plan.skipped:
        typer.echo(f"skipped {item.symbol} reason={item.reason} notional={item.notional:.6f}")
    if plan.cost_bps > 0.0:
        typer.echo(f"estimated_cost={plan.estimated_cost:.6f}")
    typer.echo(
        f"turnover={plan.turnover:.12f} "
        f"truncated={'yes' if plan.truncated else 'no'} plan_hash={plan.plan_hash}"
    )


@portfolio_app.command("check")
def portfolio_check(
    account: str = typer.Argument(..., help="Account id"),
    limits: Path = typer.Option(..., "--limits", help="Limits JSON (may carry sector_of)"),
    as_of: str = typer.Option(..., "--as-of", help="Point-in-time timestamp"),
    sectors: Optional[Path] = typer.Option(
        None, "--sectors", help="Optional symbol-to-sector JSON override"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path (default: from config)"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Check position, sector, exposure, drawdown and cash limits."""

    from .portfolio.ledger import PortfolioError
    from .portfolio.limits import LimitError, PortfolioLimits, check_limits

    try:
        payload = json.loads(limits.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"--limits: file not found: {limits}") from exc
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"--limits: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise typer.BadParameter("--limits: must be a JSON object")
    missing = [field for field in _PORTFOLIO_LIMIT_FIELDS if field not in payload]
    if missing:
        raise typer.BadParameter(f"--limits: missing {', '.join(missing)}")
    sector_of = payload.get("sector_of", {})
    if not isinstance(sector_of, dict):
        raise typer.BadParameter("--limits: sector_of must be a JSON object")
    sector_map = {str(key): str(value) for key, value in sector_of.items()}
    if sectors is not None:
        sector_map.update(_portfolio_string_map(sectors, "--sectors"))
    try:
        limits_value = PortfolioLimits(
            **{field: payload[field] for field in _PORTFOLIO_LIMIT_FIELDS}
        )
    except LimitError as exc:
        raise typer.BadParameter(f"--limits: {exc}") from exc

    stamp = _as_of_option(as_of)
    store = _open_store(db)
    try:
        state = _portfolio_ledger(store).state(account, as_of=stamp)
        held = [symbol for symbol, position in state.positions.items() if position.quantity]
        missing_sectors = [symbol for symbol in held if symbol not in sector_map]
        if missing_sectors:
            typer.echo(
                "portfolio: no sector for "
                + ", ".join(sorted(missing_sectors))
                + " (add them to sector_of or --sectors)",
                err=True,
            )
            raise typer.Exit(code=3)
        report = check_limits(state, limits_value, sector_of=sector_map)
    except PortfolioError as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    except LimitError as exc:
        typer.echo(f"portfolio: {exc}", err=True)
        raise typer.Exit(code=3) from exc
    finally:
        store.close()
    if as_json:
        _emit_json(report.to_dict())
    else:
        for check in report.checks:
            typer.echo(
                f"{check.metric} value={check.value:.12f} "
                f"warn={check.threshold.warn:.12f} fail={check.threshold.fail:.12f} "
                f"direction={check.threshold.direction} state={check.state}"
            )
        typer.echo(f"ok={'yes' if report.ok else 'no'}")
    if not report.ok:
        raise typer.Exit(code=1)

@release_app.command("manifest")
def release_manifest(
    dist: Path = typer.Option(..., "--dist", help="Directory holding the release artifacts"),
    out: Path = typer.Option(..., "--out", help="Path of the MANIFEST.json to write"),
    root: Path = typer.Option(Path("."), "--root", help="Repository root holding the version files"),
    tag: str = typer.Option("", "--tag", help="Release tag; defaults to v<version>"),
    sign: bool = typer.Option(
        False, "--sign", help=f"Also write {SIGNATURE_NAME} over the manifest bytes"
    ),
    key_env: str = typer.Option(
        DEFAULT_KEY_ENV, "--key-env", help="Environment variable holding the HMAC key"
    ),
    key_id: str = typer.Option(
        "default", "--key-id", help="Key identifier recorded in the signature"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Write a deterministic manifest for the artifacts in --dist."""

    try:
        # Resolve the key first: a missing key must fail before anything is written.
        key = read_signing_key(key_env) if sign else None
        payload = write_release_manifest(dist, out, root=root, tag=tag)
        signature = None
        if key is not None:
            signature_path = Path(out).with_name(SIGNATURE_NAME)
            signature = write_signature(Path(out), signature_path, key=key, key_id=key_id)
    except ReleaseError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"manifest {out} artifacts {len(payload['artifacts'])} "
        f"tag {payload['versions']['tag']} sbom {payload['sbom']['sha256']}"
    )
    if signature is not None:
        typer.echo(f"signature {Path(out).with_name(SIGNATURE_NAME)} key_id {signature['key_id']}")


@release_app.command("sign-asym")
def release_sign_asym(
    manifest: Path = typer.Option(..., "--manifest", help="MANIFEST.json to sign"),
    key: Path = typer.Option(
        ..., "--key", help="RSA private key PEM (never commit this file)"
    ),
    out: Path = typer.Option(
        ..., "--out", help="Path of the MANIFEST.sig.rsa envelope to write"
    ),
    key_id: str = typer.Option(
        "", "--key-id", help="Key identifier; defaults to the public-key fingerprint"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Sign the manifest with an RSA private key and publish the envelope.

    This is the asymmetric path: an installer verifies with the public key, so
    the signing secret never leaves the release job. The HMAC path remains for
    a fully local release.
    """

    from .release_asym import AsymmetricSignatureError, write_signature

    try:
        payload = write_signature(manifest, out, private_key=key, key_id=key_id)
    except AsymmetricSignatureError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json(payload)
        return
    typer.echo(f"asymmetric signature {out} key_id {payload['key_id']}")


@release_app.command("verify")
def release_verify(
    dist: Path = typer.Option(..., "--dist", help="Directory holding the release artifacts"),
    manifest: Path = typer.Option(..., "--manifest", help="Path of the MANIFEST.json to verify"),
    expect_tag: Optional[str] = typer.Option(
        None, "--expect-tag", help="Fail unless the manifest tag matches, e.g. v0.2.0"
    ),
    signature: Optional[Path] = typer.Option(
        None, "--sig", help=f"Check {SIGNATURE_NAME} over the manifest bytes"
    ),
    key_env: str = typer.Option(
        DEFAULT_KEY_ENV, "--key-env", help="Environment variable holding the HMAC key"
    ),
    sig_asym: Optional[Path] = typer.Option(
        None, "--sig-asym", help="Check the RSA envelope over the manifest bytes"
    ),
    public_key: Optional[Path] = typer.Option(
        None, "--public-key", help="Published RSA public key for --sig-asym"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Verify --dist against its manifest; one changed byte fails."""

    try:
        key = read_signing_key(key_env) if signature is not None else None
        report = verify_dist(
            dist,
            manifest,
            expect_tag=expect_tag,
            signature_path=signature,
            key=key,
            asymmetric_signature_path=sig_asym,
            public_key_path=public_key,
        )
    except ReleaseError as exc:
        if as_json:
            _emit_json(
                {
                    "ok": False,
                    "artifacts": [],
                    "errors": [str(exc)],
                    "input_errors": [str(exc)],
                }
            )
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json(report)
    else:
        typer.echo(f"ok {'true' if report['ok'] else 'false'} artifacts {len(report['artifacts'])}")
        for error in report["errors"]:
            typer.echo(f"error: {error}", err=True)
    if not report["ok"]:
        raise typer.Exit(code=2 if report["input_errors"] else 1)


casefile_app = typer.Typer(
    help="Freeze a multi-entity research case file and verify it offline."
)
app.add_typer(casefile_app, name="casefile")


plan_app = typer.Typer(
    help="Approve a plan with an Ed25519 key and verify or replay it offline."
)
agent_app = typer.Typer(
    help="Author, verify and replay bounded read-only research plans."
)
agent_app.add_typer(plan_app, name="plan")
app.add_typer(agent_app, name="agent")


def _plan_public_keys(items: list[str]) -> dict[str, str]:
    """Parse repeated ``--public-key FINGERPRINT=BASE64`` options."""

    trusted: dict[str, str] = {}
    for item in items:
        fingerprint, sep, key = item.partition("=")
        fingerprint = fingerprint.strip()
        key = key.strip()
        if not sep or not fingerprint or not key:
            raise typer.BadParameter(
                f"--public-key: expected FINGERPRINT=BASE64, got {item!r}"
            )
        if fingerprint in trusted:
            raise typer.BadParameter(f"--public-key: {fingerprint} given twice")
        trusted[fingerprint] = key
    return trusted


def _load_plan_or_exit(path: Path):
    from .agent.plan import PlanError, load_plan

    try:
        return load_plan(path)
    except PlanError as exc:
        typer.echo(f"error [{exc.code}]: {exc}", err=True)
        raise typer.Exit(code=2) from exc


def _plan_document_or_exit(path: Path) -> dict:
    """Read plan JSON without judging it, so ``verify`` can classify refusals."""

    from .agent.plan import MAX_PLAN_BYTES

    try:
        body = path.read_bytes()
    except OSError as exc:
        typer.echo(f"error [plan_unreadable]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if len(body) > MAX_PLAN_BYTES:
        typer.echo(f"error [plan_budget]: plan exceeds {MAX_PLAN_BYTES} bytes", err=True)
        raise typer.Exit(code=2)
    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        typer.echo(f"error [plan_malformed]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if not isinstance(raw, dict):
        typer.echo("error [plan_malformed]: a plan must be a JSON object", err=True)
        raise typer.Exit(code=2)
    return raw


def _plan_verify_exit(report: dict) -> int:
    if report["status"] == "valid":
        return 0
    return 2 if report["code"] == "plan_malformed" else 1


@plan_app.command("verify")
def agent_verify(
    plan: Path = typer.Option(..., "--plan", help="Research plan JSON"),
    approval: Optional[Path] = typer.Option(
        None, "--approval", help="Detached approval JSON to check against the plan"
    ),
    public_key: list[str] = typer.Option(
        None, "--public-key", help="FINGERPRINT=BASE64 trusted approval key"
    ),
    now: Optional[str] = typer.Option(
        None, "--now", help="Verification instant; an approval after it is refused"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Validate a plan and, when given, its detached operator approval.

    Exit `0` for a valid plan (and valid approval), `1` for a plan that breaks
    the read-only contract, and `2` for a malformed plan, approval or option.
    """

    from .agent.plan import PlanError, load_approval, verify_plan

    document = _plan_document_or_exit(plan)
    approval_doc = None
    if approval is not None:
        try:
            approval_doc = load_approval(approval).to_dict()
        except PlanError as exc:
            typer.echo(f"error [{exc.code}]: {exc}", err=True)
            raise typer.Exit(code=2) from exc
    try:
        stamp = _as_of_option(now) if now is not None else None
        trusted = _plan_public_keys(public_key or [])
        report = verify_plan(
            document,
            approval=approval_doc,
            trusted=trusted,
            now=stamp,
        )
    except PlanError as exc:
        typer.echo(f"error [{exc.code}]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json(report)
    elif report["status"] == "valid":
        typer.echo(
            f"ok plan steps={report['steps']}/{report['max_steps']} "
            f"as_of={report['as_of']} hash={report['plan_hash']} "
            f"approved={'yes' if report['approved'] else 'no'}"
        )
        if report["approved"]:
            typer.echo(f"signer {report['signer']}")
    else:
        typer.echo(f"error [{report['code']}]: {report['reason']}", err=True)
    raise typer.Exit(code=_plan_verify_exit(report))


@plan_app.command("approve")
def agent_approve(
    plan: Path = typer.Option(..., "--plan", help="Research plan JSON"),
    identity: Path = typer.Option(
        ..., "--identity", help="Existing Ed25519 seed PEM; never created here"
    ),
    out: Path = typer.Option(..., "--out", help="Approval JSON to create"),
    approved_at: Optional[str] = typer.Option(
        None, "--approved-at", help="Approval timestamp; defaults to now"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Sign one plan's hash with an existing Ed25519 identity.

    The file is created exclusively: an existing approval is never replaced,
    because a second approval for the same plan hides the first.
    """

    from .agent.plan import PlanError, approve_plan, plan_document
    from .share.keys import Identity

    parsed = _load_plan_or_exit(plan)
    try:
        key = Identity.load(identity)
    except (OSError, ValueError) as exc:
        typer.echo(f"error [plan_identity]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    try:
        stamp = _as_of_option(approved_at) if approved_at is not None else None
        approval = approve_plan(parsed, key, approved_at=stamp)
    except PlanError as exc:
        typer.echo(f"error [{exc.code}]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    body = json.dumps(approval.to_dict(), indent=2, sort_keys=True) + "\n"
    try:
        with open(out, "x", encoding="utf-8") as handle:
            handle.write(body)
    except FileExistsError as exc:
        typer.echo(f"error [plan_approval_exists]: {out} already exists", err=True)
        raise typer.Exit(code=2) from exc
    except OSError as exc:
        typer.echo(f"error [plan_approval_write]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json(approval.to_dict())
    else:
        typer.echo(
            f"wrote approval {out} plan={plan_document(parsed)['plan_hash']} "
            f"signer={approval.fingerprint}"
        )


@plan_app.command("replay")
def agent_replay(
    plan: Path = typer.Option(..., "--plan", help="Research plan JSON"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print the canonical read-only calls a runtime would replay.

    This does not execute them and does not read a store: it is the ordered
    contract a reviewer can diff before handing the plan to an agent.
    """

    parsed = _load_plan_or_exit(plan)
    calls = parsed.replay()
    if as_json:
        _emit_json(
            {
                "plan_hash": parsed.plan_hash,
                "objective": parsed.objective,
                "as_of": parsed.as_of.isoformat(),
                "calls": list(calls),
            }
        )
        return
    typer.echo(
        f"plan {parsed.plan_hash} steps={len(calls)} "
        f"as_of={parsed.as_of.isoformat()}"
    )
    for call in calls:
        typer.echo(
            f"{call['step']} {call['tool']} {call['as_of']} "
            f"args={call['argument_hash']}"
        )



@casefile_app.command("export")
def casefile_export(
    entity: list[str] = typer.Option(
        ..., "--entity", help="Entity id; repeat the flag for more than one"
    ),
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp; there is no default"
    ),
    out: Path = typer.Option(
        ..., "--out", help="Directory to create; must be absent or empty"
    ),
    limit: int = typer.Option(
        50, "--limit", help="Maximum evidence rows per entity"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Print the case-file manifest"),
) -> None:
    """Freeze a research case file straight from the store at --as-of.

    ``janus casefile`` archives the store view itself (entities, reports,
    debriefs, span citations, snapshot references) into a directory that
    verifies offline. ``janus bundle`` signs products you already have; a case
    file can be fed to it, but neither replaces the other.

    Research tooling, not investment advice; there is no execution path.
    """

    from .review.casefile import (
        CasefileExistsError,
        InvalidCasefileInput,
        UnknownCasefileEntity,
        build_casefile,
        write_casefile,
    )

    stamp = _as_of_option(as_of)

    def _refuse(message: object) -> None:
        typer.echo(f"error [casefile]: {message}", err=True)
        raise typer.Exit(code=2)

    store = _open_store(db)
    try:
        casefile = build_casefile(store, entity, as_of=stamp, limit=limit)
    except UnknownCasefileEntity as exc:
        _refuse(exc)
    except InvalidCasefileInput as exc:
        _refuse(exc)

    entities = [entry["entity_id"] for entry in casefile.entities]
    if casefile.counts["entities_insufficient"] == casefile.counts["entities"]:
        typer.echo(
            f"error [casefile]: no evidence at {stamp.isoformat()} for: "
            + ", ".join(entities),
            err=True,
        )
        raise typer.Exit(code=3)
    try:
        write_casefile(casefile, out)
    except CasefileExistsError as exc:
        _refuse(exc)
    except InvalidCasefileInput as exc:
        _refuse(exc)

    if as_json:
        _emit_json(casefile.to_dict())
    else:
        typer.echo(
            f"casefile: entities={casefile.counts['entities']} "
            f"debriefs={casefile.counts['debriefs']} "
            f"hash={casefile.bundle_hash()} out={out}"
        )


@casefile_app.command("verify")
def casefile_verify(
    directory: Path = typer.Argument(..., help="Exported case-file directory"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Recompute every file digest and the bundle hash; no database needed."""

    from .review.casefile import verify_casefile

    result = verify_casefile(directory)
    if as_json:
        _emit_json(result.to_dict())
    elif result.ok:
        typer.echo(f"ok casefile files={result.files}")
    else:
        for error in result.errors:
            typer.echo(f"error [casefile]: {error}", err=True)
    if not result.ok:
        raise typer.Exit(code=1)


def _calendar_directory(explicit: Optional[Path]) -> Path:
    if explicit is not None:
        return explicit
    from os import environ

    return Path(environ.get("JANUS_CALENDAR_DIR") or "./calendars")


def _calendar_store(explicit: Optional[Path]):
    from .data.calendars import CalendarStore

    return CalendarStore(_calendar_directory(explicit))


def _render_calendar_session(session) -> str:
    # A file that does not declare itself authoritative pins the format only,
    # so the answer says ``sample`` next to the source it cites instead of
    # reading as if the cited notice had been transcribed.
    marker = "" if session.authoritative else ", sample"
    stamp = f"(retrieved {session.retrieved_at}{marker}, source {session.source_uri})"
    if session.status == "unknown":
        where = " ".join(
            part
            for part in (
                session.timezone,
                f"retrieved {session.retrieved_at}" if session.retrieved_at else "",
                f"source {session.source_uri}" if session.source_uri else "",
            )
            if part
        )
        suffix = f" ({where})" if where else ""
        return (
            f"{session.mic} {session.date.isoformat()} unknown \u2014 "
            f"{session.reason}{suffix}"
        )
    head = f"{session.mic} {session.date.isoformat()} {session.status}"
    if session.status == "closed":
        return f"{head} \u2014 {session.reason} {stamp}"
    spans = session.spans()
    half = " half-day" if session.half_day else ""
    return f"{head} {spans}{half} {session.timezone} {stamp}"


def _calendar_venue(mic: Optional[str], exchange: Optional[str], store):
    from .data.calendars import CalendarError

    if bool(mic) == bool(exchange):
        raise CalendarError("pass exactly one of --mic or --exchange")
    return store.resolve_mic(mic or exchange or "")


@calendar_app.command("session")
def calendar_session(
    mic: Optional[str] = typer.Option(None, "--mic", help="Market identifier code"),
    exchange: Optional[str] = typer.Option(
        None, "--exchange", help="Venue alias from exchange_aliases (e.g. HKEX)"
    ),
    date: str = typer.Option(..., "--date", help="Calendar date, YYYY-MM-DD"),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Knowledge time; the newest calendar at or before it wins"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
    calendar_dir: Optional[Path] = typer.Option(
        None, "--calendar-dir", help="Default: $JANUS_CALENDAR_DIR or ./calendars"
    ),
) -> None:
    """Answer one venue-day: session, closed (with the reason), or unknown."""

    from .data.calendars import (
        CalendarError,
        CalendarSession,
        CalendarUnavailable,
        parse_date_option,
    )

    try:
        day = parse_date_option(date, "--date")
    except CalendarError as exc:
        raise typer.BadParameter(str(exc)) from exc
    stamp = _stamp_option(as_of) if as_of is not None else None
    try:
        store = _calendar_store(calendar_dir)
        venue = _calendar_venue(mic, exchange, store)
        row = store.session(venue, day, stamp)
    except CalendarError as exc:
        typer.echo(f"error [calendar]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except CalendarUnavailable as exc:
        row = CalendarSession(
            mic=(mic or exchange or "").upper(),
            date=day,
            status="unknown",
            reason=str(exc),
            timezone=exc.timezone,
            retrieved_at=exc.retrieved_at,
            source_uri=exc.source_uri,
        )
    if as_json:
        _emit_json(row.to_dict())
    else:
        typer.echo(_render_calendar_session(row))
    if row.status == "unknown":
        raise typer.Exit(code=3)


@calendar_app.command("sessions")
def calendar_sessions(
    mic: Optional[str] = typer.Option(None, "--mic", help="Market identifier code"),
    exchange: Optional[str] = typer.Option(
        None, "--exchange", help="Venue alias from exchange_aliases (e.g. HKEX)"
    ),
    start: str = typer.Option(..., "--from", help="First calendar date, YYYY-MM-DD"),
    end: str = typer.Option(..., "--to", help="Last calendar date, YYYY-MM-DD"),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Knowledge time; the newest calendar at or before it wins"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
    calendar_dir: Optional[Path] = typer.Option(
        None, "--calendar-dir", help="Default: $JANUS_CALENDAR_DIR or ./calendars"
    ),
) -> None:
    """Print one row per calendar date; unknown rows are printed, never skipped."""

    from .data.calendars import CalendarError, parse_date_option

    try:
        first = parse_date_option(start, "--from")
        last = parse_date_option(end, "--to")
    except CalendarError as exc:
        raise typer.BadParameter(str(exc)) from exc
    stamp = _stamp_option(as_of) if as_of is not None else None
    try:
        store = _calendar_store(calendar_dir)
        venue = _calendar_venue(mic, exchange, store)
        rows = store.sessions(venue, first, last, stamp)
    except CalendarError as exc:
        typer.echo(f"error [calendar]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit_json([row.to_dict() for row in rows])
    else:
        for row in rows:
            typer.echo(_render_calendar_session(row))
    if any(row.status == "unknown" for row in rows):
        raise typer.Exit(code=3)
license_app = typer.Typer(help="Inspect per-source licence postures and refusals.")


@license_app.command("list")
def license_list(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List every source posture in stable source order."""

    try:
        postures = load_postures(load_settings())
    except LicenseConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    ordered = [postures[source] for source in sorted(postures)]
    if as_json:
        typer.echo(
            json.dumps([posture.as_dict() for posture in ordered], indent=2, sort_keys=True)
        )
        return
    for posture in ordered:
        typer.echo(format_posture(posture))


@license_app.command("show")
def license_show(
    source: str = typer.Argument(..., help="Adapter source name"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show one source's effective posture, including config overrides."""

    try:
        posture = resolve_posture(source, load_settings())
    except LicenseConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if posture is None:
        typer.echo(f"{source}: license_posture_unknown", err=True)
        raise typer.Exit(code=1)
    if as_json:
        typer.echo(json.dumps(posture.as_dict(), indent=2, sort_keys=True))
    else:
        typer.echo(format_posture(posture))


@license_app.command("check")
def license_check(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Fail when a shipped adapter has no posture or an override is invalid."""

    settings = load_settings()
    offenders = license_offenders(settings)
    if as_json:
        typer.echo(json.dumps(list(offenders), indent=2, sort_keys=True))
    else:
        for offender in offenders:
            typer.echo(offender, err=True)
        if not offenders:
            typer.echo(f"ok: {len(SHIPPED_SOURCES)} source postures valid")
    if offenders:
        raise typer.Exit(code=1)


@license_app.command("audit")
def license_audit(
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Only entries at or before this timestamp"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Read licence refusals from the append-only audit chain."""

    stamp = _stamp_option(as_of) if as_of is not None else None
    load_settings()
    entries = [
        entry
        for entry in AuditChain(_open_existing_store(db)).entries(as_of=stamp)
        if entry.kind in LICENSE_AUDIT_KINDS
    ]
    payload = [
        {
            "seq": entry.seq,
            "kind": entry.kind,
            "ref_id": entry.ref_id,
            "recorded_at": entry.recorded_at.isoformat(),
            "payload": entry.payload,
        }
        for entry in entries
    ]
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    if not entries:
        typer.echo("no license audit entries")
        return
    for item in payload:
        typer.echo(
            f"{item['seq']} {item['recorded_at']} {item['kind']} {item['ref_id']} "
            f"{json.dumps(item['payload'], sort_keys=True)}"
        )


def _seat_options(items: list[str]) -> dict[str, int]:
    """Parse repeated ``--seat SOURCE=N`` options, naming the bad one."""

    parsed: dict[str, int] = {}
    for item in items:
        source, _, value = item.partition("=")
        source = source.strip()
        if not source or not value.strip():
            raise typer.BadParameter(f"--seat: expected SOURCE=N, got {item!r}")
        try:
            used = int(value)
        except ValueError as exc:
            raise typer.BadParameter(f"--seat: {item!r} has a non-integer count") from exc
        if used < 0:
            raise typer.BadParameter(f"--seat: {source}={value} must be >= 0")
        if source in parsed:
            raise typer.BadParameter(f"--seat: {source} given twice")
        parsed[source] = used
    return parsed


def _entitlement_book(file: Optional[Path]):
    from .data.entitlements import EntitlementError, load_entitlements

    try:
        if file is not None:
            from .data.entitlements import EntitlementBook

            return EntitlementBook.from_file(file)
        return load_entitlements(load_settings())
    except EntitlementError as exc:
        typer.echo(f"error [entitlement]: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@license_app.command("entitlements")
def license_entitlements(
    file: Optional[Path] = typer.Option(
        None, "--file", help="Contract register JSON; defaults to data.entitlements"
    ),
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp; there is no default"
    ),
    source: list[str] = typer.Option(
        None, "--source", help="Only show these sources; repeatable"
    ),
    seat: list[str] = typer.Option(
        None, "--seat", help="SOURCE=N seats in use; repeatable"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show every contract's window, seats, SLA and state at ``--as-of``.

    A read-only report. It does not place an order, fetch a vendor page or
    change a legal posture; an outbound export is gated separately when a
    register is configured.
    """

    from .data.entitlements import EntitlementError

    stamp = _as_of_option(as_of)
    book = _entitlement_book(file)
    if book is None:
        typer.echo(
            "error [entitlement]: no register configured; pass --file or set "
            "data.entitlements",
            err=True,
        )
        raise typer.Exit(code=2)
    try:
        rows = book.status(stamp, seats_by_source=_seat_options(seat or []))
    except EntitlementError as exc:
        typer.echo(f"error [entitlement]: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    wanted = {item.strip() for item in (source or []) if item.strip()}
    if wanted:
        rows = tuple(row for row in rows if row["source"] in wanted)
        missing = wanted - {row["source"] for row in rows}
        if missing:
            typer.echo(
                "error [entitlement]: no contract for " + ", ".join(sorted(missing)),
                err=True,
            )
            raise typer.Exit(code=1)
    payload = {
        "as_of": stamp.isoformat(),
        "digest": book.digest,
        "contracts": [row for row in rows],
    }
    if as_json:
        _emit_json(payload)
        return
    if not rows:
        typer.echo("no entitlement contracts")
        return
    for row in rows:
        seats = "seats=none" if row["seats"] is None else f"seats={row['seats']}"
        if row["seats_used"] is not None:
            seats += f" used={row['seats_used']}"
            seats += " ok" if row["seat_ok"] else " over"
        sla = "sla=none" if row["sla_hours"] is None else f"sla={row['sla_hours']}h"
        window = (
            f"{row['valid_from']}..{row['valid_to']}"
            if row["valid_from"]
            else "no-window"
        )
        typer.echo(
            f"{row['source']} vendor={row['vendor']!r} state={row['state']} "
            f"{window} {seats} {sla}"
        )


@license_app.command("entitlement")
def license_entitlement(
    source: str = typer.Argument(..., help="Source id, e.g. tiingo"),
    file: Optional[Path] = typer.Option(
        None, "--file", help="Contract register JSON; defaults to data.entitlements"
    ),
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp; there is no default"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show one source's contract, exiting 1 unless it is active at ``--as-of``."""

    stamp = _as_of_option(as_of)
    book = _entitlement_book(file)
    if book is None:
        typer.echo(
            "error [entitlement]: no register configured; pass --file or set "
            "data.entitlements",
            err=True,
        )
        raise typer.Exit(code=2)
    row = next(
        (item for item in book.status(stamp) if item["source"] == source),
        None,
    )
    if row is None:
        typer.echo(
            f"error [entitlement]: no contract names source {source!r}", err=True
        )
        raise typer.Exit(code=1)
    payload = {"as_of": stamp.isoformat(), "digest": book.digest, **row}
    if as_json:
        _emit_json(payload)
    else:
        typer.echo(
            f"{row['source']} vendor={row['vendor']!r} state={row['state']} "
            f"valid_from={row['valid_from']} valid_to={row['valid_to']} "
            f"seats={row['seats']} sla_hours={row['sla_hours']}"
        )
    if row["state"] != "active":
        raise typer.Exit(code=1)


app.add_typer(license_app, name="license")


@retrieve_app.command("build")
def retrieve_build(
    input_path: Path = typer.Option(
        ..., "--input", help="JSONL file: one document object per line"
    ),
    out: Path = typer.Option(..., "--out", help="Destination index JSON file"),
    chunk_chars: int = typer.Option(
        900, "--chunk-chars", help="Maximum characters per citation chunk"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Build a deterministic point-in-time document index from JSONL.

    Each line carries ``doc_id``, ``entity_id``, ``source``, ``published_at``
    and ``text``; ``observed_at``, ``title``, ``url`` and ``metadata`` are
    optional. ``observed_at`` is when Janus first saw the document, so a
    backfilled filing is invisible at a cut before that read even when its
    publication date is earlier.
    """

    from .retrieval.index import DocumentError, RetrievalIndex

    try:
        index = RetrievalIndex.from_jsonl(input_path, chunk_chars=chunk_chars)
        digest = index.save(out)
    except (DocumentError, OSError, ValueError) as exc:
        typer.echo(f"retrieval build refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    payload = {
        "status": "built",
        "documents": len(index.documents),
        "chunks": len(index.chunks),
        "digest": digest,
        "out": str(out),
    }
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(
            f"index built: {payload['documents']} documents, {payload['chunks']} "
            f"chunks, digest {digest[:12]} -> {out}"
        )


@retrieve_app.command("search")
def retrieve_search(
    query: str = typer.Argument(..., help="Lexical query"),
    index_path: Path = typer.Option(..., "--index", help="Index JSON file"),
    as_of: str = typer.Option(
        ..., "--as-of", help="Point-in-time timestamp; documents available after it are invisible"
    ),
    entity: Optional[str] = typer.Option(None, "--entity", help="Filter to one entity"),
    source: Optional[str] = typer.Option(None, "--source", help="Filter to one source"),
    limit: int = typer.Option(10, "--limit", help="Maximum hits"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Search documents that were available at ``--as-of``."""

    from .retrieval.index import DocumentError, IndexFormatError, RetrievalIndex

    stamp = _stamp_option(as_of)
    try:
        index = RetrievalIndex.load(index_path)
        hits = index.search(
            query,
            as_of=stamp,
            limit=limit,
            entity_id=entity,
            source=source,
        )
    except (DocumentError, IndexFormatError) as exc:
        typer.echo(f"retrieval search refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(
            json.dumps(
                {"as_of": _utc_stamp(stamp), "hits": [hit.to_dict() for hit in hits]},
                indent=2,
                sort_keys=True,
            )
        )
        return
    if not hits:
        typer.echo("no hits")
        return
    for hit in hits:
        typer.echo(
            f"{hit.chunk.chunk_id} {hit.score:.4f} {hit.document.source} "
            f"{hit.document.published_at.date()} {hit.chunk.text[:100]}"
        )


@retrieve_app.command("cite")
def retrieve_cite(
    chunk_id: str = typer.Argument(..., help="Chunk id printed by search"),
    index_path: Path = typer.Option(..., "--index", help="Index JSON file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print the exact citation span for one chunk."""

    from .retrieval.index import DocumentError, IndexFormatError, RetrievalIndex

    try:
        citation = RetrievalIndex.load(index_path).citation(chunk_id)
    except (DocumentError, IndexFormatError) as exc:
        typer.echo(f"retrieval cite refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(citation.to_dict(), indent=2, sort_keys=True))
        return
    typer.echo(
        f"{citation.doc_id} [{citation.start}:{citation.end}] "
        f"{citation.source} {citation.published_at.isoformat()}"
    )
    typer.echo(citation.excerpt)


regime_app = typer.Typer(
    help="Regime probabilities, model cards, calibration evaluation and drift."
)
app.add_typer(regime_app, name="regime")


@regime_app.command("card")
def regime_card(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Print the static model card: features, window, version and failure modes."""

    from .analysis.regime_model import model_card

    card = model_card()
    if as_json:
        _emit_json(card)
        return
    window = card["training_window"]
    typer.echo(
        f"{card['model']} {card['model_version']} "
        f"features={','.join(card['features'])} "
        f"window={window['default_rows']} min={window['minimum_rows']}"
    )
    typer.echo(f"status: {card['evaluation']['status']}")
    for mode in card["known_failure_modes"]:
        typer.echo(f"failure: {mode}")


@regime_app.command("evaluate")
def regime_evaluate(
    prices: Path = typer.Option(
        ..., "--prices", help="CSV with date,close[,breadth]"
    ),
    forecasts: Optional[Path] = typer.Option(
        None, "--forecasts", help="CSV of settled forecasts (default: the store)"
    ),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Evaluate only information available at this instant"
    ),
    window: Optional[int] = typer.Option(
        None, "--window", help="Trailing rows per HMM fit (default: model default)"
    ),
    seed: int = typer.Option(7, "--seed", help="Deterministic HMM and bootstrap seed"),
    n_states: int = typer.Option(2, "--states", help="HMM states"),
    max_folds: int = typer.Option(
        120, "--max-folds", help="Maximum walk-forward refits"
    ),
    min_bin: int = typer.Option(
        5, "--min-bin", help="Earlier outcomes needed before a label is scored"
    ),
    bootstrap: int = typer.Option(
        1000, "--bootstrap", help="Bootstrap resamples for the paired interval"
    ),
    require_improvement: bool = typer.Option(
        False,
        "--require-improvement",
        help="Exit 1 unless the HMM slice wins with an interval above zero",
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Compare HMM and rule-based regime slices out of sample.

    The score is temporal: a label's base rate is estimated only from outcomes
    realised before the forecast's own ``as_of``. A negative result is printed
    and exits zero; only ``--require-improvement`` turns it into a gate.
    """

    from .analysis.regime_eval import (
        RegimeEvaluationError,
        evaluate_regime_slices,
        read_forecast_csv,
        read_price_csv,
        store_forecasts,
    )
    from .analysis.regime_model import (
        DEFAULT_WINDOW,
        InsufficientRegimeHistory,
        NonFiniteRegimeFeature,
        RegimeModelError,
    )

    if bootstrap < 0:
        raise typer.BadParameter("--bootstrap must be non-negative")
    if min_bin < 1:
        raise typer.BadParameter("--min-bin must be at least 1")
    if max_folds < 1:
        raise typer.BadParameter("--max-folds must be at least 1")
    if n_states < 2:
        raise typer.BadParameter("--states must be at least 2")
    stamp = _as_of_option(as_of) if as_of is not None else None
    try:
        frame = read_price_csv(prices)
        if forecasts is not None:
            samples = read_forecast_csv(forecasts)
        else:
            store = _open_store(db)
            try:
                samples = store_forecasts(store, as_of=stamp)
            finally:
                store.close()
        report = evaluate_regime_slices(
            samples,
            frame,
            as_of=stamp,
            window=(
                DEFAULT_WINDOW if window is None else int(window)
            ),
            seed=seed,
            n_states=n_states,
            max_folds=max_folds,
            min_bin=min_bin,
            bootstrap=bootstrap,
        )
    except (
        OSError,
        RegimeEvaluationError,
        RegimeModelError,
        InsufficientRegimeHistory,
        NonFiniteRegimeFeature,
    ) as exc:
        raise typer.BadParameter(str(exc)) from exc

    if as_json:
        _emit_json(report)
    else:
        score = report["score"]
        low = score["ci_low"]
        high = score["ci_high"]
        interval = (
            "unavailable"
            if low is None or high is None
            else f"[{low:+.4f}, {high:+.4f}]"
        )
        typer.echo(
            f"samples={report['samples']} scored={score['scored_pairs']} "
            f"folds_fitted={report['folds_fitted']} "
            f"eligible_instants={report['eligible_instants']}"
        )
        typer.echo(
            f"hmm_brier={score['hmm_brier']} rule_brier={score['rule_brier']} "
            f"delta={score['delta']} ci95={interval}"
        )
        typer.echo(f"verdict={score['verdict']} (default remains rule-based)")
        if score["verdict"] != "hmm_better":
            typer.echo(
                "negative or inconclusive result: the rule-based label remains "
                "the dashboard default",
                err=True,
            )
    if require_improvement and report["score"]["verdict"] != "hmm_better":
        raise typer.Exit(code=1)


@regime_app.command("drift")
def regime_drift(
    prices: Path = typer.Option(
        ..., "--prices", help="CSV with date,close[,breadth]"
    ),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Cut settled outcomes at this instant"
    ),
    window: Optional[int] = typer.Option(
        None, "--window", help="Trailing rows per HMM fit (default: model default)"
    ),
    seed: int = typer.Option(7, "--seed", help="Deterministic HMM seed"),
    n_states: int = typer.Option(2, "--states", help="HMM states"),
    window_days: int = typer.Option(
        30, "--window-days", help="Recent cohort window in days"
    ),
    baseline_days: int = typer.Option(
        90, "--baseline-days", help="Preceding baseline window in days"
    ),
    min_samples: int = typer.Option(
        20, "--min-samples", help="Settled forecasts needed per window"
    ),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite path"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Build a regime-sliced drift report labelled by the HMM.

    The report names ``regime_source`` and ``regime_version`` so a reader can
    tell an HMM slice from a caller-supplied rule slice.
    """

    from .analysis.regime_eval import (
        RegimeEvaluationError,
        assign_regime_labels,
        read_price_csv,
        store_forecasts,
    )
    from .analysis.regime_model import (
        DEFAULT_WINDOW,
        MODEL_FAMILY,
        MODEL_VERSION,
        RegimeModelError,
    )
    from .forecast.drift import DriftError, SettledPoint, build_drift_report

    if min_samples < 1:
        raise typer.BadParameter("--min-samples must be at least 1")
    stamp = _as_of_option(as_of) if as_of is not None else None
    store = _open_store(db)
    try:
        samples = store_forecasts(store, as_of=stamp)
    finally:
        store.close()
    if len(samples) < min_samples:
        raise typer.BadParameter(
            f"only {len(samples)} settled binary forecasts; "
            f"--min-samples is {min_samples}"
        )
    if stamp is None:
        stamp = max(sample.realized_at for sample in samples)
    try:
        frame = read_price_csv(prices)
        labels = assign_regime_labels(
            frame,
            [sample.as_of for sample in samples],
            window=DEFAULT_WINDOW if window is None else int(window),
            seed=seed,
            n_states=n_states,
        )
    except (OSError, RegimeEvaluationError, RegimeModelError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    by_stamp = {label.as_of: label for label in labels}
    points = [
        SettledPoint(
            prediction_id=sample.prediction_id,
            # The ledger keeps one settled outcome per prediction, so under this
            # pipeline the outcome id *is* the prediction id. The drift report
            # reads ``outcome_id`` only into its payload: it never groups or
            # de-duplicates on it, so two rows cannot silently merge (#765 N3).
            outcome_id=sample.prediction_id,
            probability=sample.probability,
            outcome=float(sample.outcome),
            realized_at=sample.realized_at,
            source="ledger",
            horizon=sample.horizon,
            regime=by_stamp[sample.as_of].hmm,
        )
        for sample in samples
        if sample.as_of in by_stamp
    ]
    try:
        report = build_drift_report(
            points,
            as_of=stamp,
            window_days=window_days,
            baseline_days=baseline_days,
            min_samples=min_samples,
            regime_source=MODEL_FAMILY,
            regime_version=MODEL_VERSION,
        )
    except (DriftError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    payload = report.to_dict()
    if as_json:
        _emit_json(payload)
        return
    typer.echo(
        f"status={payload['status']} regime_source={payload['regime_source']} "
        f"regime_version={payload['regime_version']} slices={len(payload['slices'])}"
    )
    for item in payload["slices"]:
        if item["kind"] != "regime":
            continue
        typer.echo(
            f"regime {item['label']}: status={item['status']} "
            f"recent={item['n_recent']} baseline={item['n_baseline']}"
        )


if __name__ == "__main__":
    main()
