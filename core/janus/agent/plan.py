"""Bounded, read-only research plans and their operator approval (#44 follow-up).

An agent is only useful in a research product if a reviewer can say *in advance*
which tools it may call, at which cut, and for how many steps. This module is
that contract. A plan is a small JSON document:

* every step names a registered MCP tool, its arguments, the point-in-time cut
  and a one-line rationale;
* only ``read``-scope tools are accepted, so a plan can never create, settle or
  transition a record;
* every step's ``as_of`` must be at or before the plan's own cut, so a plan
  cannot be authored today and then reach into tomorrow;
* the step count is bounded, ids strictly increase and each step carries a
  canonical argument hash;
* the whole document carries a ``plan_hash`` over every field but itself.

An operator can approve one plan with the existing Ed25519 identity. The
approval is a detached envelope over the plan hash, so moving the approval to a
different plan is detected. Verification is offline and needs only the trusted
public keys; the module never executes a step, reads a store or calls the
network.

The module proves *what an agent was allowed to do*, not that the resulting
answer is true. It is research tooling, not investment advice.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..mcp.registry import load_registry

PLAN_VERSION = "research-plan-v1"
APPROVAL_VERSION = "plan-approval-v1"
ALGORITHM = "ed25519"
MAX_PLAN_BYTES = 256 * 1024
MAX_STEP_BYTES = 64 * 1024
MAX_STEPS = 100
MAX_TEXT = 500
READ = "read"
SIGNATURE_BYTES = 64
PLAN_FIELDS = frozenset(
    {"version", "objective", "as_of", "created_at", "max_steps", "steps", "plan_hash"}
)
STEP_FIELDS = frozenset(
    {"step", "tool", "as_of", "arguments", "why", "argument_hash"}
)
APPROVAL_FIELDS = frozenset(
    {"version", "algorithm", "plan_hash", "approved_at", "signer", "signature"}
)
SIGNED_FIELDS = (
    "version",
    "algorithm",
    "plan_hash",
    "approved_at",
    "signer",
)
#: Argument keys an operator should never hand an automated planner. A read
#: tool that takes a path can still *read* an arbitrary file; these names are
#: the ones that conventionally mean "write here" or "use this credential".
UNSAFE_ARGUMENT_KEYS = frozenset(
    {
        "api_key",
        "credential",
        "credentials",
        "dest",
        "destination",
        "identity",
        "key",
        "out",
        "output",
        "out_path",
        "password",
        "private_key",
        "save",
        "secret",
        "token",
        "write",
        "write_path",
    }
)

_ALLOWED_SCOPES = frozenset({READ})


class PlanError(ValueError):
    """A plan, an approval or a trusted-key set cannot be used.

    ``code`` is stable for callers and safe to print. ``detail`` never includes
    key material or the contents of an argument value.
    """

    def __init__(self, detail: str, *, code: str = "plan_malformed") -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def canonical_bytes(payload: Any) -> bytes:
    """Deterministic RFC-8259 bytes for a digest or a signature."""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        ensure_ascii=False,
    ).encode("utf-8")


def _digest(payload: Any) -> str:
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def _aware(value: Any, *, field: str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str) and value.strip():
        try:
            stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise PlanError(f"{field} is not an ISO-8601 timestamp") from exc
    else:
        raise PlanError(f"{field} must be an ISO-8601 timestamp")
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise PlanError(f"{field} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _integer(value: Any, *, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlanError(f"{field} must be an integer")
    if value < minimum or value > maximum:
        raise PlanError(f"{field} must be in {minimum}..{maximum}, got {value}")
    return value


def _text(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{field} must be a non-empty string")
    cleaned = value.strip()
    if len(cleaned) > MAX_TEXT:
        raise PlanError(f"{field} must be at most {MAX_TEXT} characters")
    return cleaned


def _unsafe_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in UNSAFE_ARGUMENT_KEYS:
        return True
    return any(normalized.endswith("_" + suffix) for suffix in UNSAFE_ARGUMENT_KEYS)


def _check_arguments(value: Any, *, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise PlanError(f"{where}: arguments must be an object")
    checked: dict[str, Any] = {}
    for raw_key, raw_value in value.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise PlanError(f"{where}: every argument key must be a non-empty string")
        key = raw_key.strip()
        if _unsafe_key(key):
            raise PlanError(
                f"{where}: argument {key!r} is not allowed in a read-only plan",
                code="plan_unsafe_argument",
            )
        if isinstance(raw_value, Mapping):
            checked[key] = _check_arguments(raw_value, where=f"{where}.{key}")
        elif isinstance(raw_value, list):
            items: list[Any] = []
            for index, item in enumerate(raw_value):
                if isinstance(item, Mapping):
                    items.append(
                        _check_arguments(item, where=f"{where}.{key}[{index}]")
                    )
                elif isinstance(item, (str, int, float, bool)) or item is None:
                    if isinstance(item, str) and len(item) > 4096:
                        raise PlanError(f"{where}: {key}[{index}] is too long")
                    items.append(item)
                else:
                    raise PlanError(
                        f"{where}: {key}[{index}] must be a JSON scalar or object"
                    )
            checked[key] = items
        elif isinstance(raw_value, str):
            if len(raw_value) > 4096:
                raise PlanError(f"{where}: {key} is too long")
            checked[key] = raw_value
        elif isinstance(raw_value, (int, float, bool)) or raw_value is None:
            checked[key] = raw_value
        else:
            raise PlanError(f"{where}: {key} must be JSON-serialisable")
    try:
        body = canonical_bytes(checked)
    except (TypeError, ValueError) as exc:
        raise PlanError(f"{where}: arguments are not JSON-serialisable") from exc
    if len(body) > MAX_STEP_BYTES:
        raise PlanError(
            f"{where}: arguments exceed {MAX_STEP_BYTES} bytes", code="plan_budget"
        )
    return checked


@dataclass(frozen=True)
class PlanStep:
    step: int
    tool: str
    as_of: datetime
    arguments: dict[str, Any]
    why: str
    argument_hash: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.tool, str) or not self.tool.strip():
            raise PlanError(f"step {self.step}: tool must be a non-empty string")
        object.__setattr__(self, "tool", self.tool.strip())
        object.__setattr__(self, "as_of", _aware(self.as_of, field=f"step {self.step}: as_of"))
        object.__setattr__(self, "why", _text(self.why, field=f"step {self.step}: why"))
        object.__setattr__(
            self,
            "arguments",
            _check_arguments(self.arguments, where=f"step {self.step}"),
        )
        object.__setattr__(self, "argument_hash", _digest(self.arguments))

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "tool": self.tool,
            "as_of": _stamp(self.as_of),
            "arguments": self.arguments,
            "why": self.why,
            "argument_hash": self.argument_hash,
        }


@dataclass(frozen=True)
class ResearchPlan:
    objective: str
    as_of: datetime
    created_at: datetime
    max_steps: int
    steps: tuple[PlanStep, ...]
    version: str = PLAN_VERSION
    plan_hash: str = ""

    def __post_init__(self) -> None:
        if self.version != PLAN_VERSION:
            raise PlanError(
                f"unsupported plan version {self.version!r}; expected {PLAN_VERSION!r}"
            )
        object.__setattr__(
            self, "objective", _text(self.objective, field="objective")
        )
        as_of = _aware(self.as_of, field="as_of")
        created_at = _aware(self.created_at, field="created_at")
        if created_at > as_of:
            raise PlanError(
                "created_at must not be after the plan's as_of cut",
                code="plan_future_cut",
            )
        object.__setattr__(self, "as_of", as_of)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(
            self,
            "max_steps",
            _integer(self.max_steps, field="max_steps", minimum=1, maximum=MAX_STEPS),
        )
        steps = tuple(self.steps)
        if not steps:
            raise PlanError("a plan needs at least one step")
        if len(steps) > self.max_steps:
            raise PlanError(
                f"plan has {len(steps)} steps but max_steps is {self.max_steps}",
                code="plan_budget",
            )
        previous = 0
        for step in steps:
            if step.step <= previous:
                raise PlanError(
                    f"step {step.step}: ids must strictly increase; the previous was {previous}"
                )
            if step.as_of > as_of:
                raise PlanError(
                    f"step {step.step}: as_of is after the plan cut {_stamp(as_of)}",
                    code="plan_future_cut",
                )
            previous = step.step
        object.__setattr__(self, "steps", steps)
        computed = _plan_digest(self)
        if self.plan_hash and self.plan_hash != computed:
            raise PlanError(
                "plan_hash does not match the plan body", code="plan_hash_mismatch"
            )
        object.__setattr__(self, "plan_hash", computed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "objective": self.objective,
            "as_of": _stamp(self.as_of),
            "created_at": _stamp(self.created_at),
            "max_steps": self.max_steps,
            "steps": [step.to_dict() for step in self.steps],
            "plan_hash": self.plan_hash,
        }

    def replay(self) -> tuple[dict[str, Any], ...]:
        """The canonical calls an executor would run, in order.

        This is intentionally data, not a side effect: a reviewer can diff the
        replay of two plans without a store or a network.
        """

        return tuple(
            {
                "step": step.step,
                "tool": step.tool,
                "as_of": _stamp(step.as_of),
                "arguments": step.arguments,
                "argument_hash": step.argument_hash,
            }
            for step in self.steps
        )


def _plan_body(plan: ResearchPlan) -> dict[str, Any]:
    return {
        "version": plan.version,
        "objective": plan.objective,
        "as_of": _stamp(plan.as_of),
        "created_at": _stamp(plan.created_at),
        "max_steps": plan.max_steps,
        "steps": [
            {
                "step": step.step,
                "tool": step.tool,
                "as_of": _stamp(step.as_of),
                "arguments": step.arguments,
                "why": step.why,
            }
            for step in plan.steps
        ],
    }


def _plan_digest(plan: ResearchPlan) -> str:
    return _digest(_plan_body(plan))


def _tool_scopes() -> dict[str, str]:
    return load_registry().scopes


def _require_read_tool(tool: str, *, step: int) -> None:
    scopes = _tool_scopes()
    if tool not in scopes:
        raise PlanError(
            f"step {step}: unknown MCP tool {tool!r}", code="plan_unknown_tool"
        )
    if scopes[tool] not in _ALLOWED_SCOPES:
        raise PlanError(
            f"step {step}: tool {tool!r} has scope {scopes[tool]!r}; "
            "a research plan may only call read tools",
            code="plan_write_tool",
        )


def parse_step(raw: Mapping[str, Any]) -> PlanStep:
    if not isinstance(raw, Mapping):
        raise PlanError("each plan step must be an object")
    unknown = set(raw) - STEP_FIELDS
    if unknown:
        raise PlanError("step has unexpected field(s): " + ", ".join(sorted(unknown)))
    missing = [field for field in ("step", "tool", "as_of", "why") if field not in raw]
    if missing:
        raise PlanError("step is missing " + ", ".join(missing))
    step = _integer(raw["step"], field="step", minimum=1, maximum=MAX_STEPS)
    tool = _text(raw["tool"], field=f"step {step}: tool")
    _require_read_tool(tool, step=step)
    parsed = PlanStep(
        step=step,
        tool=tool,
        as_of=_aware(raw["as_of"], field=f"step {step}: as_of"),
        arguments=_check_arguments(raw.get("arguments"), where=f"step {step}"),
        why=_text(raw["why"], field=f"step {step}: why"),
    )
    declared = raw.get("argument_hash")
    if declared is not None and declared != parsed.argument_hash:
        raise PlanError(
            f"step {step}: argument_hash does not match the arguments",
            code="plan_hash_mismatch",
        )
    return parsed


def parse_plan(raw: Mapping[str, Any]) -> ResearchPlan:
    if not isinstance(raw, Mapping):
        raise PlanError("a plan must be a JSON object")
    unknown = set(raw) - PLAN_FIELDS
    if unknown:
        raise PlanError("plan has unexpected field(s): " + ", ".join(sorted(unknown)))
    missing = [
        field
        for field in ("version", "objective", "as_of", "created_at", "max_steps", "steps")
        if field not in raw
    ]
    if missing:
        raise PlanError("plan is missing " + ", ".join(missing))
    if not isinstance(raw["version"], str):
        raise PlanError("version must be a string")
    steps_raw = raw["steps"]
    if not isinstance(steps_raw, list):
        raise PlanError("steps must be a list")
    steps = tuple(parse_step(entry) for entry in steps_raw)
    declared = raw.get("plan_hash")
    if declared is not None and not isinstance(declared, str):
        raise PlanError("plan_hash must be a string")
    return ResearchPlan(
        objective=raw["objective"],
        as_of=_aware(raw["as_of"], field="as_of"),
        created_at=_aware(raw["created_at"], field="created_at"),
        max_steps=raw["max_steps"],
        steps=steps,
        version=raw["version"],
        plan_hash=declared or "",
    )


def load_plan(path: str | Path) -> ResearchPlan:
    target = Path(path)
    try:
        body = target.read_bytes()
    except OSError as exc:
        raise PlanError(f"cannot read plan {target}: {exc}") from exc
    if len(body) > MAX_PLAN_BYTES:
        raise PlanError(
            f"plan {target} exceeds {MAX_PLAN_BYTES} bytes", code="plan_budget"
        )
    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PlanError(f"plan {target} is not valid JSON: {exc}") from exc
    return parse_plan(raw)


def plan_document(plan: ResearchPlan) -> dict[str, Any]:
    return plan.to_dict()


@dataclass(frozen=True)
class Approval:
    plan_hash: str
    approved_at: datetime
    public_key_b64: str
    fingerprint: str
    signature: str
    version: str = APPROVAL_VERSION
    algorithm: str = ALGORITHM

    def __post_init__(self) -> None:
        if self.version != APPROVAL_VERSION:
            raise PlanError(
                f"unsupported approval version {self.version!r}; "
                f"expected {APPROVAL_VERSION!r}"
            )
        if self.algorithm != ALGORITHM:
            raise PlanError(
                f"unsupported approval algorithm {self.algorithm!r}; "
                f"expected {ALGORITHM!r}"
            )
        if not isinstance(self.plan_hash, str) or len(self.plan_hash) != 64:
            raise PlanError("approval plan_hash must be a 64-character digest")
        object.__setattr__(
            self, "approved_at", _aware(self.approved_at, field="approved_at")
        )
        raw = _read_public_key(self.public_key_b64, field="signer.public_key")
        expected = hashlib.sha256(raw).hexdigest()[:16]
        if self.fingerprint != expected:
            raise PlanError(
                "approval signer fingerprint does not match its public key",
                code="plan_unknown_signer",
            )
        try:
            signature = base64.b64decode(self.signature.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
            raise PlanError("approval signature is not base64") from exc
        if len(signature) != SIGNATURE_BYTES:
            raise PlanError(
                f"approval signature must be {SIGNATURE_BYTES} bytes"
            )

    def signed_payload(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "algorithm": self.algorithm,
            "plan_hash": self.plan_hash,
            "approved_at": _stamp(self.approved_at),
            "signer": {
                "public_key": self.public_key_b64,
                "fingerprint": self.fingerprint,
            },
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.signed_payload(), "signature": self.signature}


def _read_public_key(value: Any, *, field: str) -> bytes:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{field} must be a base64 string", code="plan_unknown_signer")
    try:
        raw = base64.b64decode(value.strip().encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise PlanError(f"{field} is not base64", code="plan_unknown_signer") from exc
    if len(raw) != 32:
        raise PlanError(
            f"{field} must decode to 32 bytes, got {len(raw)}",
            code="plan_unknown_signer",
        )
    return raw


def parse_approval(raw: Mapping[str, Any]) -> Approval:
    if not isinstance(raw, Mapping):
        raise PlanError("an approval must be a JSON object")
    unknown = set(raw) - APPROVAL_FIELDS
    if unknown:
        raise PlanError(
            "approval has unexpected field(s): " + ", ".join(sorted(unknown))
        )
    missing = [field for field in APPROVAL_FIELDS if field not in raw]
    if missing:
        raise PlanError("approval is missing " + ", ".join(missing))
    signer = raw["signer"]
    if not isinstance(signer, Mapping):
        raise PlanError("approval signer must be an object")
    unknown = set(signer) - {"public_key", "fingerprint"}
    if unknown:
        raise PlanError(
            "approval signer has unexpected field(s): " + ", ".join(sorted(unknown))
        )
    if "public_key" not in signer or "fingerprint" not in signer:
        raise PlanError("approval signer needs public_key and fingerprint")
    signature = raw["signature"]
    if not isinstance(signature, str):
        raise PlanError("approval signature must be a base64 string")
    for field in ("version", "algorithm", "plan_hash"):
        if not isinstance(raw[field], str):
            raise PlanError(f"approval {field} must be a string")
    return Approval(
        plan_hash=raw["plan_hash"],
        approved_at=_aware(raw["approved_at"], field="approved_at"),
        public_key_b64=signer["public_key"],
        fingerprint=signer["fingerprint"],
        signature=signature,
        version=raw["version"],
        algorithm=raw["algorithm"],
    )


def load_approval(path: str | Path) -> Approval:
    target = Path(path)
    try:
        body = target.read_bytes()
    except OSError as exc:
        raise PlanError(f"cannot read approval {target}: {exc}") from exc
    if len(body) > MAX_PLAN_BYTES:
        raise PlanError(
            f"approval {target} exceeds {MAX_PLAN_BYTES} bytes", code="plan_budget"
        )
    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PlanError(f"approval {target} is not valid JSON: {exc}") from exc
    return parse_approval(raw)


def approve_plan(
    plan: ResearchPlan,
    identity: Any,
    *,
    approved_at: datetime | None = None,
) -> Approval:
    """Sign one plan's hash with an :class:`janus.share.keys.Identity`."""

    stamp = _aware(approved_at or datetime.now(timezone.utc), field="approved_at")
    if stamp < plan.created_at:
        raise PlanError(
            "approved_at must not be before the plan's created_at",
            code="plan_future_cut",
        )
    signature = identity.sign(canonical_bytes({
        "version": APPROVAL_VERSION,
        "algorithm": ALGORITHM,
        "plan_hash": plan.plan_hash,
        "approved_at": _stamp(stamp),
        "signer": {
            "public_key": identity.public_key_b64(),
            "fingerprint": identity.fingerprint(),
        },
    }))
    return Approval(
        plan_hash=plan.plan_hash,
        approved_at=stamp,
        public_key_b64=identity.public_key_b64(),
        fingerprint=identity.fingerprint(),
        signature=base64.b64encode(signature).decode("ascii"),
    )


def _trusted_keys(trusted: Mapping[str, bytes | str]) -> dict[str, bytes]:
    checked: dict[str, bytes] = {}
    for fingerprint, key in trusted.items():
        if not isinstance(fingerprint, str) or not fingerprint:
            raise PlanError("trusted fingerprint must be a non-empty string")
        if isinstance(key, str):
            raw = _read_public_key(key, field=f"trusted key {fingerprint}")
        elif isinstance(key, (bytes, bytearray)) and len(key) == 32:
            raw = bytes(key)
        else:
            raise PlanError(
                f"trusted key {fingerprint} must be 32 raw bytes or base64",
                code="plan_unknown_signer",
            )
        expected = hashlib.sha256(raw).hexdigest()[:16]
        if expected != fingerprint:
            raise PlanError(
                f"trusted fingerprint {fingerprint} does not match its key",
                code="plan_unknown_signer",
            )
        checked[fingerprint] = raw
    return checked


def verify_approval(
    approval: Approval,
    plan: ResearchPlan,
    trusted: Mapping[str, bytes | str],
) -> None:
    if approval.plan_hash != plan.plan_hash:
        raise PlanError(
            "approval is for a different plan hash",
            code="plan_approval_mismatch",
        )
    keys = _trusted_keys(trusted)
    if not keys:
        raise PlanError("no trusted approval keys were supplied", code="plan_unknown_signer")
    public_key = keys.get(approval.fingerprint)
    if public_key is None:
        raise PlanError(
            f"approval signer {approval.fingerprint!r} is not trusted",
            code="plan_unknown_signer",
        )
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise PlanError(
            "verifying an approval needs the 'cryptography' dependency",
            code="plan_signature_unavailable",
        ) from exc
    signature = base64.b64decode(approval.signature.encode("ascii"), validate=True)
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            signature, canonical_bytes(approval.signed_payload())
        )
    except InvalidSignature as exc:
        raise PlanError(
            "approval signature does not cover this plan", code="plan_bad_signature"
        ) from exc


def verify_plan(
    raw: Mapping[str, Any],
    *,
    approval: Mapping[str, Any] | None = None,
    trusted: Mapping[str, bytes | str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate a plan and, when supplied, its detached approval.

    Returns a small report instead of raising so the CLI can print one stable
    shape. ``status`` is ``valid`` or ``invalid``; on failure ``code`` names the
    first refusal. The pure parse helpers still raise :class:`PlanError`.
    """

    try:
        plan = parse_plan(raw)
        if approval is not None:
            parsed = parse_approval(approval)
            if now is not None and parsed.approved_at > _aware(now, field="now"):
                raise PlanError(
                    "approval is dated after the verification instant",
                    code="plan_not_yet_approved",
                )
            verify_approval(parsed, plan, trusted or {})
        return {
            "status": "valid",
            "code": "",
            "objective": plan.objective,
            "as_of": _stamp(plan.as_of),
            "steps": len(plan.steps),
            "max_steps": plan.max_steps,
            "plan_hash": plan.plan_hash,
            "approved": approval is not None,
            "signer": parsed.fingerprint if approval is not None else "",
        }
    except PlanError as exc:
        return {
            "status": "invalid",
            "code": exc.code,
            "reason": exc.detail,
            "plan_hash": "",
            "approved": False,
            "signer": "",
        }


__all__ = [
    "APPROVAL_VERSION",
    "MAX_STEPS",
    "PLAN_VERSION",
    "Approval",
    "PlanError",
    "PlanStep",
    "ResearchPlan",
    "approve_plan",
    "canonical_bytes",
    "load_approval",
    "load_plan",
    "parse_approval",
    "parse_plan",
    "parse_step",
    "plan_document",
    "verify_approval",
    "verify_plan",
]
