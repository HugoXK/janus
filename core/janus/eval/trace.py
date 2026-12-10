"""Trace-level evaluation for a read-only research agent (#142 follow-up).

A final answer can look cited while the trace that produced it used a document
published after the cut, skipped citations on half its claims, or looped past
its budget. This module scores the *trace*, not the prose:

* every claim's citation coverage and the weakest citation;
* a temporal-leak count when a citation's ``published_at`` is after the step's
  ``as_of``;
* step budget, write-tool calls and repeated identical calls;
* judge calibration: agreement, Cohen's kappa and a confusion matrix against
  gold labels, so a judge that always says "supported" is visible.

The input is one JSON object per line, defined in ``docs/EVAL.md``. The module
is pure: no store, no network, no clock and no randomness. It is a measurement,
not advice and not a correctness proof.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

MAX_TRACE_STEPS = 10_000
#: Known mutating tools; a trace that calls one is reported, not hidden.
WRITE_TOOLS = frozenset(
    {
        "janus_thesis_create",
        "janus_thesis_transition",
        "janus_forecast_create",
        "janus_forecast_settle",
        "janus_review_debrief",
        "janus_mcp_approval_decide",
    }
)


class TraceError(ValueError):
    """A trace line or option cannot be evaluated."""


def _aware(value: Any, *, field: str, step: int | None = None) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str) and value:
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            where = f"step {step}: " if step is not None else ""
            raise TraceError(f"{where}{field} is not an ISO-8601 timestamp") from exc
    else:
        where = f"step {step}: " if step is not None else ""
        raise TraceError(f"{where}{field} must be an ISO-8601 timestamp")
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        where = f"step {step}: " if step is not None else ""
        raise TraceError(f"{where}{field} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _positive_int(value: Any, *, field: str, step: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        where = f"step {step}: " if step is not None else ""
        raise TraceError(f"{where}{field} must be an integer >= 1")
    return value


def _bool_or_none(value: Any, *, field: str, step: int) -> Optional[bool]:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise TraceError(f"step {step}: {field} must be true, false or null")
    return value


@dataclass(frozen=True)
class TraceCitation:
    observation_id: str
    start: int
    end: int
    published_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if not isinstance(self.observation_id, str) or not self.observation_id:
            raise TraceError("citation observation_id must be non-empty")
        if (
            isinstance(self.start, bool)
            or not isinstance(self.start, int)
            or self.start < 0
        ):
            raise TraceError("citation start must be an integer >= 0")
        if (
            isinstance(self.end, bool)
            or not isinstance(self.end, int)
            or self.end <= self.start
        ):
            raise TraceError("citation end must be an integer greater than start")

    def is_lookahead(self, as_of: datetime) -> bool:
        return self.published_at is not None and self.published_at > as_of

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "start": self.start,
            "end": self.end,
            "published_at": (
                self.published_at.isoformat() if self.published_at is not None else None
            ),
        }


@dataclass(frozen=True)
class TraceStep:
    step: int
    tool: str
    as_of: datetime
    arguments_digest: str
    citations: tuple[TraceCitation, ...]
    claim: Optional[str]
    judge_supported: Optional[bool]
    gold_supported: Optional[bool]

    @property
    def is_write(self) -> bool:
        return self.tool in WRITE_TOOLS

    def lookahead(self) -> bool:
        return any(citation.is_lookahead(self.as_of) for citation in self.citations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "tool": self.tool,
            "as_of": self.as_of.isoformat(),
            "arguments_digest": self.arguments_digest,
            "claim": self.claim,
            "citations": [citation.to_dict() for citation in self.citations],
            "judge_supported": self.judge_supported,
            "gold_supported": self.gold_supported,
        }


@dataclass(frozen=True)
class Confusion:
    true_positive: int = 0
    true_negative: int = 0
    false_positive: int = 0
    false_negative: int = 0

    @property
    def n(self) -> int:
        return (
            self.true_positive
            + self.true_negative
            + self.false_positive
            + self.false_negative
        )

    @property
    def agreement(self) -> Optional[float]:
        if self.n == 0:
            return None
        return (self.true_positive + self.true_negative) / self.n

    @property
    def kappa(self) -> Optional[float]:
        if self.n == 0:
            return None
        judge_one = (self.true_positive + self.false_positive) / self.n
        gold_one = (self.true_positive + self.false_negative) / self.n
        expected = judge_one * gold_one + (1.0 - judge_one) * (1.0 - gold_one)
        if math.isclose(expected, 1.0):
            return None
        agreement = self.agreement
        if agreement is None:
            return None
        return (agreement - expected) / (1.0 - expected)

    def to_dict(self) -> dict[str, Any]:
        return {
            "true_positive": self.true_positive,
            "true_negative": self.true_negative,
            "false_positive": self.false_positive,
            "false_negative": self.false_negative,
            "n": self.n,
            "agreement": self.agreement,
            "kappa": self.kappa,
        }


@dataclass(frozen=True)
class TraceReport:
    steps: int
    claims: int
    cited_claims: int
    uncited_claims: int
    lookahead_claims: int
    write_steps: int
    tools: tuple[str, ...]
    repeated_calls: int
    max_steps: int
    budget_ok: bool
    confusion: Confusion
    steps_digest: str = ""
    trace_hash: str = ""

    @property
    def citation_coverage(self) -> Optional[float]:
        if self.claims == 0:
            return None
        return self.cited_claims / self.claims

    def to_dict(self) -> dict[str, Any]:
        return {
            "steps": self.steps,
            "claims": self.claims,
            "cited_claims": self.cited_claims,
            "uncited_claims": self.uncited_claims,
            "citation_coverage": self.citation_coverage,
            "lookahead_claims": self.lookahead_claims,
            "write_steps": self.write_steps,
            "tools": list(self.tools),
            "repeated_calls": self.repeated_calls,
            "max_steps": self.max_steps,
            "budget_ok": self.budget_ok,
            "judge": self.confusion.to_dict(),
            "steps_digest": self.steps_digest,
            "trace_hash": self.trace_hash,
        }


def _digest(payload: Any) -> str:
    body = {key: value for key, value in payload.items() if key != "trace_hash"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _steps_digest(steps: Iterable[TraceStep]) -> str:
    """Digest of the ordered step content; aggregates alone cannot tell two traces apart."""
    return _digest({"steps": [step.to_dict() for step in steps]})


def _arguments_digest(arguments: Any, step: int) -> str:
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        raise TraceError(f"step {step}: arguments must be an object")
    try:
        body = json.dumps(arguments, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TraceError(f"step {step}: arguments are not JSON-serialisable") from exc
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def parse_step(raw: Mapping[str, Any], *, previous: int) -> TraceStep:
    if not isinstance(raw, Mapping):
        raise TraceError("each trace line must be a JSON object")
    step = _positive_int(raw.get("step"), field="step")
    if step <= previous:
        raise TraceError(
            f"step {step}: steps must strictly increase; the previous was {previous}"
        )
    tool = raw.get("tool")
    if not isinstance(tool, str) or not tool.strip():
        raise TraceError(f"step {step}: tool must be a non-empty string")
    as_of = _aware(raw.get("as_of"), field="as_of", step=step)
    citations_raw = raw.get("citations", [])
    if citations_raw is None:
        citations_raw = []
    if not isinstance(citations_raw, list):
        raise TraceError(
            f"step {step}: citations must be a list, not {type(citations_raw).__name__}"
        )
    citations: list[TraceCitation] = []
    for index, entry in enumerate(citations_raw):
        if not isinstance(entry, Mapping):
            raise TraceError(f"step {step}: citation {index} must be an object")
        observation_id = entry.get("observation_id")
        if not isinstance(observation_id, str) or not observation_id:
            raise TraceError(
                f"step {step}: citation {index} needs a non-empty observation_id"
            )
        try:
            citations.append(
                TraceCitation(
                    observation_id=observation_id,
                    start=entry["start"],
                    end=entry["end"],
                    published_at=(
                        _aware(entry["published_at"], field="published_at", step=step)
                        if entry.get("published_at") is not None
                        else None
                    ),
                )
            )
        except KeyError as exc:
            raise TraceError(
                f"step {step}: citation {index} is missing {exc.args[0]}"
            ) from exc
    claim = raw.get("claim")
    if claim is not None and (not isinstance(claim, str) or not claim.strip()):
        raise TraceError(f"step {step}: claim must be a non-empty string or null")
    return TraceStep(
        step=step,
        tool=tool.strip(),
        as_of=as_of,
        arguments_digest=_arguments_digest(raw.get("arguments"), step),
        citations=tuple(citations),
        claim=claim.strip() if isinstance(claim, str) else None,
        judge_supported=_bool_or_none(raw.get("judge_supported"), field="judge_supported", step=step),
        gold_supported=_bool_or_none(raw.get("gold_supported"), field="gold_supported", step=step),
    )


def load_trace(path: str | Path) -> tuple[TraceStep, ...]:
    target = Path(path)
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise TraceError(f"cannot read trace {target}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise TraceError(
            f"trace {target} is not valid UTF-8: byte {exc.start} {exc.reason}"
        ) from exc
    steps: list[TraceStep] = []
    previous = 0
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise TraceError(f"{target}:{number} is not valid JSON: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise TraceError(f"{target}:{number} must hold a JSON object")
        try:
            step = parse_step(raw, previous=previous)
        except TraceError as exc:
            raise TraceError(f"{target}:{number}: {exc}") from exc
        steps.append(step)
        previous = step.step
        if len(steps) > MAX_TRACE_STEPS:
            raise TraceError(
                f"trace has more than {MAX_TRACE_STEPS} steps; refusing an unbounded file"
            )
    if not steps:
        raise TraceError(f"trace {target} has no steps")
    return tuple(steps)


def evaluate_trace(steps: Iterable[TraceStep], *, max_steps: int = 50) -> TraceReport:
    ordered = tuple(steps)
    if not ordered:
        raise TraceError("trace has no steps")
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
        raise TraceError("max_steps must be an integer >= 1")
    claims = [step for step in ordered if step.claim is not None]
    cited = [step for step in claims if step.citations]
    lookahead = [step for step in ordered if step.lookahead()]
    repeated = 0
    for previous, current in zip(ordered, ordered[1:]):
        if (current.tool, current.arguments_digest) == (
            previous.tool,
            previous.arguments_digest,
        ):
            repeated += 1
    true_positive = true_negative = false_positive = false_negative = 0
    for step in ordered:
        if step.judge_supported is None or step.gold_supported is None:
            continue
        if step.judge_supported and step.gold_supported:
            true_positive += 1
        elif step.judge_supported:
            false_positive += 1
        elif step.gold_supported:
            false_negative += 1
        else:
            true_negative += 1
    confusion = Confusion(
        true_positive=true_positive,
        true_negative=true_negative,
        false_positive=false_positive,
        false_negative=false_negative,
    )
    report = TraceReport(
        steps=len(ordered),
        claims=len(claims),
        cited_claims=len(cited),
        uncited_claims=len(claims) - len(cited),
        lookahead_claims=len(lookahead),
        write_steps=sum(1 for step in ordered if step.is_write),
        tools=tuple(sorted({step.tool for step in ordered})),
        repeated_calls=repeated,
        max_steps=max_steps,
        budget_ok=len(ordered) <= max_steps,
        confusion=confusion,
        steps_digest=_steps_digest(ordered),
    )
    payload = report.to_dict()
    payload["trace_hash"] = _digest(payload)
    return TraceReport(
        **{
            **report.__dict__,
            "trace_hash": payload["trace_hash"],
        }
    )


def trace_payload(report: TraceReport) -> dict[str, Any]:
    payload = report.to_dict()
    payload["trace_hash"] = _digest(payload)
    return payload
