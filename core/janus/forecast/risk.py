"""Model risk scorecard and approval workflow (#135).

A model is not promotable because a dashboard says so. Promotion needs a written
card (owner, limitations, validation evidence, monitoring thresholds), an
approval record from a reviewer who is not the owner, and a monitoring reading
that has not breached its fail threshold. This module computes that verdict from
stored files; there is no RNG, no wall clock, and no execution path.

Cards and approvals live next to the model registry in ``$JANUS_HOME/risk/``.
Each card carries its own digest and each approval links to the previous one, so
an edit to either is detected rather than trusted.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..config import load_settings

RISK_VERSION = "model-risk-v1"

DECISIONS = ("approve", "reject")
DIRECTIONS = ("higher_is_worse", "lower_is_worse")


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class RiskError(ValueError):
    """Base class for risk-scorecard failures."""


class InvalidRiskCard(RiskError):
    """A card field, threshold, or timestamp is malformed."""


class InvalidApproval(RiskError):
    """An approval field, decision, or reviewer is malformed."""


class RiskCardNotFound(RiskError):
    """No card exists for the artifact id."""


class RiskCardConflict(RiskError):
    """Writing a card would overwrite a different card without an expectation."""


class RiskIntegrityError(RiskError):
    """A stored card digest or approval chain does not recompute."""


def _aware(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidRiskCard(f"{label} is not ISO-8601: {value}") from exc
    else:
        raise InvalidRiskCard(f"{label} must be an ISO-8601 string or datetime")
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise InvalidRiskCard(f"{label} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRiskCard(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise InvalidRiskCard(f"{label} must be finite")
    return number


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _safe_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise RiskError(f"{label} must match [A-Za-z0-9][A-Za-z0-9._-]*")
    return value


@dataclass(frozen=True)
class RiskThreshold:
    metric: str
    warn: float
    fail: float
    direction: str = "higher_is_worse"

    def __post_init__(self) -> None:
        if not isinstance(self.metric, str) or not self.metric:
            raise InvalidRiskCard("threshold metric must be a non-empty string")
        object.__setattr__(self, "warn", _number(self.warn, f"{self.metric} warn"))
        object.__setattr__(self, "fail", _number(self.fail, f"{self.metric} fail"))
        if self.direction not in DIRECTIONS:
            raise InvalidRiskCard(
                f"threshold {self.metric} direction must be one of "
                f"{', '.join(DIRECTIONS)}"
            )
        if self.direction == "higher_is_worse" and not self.fail > self.warn:
            raise InvalidRiskCard(
                f"threshold {self.metric} needs fail > warn when higher is worse"
            )
        if self.direction == "lower_is_worse" and not self.fail < self.warn:
            raise InvalidRiskCard(
                f"threshold {self.metric} needs fail < warn when lower is worse"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "warn": self.warn,
            "fail": self.fail,
            "direction": self.direction,
        }


@dataclass(frozen=True)
class RiskCard:
    artifact_id: str
    owner: str
    as_of: datetime
    validation: dict[str, float]
    limitations: tuple[str, ...]
    thresholds: tuple[RiskThreshold, ...]
    monitoring_window_days: int = 30
    notes: str = ""
    version: str = RISK_VERSION
    digest: str = ""

    def __post_init__(self) -> None:
        try:
            _safe_id(self.artifact_id, "artifact_id")
        except RiskError as exc:
            raise InvalidRiskCard(str(exc)) from exc
        if not isinstance(self.owner, str) or not self.owner.strip():
            raise InvalidRiskCard("owner must be a non-empty string")
        object.__setattr__(self, "owner", self.owner.strip())
        object.__setattr__(self, "as_of", _aware(self.as_of, "card as_of"))
        if not isinstance(self.validation, dict):
            raise InvalidRiskCard("validation must be an object")
        cleaned: dict[str, float] = {}
        for name, value in self.validation.items():
            key = str(name)
            if not key:
                raise InvalidRiskCard("validation keys must be non-empty")
            cleaned[key] = _number(value, f"validation {key}")
        object.__setattr__(self, "validation", cleaned)
        if not isinstance(self.limitations, tuple) or not self.limitations:
            raise InvalidRiskCard("limitations must be a non-empty tuple")
        if any(not isinstance(item, str) or not item.strip() for item in self.limitations):
            raise InvalidRiskCard("limitations must be non-empty strings")
        if not isinstance(self.thresholds, tuple) or not self.thresholds:
            raise InvalidRiskCard("thresholds must be a non-empty tuple")
        object.__setattr__(
            self,
            "thresholds",
            tuple(sorted(self.thresholds, key=lambda item: item.metric)),
        )
        metrics = [item.metric for item in self.thresholds]
        if len(set(metrics)) != len(metrics):
            raise InvalidRiskCard("threshold metrics must be unique")
        if isinstance(self.monitoring_window_days, bool) or not isinstance(
            self.monitoring_window_days, int
        ):
            raise InvalidRiskCard("monitoring_window_days must be an integer")
        if self.monitoring_window_days < 1:
            raise InvalidRiskCard("monitoring_window_days must be positive")
        if not isinstance(self.notes, str):
            raise InvalidRiskCard("notes must be a string")
        if self.version != RISK_VERSION:
            raise InvalidRiskCard(f"unsupported risk version: {self.version}")
        expected = _sha(self._content())
        if self.digest and self.digest != expected:
            raise InvalidRiskCard("card digest does not match its content")
        object.__setattr__(self, "digest", expected)

    def _content(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "artifact_id": self.artifact_id,
            "owner": self.owner,
            "as_of": self.as_of.isoformat(),
            "validation": dict(sorted(self.validation.items())),
            "limitations": list(self.limitations),
            "thresholds": [
                item.to_dict() for item in sorted(self.thresholds, key=lambda t: t.metric)
            ],
            "monitoring_window_days": self.monitoring_window_days,
            "notes": self.notes,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._content()
        payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, payload: Any) -> "RiskCard":
        """Build a card from stored or submitted JSON, naming the bad field.

        Every rejection is an ``InvalidRiskCard`` with a dotted path, so a
        caller never sees a bare ``ValueError``/``TypeError`` from a card it did
        not write. Values are not coerced: a list where a string belongs is a
        typed error, not a silent rewrite that changes the digest of what was
        submitted.
        """

        if not isinstance(payload, dict):
            raise InvalidRiskCard("card must be an object")
        for name in ("artifact_id", "owner", "as_of", "validation", "limitations"):
            if name not in payload:
                raise InvalidRiskCard(f"card is missing {name}")

        raw_thresholds = payload.get("thresholds")
        if not isinstance(raw_thresholds, (list, tuple)):
            raise InvalidRiskCard("card.thresholds must be a list of threshold objects")
        thresholds: list[RiskThreshold] = []
        for index, item in enumerate(raw_thresholds):
            if not isinstance(item, dict):
                raise InvalidRiskCard(f"card.thresholds[{index}] must be an object")
            for name in ("metric", "warn", "fail"):
                if name not in item:
                    raise InvalidRiskCard(f"card.thresholds[{index}] is missing {name}")
            thresholds.append(
                RiskThreshold(
                    metric=item["metric"],
                    warn=item["warn"],
                    fail=item["fail"],
                    direction=item.get("direction", "higher_is_worse"),
                )
            )

        raw_limitations = payload["limitations"]
        if not isinstance(raw_limitations, (list, tuple)):
            raise InvalidRiskCard("card.limitations must be a list of strings")
        limitations: list[str] = []
        for index, item in enumerate(raw_limitations):
            if not isinstance(item, str):
                raise InvalidRiskCard(f"card.limitations[{index}] must be a string")
            limitations.append(item)

        raw_validation = payload["validation"]
        if not isinstance(raw_validation, dict):
            raise InvalidRiskCard("card.validation must be an object")

        window = payload.get("monitoring_window_days", 30)
        if isinstance(window, bool) or not isinstance(window, int):
            raise InvalidRiskCard("card.monitoring_window_days must be an integer")

        return cls(
            artifact_id=payload["artifact_id"],
            owner=payload["owner"],
            as_of=_aware(payload["as_of"], "card as_of"),
            validation=dict(raw_validation),
            limitations=tuple(limitations),
            thresholds=tuple(thresholds),
            monitoring_window_days=window,
            notes=payload.get("notes", ""),
            version=payload.get("version", RISK_VERSION),
            digest=payload.get("digest", ""),
        )


@dataclass(frozen=True)
class Approval:
    approval_id: str
    artifact_id: str
    decision: str
    reviewer: str
    rationale: str
    as_of: datetime
    prev_digest: str = ""
    digest: str = ""

    def __post_init__(self) -> None:
        try:
            _safe_id(self.approval_id, "approval_id")
            _safe_id(self.artifact_id, "artifact_id")
        except RiskError as exc:
            raise InvalidApproval(str(exc)) from exc
        if self.decision not in DECISIONS:
            raise InvalidApproval(
                f"decision must be one of {', '.join(DECISIONS)}"
            )
        if not isinstance(self.reviewer, str) or not self.reviewer.strip():
            raise InvalidApproval("reviewer must be a non-empty string")
        object.__setattr__(self, "reviewer", self.reviewer.strip())
        if not isinstance(self.rationale, str) or not self.rationale.strip():
            raise InvalidApproval("rationale must be a non-empty string")
        try:
            object.__setattr__(self, "as_of", _aware(self.as_of, "approval as_of"))
        except InvalidRiskCard as exc:
            raise InvalidApproval(str(exc)) from exc
        expected = _sha(self._content())
        if self.digest and self.digest != expected:
            raise InvalidApproval("approval digest does not match its content")
        object.__setattr__(self, "digest", expected)

    def _content(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "artifact_id": self.artifact_id,
            "decision": self.decision,
            "reviewer": self.reviewer,
            "rationale": self.rationale,
            "as_of": self.as_of.isoformat(),
            "prev_digest": self.prev_digest,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._content()
        payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, payload: Any) -> "Approval":
        if not isinstance(payload, dict):
            raise InvalidApproval("approval must be an object")
        try:
            return cls(
                approval_id=str(payload["approval_id"]),
                artifact_id=str(payload["artifact_id"]),
                decision=str(payload["decision"]),
                reviewer=str(payload["reviewer"]),
                rationale=str(payload["rationale"]),
                as_of=_aware(payload["as_of"], "approval as_of"),
                prev_digest=str(payload.get("prev_digest", "")),
                digest=str(payload.get("digest", "")),
            )
        except KeyError as exc:
            raise InvalidApproval(f"approval is missing {exc}") from exc


@dataclass(frozen=True)
class RiskRecord:
    card: RiskCard
    approvals: tuple[Approval, ...]

    @property
    def digest(self) -> str:
        return _sha(
            {
                "version": RISK_VERSION,
                "card": self.card.digest,
                "approvals": [item.digest for item in self.approvals],
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "risk_version": RISK_VERSION,
            "card": self.card.to_dict(),
            "approvals": [item.to_dict() for item in self.approvals],
        }


class RiskStore:
    """Card and approval files under ``$JANUS_HOME/risk``.

    The card digest and the approval chain are verified on every read. Writes
    are atomic and a card is never replaced without an explicit expectation.
    """

    def __init__(self, root: Optional[Path | str] = None) -> None:
        if root is None:
            root = load_settings().home / "risk"
        self.root = Path(root).expanduser()

    def _path(self, artifact_id: str) -> Path:
        _safe_id(artifact_id, "artifact_id")
        return self.root / f"{artifact_id}.json"

    def load(self, artifact_id: str) -> RiskRecord:
        path = self._path(artifact_id)
        if not path.exists():
            raise RiskCardNotFound(f"risk card not found: {artifact_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise RiskIntegrityError(f"invalid risk card JSON: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("risk_version") != RISK_VERSION:
            raise RiskIntegrityError("unsupported risk card version")
        try:
            card = RiskCard.from_dict(payload.get("card"))
        except RiskError as exc:
            raise RiskIntegrityError(
                f"card does not match its stored content: {exc}"
            ) from exc
        raw_approvals = payload.get("approvals")
        if not isinstance(raw_approvals, list):
            raise RiskIntegrityError("approvals must be a list")
        approvals: list[Approval] = []
        previous = ""
        seen: set[str] = set()
        for entry in raw_approvals:
            try:
                approval = Approval.from_dict(entry)
            except RiskError as exc:
                named = entry.get("approval_id") if isinstance(entry, dict) else None
                prefix = f"approval {named}" if named else "approval"
                raise RiskIntegrityError(
                    f"{prefix} does not match its stored content: {exc}"
                ) from exc
            if approval.artifact_id != card.artifact_id:
                raise RiskIntegrityError(
                    f"approval {approval.approval_id} belongs to "
                    f"{approval.artifact_id}, not {card.artifact_id}"
                )
            if approval.approval_id in seen:
                raise RiskIntegrityError(
                    f"duplicate approval id: {approval.approval_id}"
                )
            seen.add(approval.approval_id)
            if approval.prev_digest != previous:
                raise RiskIntegrityError(
                    f"approval chain broken at {approval.approval_id}"
                )
            previous = approval.digest
            approvals.append(approval)
        return RiskRecord(card=card, approvals=tuple(approvals))

    def _write(self, record: RiskRecord) -> None:
        path = self._path(record.card.artifact_id)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)

    def save(self, card: RiskCard, *, expected_digest: Optional[str] = None) -> RiskRecord:
        path = self._path(card.artifact_id)
        if path.exists():
            current = self.load(card.artifact_id)
            if current.card.digest == card.digest:
                return current
            if expected_digest is None:
                raise RiskCardConflict(
                    f"risk card already exists: {card.artifact_id}; pass the "
                    "current digest to replace it"
                )
            if current.card.digest != expected_digest:
                raise RiskCardConflict(
                    f"expected digest {expected_digest} does not match "
                    f"{current.card.digest}"
                )
            stale = [
                item.approval_id
                for item in current.approvals
                if item.as_of < card.as_of
            ]
            if stale:
                raise RiskCardConflict(
                    "replacing the card at "
                    f"{card.as_of.isoformat()} would invalidate approvals: "
                    + ", ".join(stale)
                )
            record = RiskRecord(card=card, approvals=current.approvals)
        else:
            record = RiskRecord(card=card, approvals=())
        self._write(record)
        return record

    def approve(
        self,
        artifact_id: str,
        *,
        reviewer: str,
        decision: str,
        rationale: str,
        as_of: datetime,
        approval_id: Optional[str] = None,
    ) -> RiskRecord:
        record = self.load(artifact_id)
        stamp = _aware(as_of, "approval as_of")
        if stamp < record.card.as_of:
            raise InvalidApproval(
                f"approval as_of {stamp.isoformat()} predates the card as_of "
                f"{record.card.as_of.isoformat()}"
            )
        # Identity here is unauthenticated free text, so compare it the way a
        # reader would: casing and surrounding space cannot make two spellings
        # of one name into two people.
        if reviewer.strip().casefold() == record.card.owner.casefold():
            raise InvalidApproval("reviewer must not be the card owner")
        identifier = approval_id or f"approval-{len(record.approvals) + 1}"
        if any(item.approval_id == identifier for item in record.approvals):
            raise InvalidApproval(f"duplicate approval id: {identifier}")
        approval = Approval(
            approval_id=identifier,
            artifact_id=artifact_id,
            decision=decision,
            reviewer=reviewer,
            rationale=rationale,
            as_of=stamp,
            prev_digest=record.approvals[-1].digest if record.approvals else "",
        )
        updated = RiskRecord(card=record.card, approvals=record.approvals + (approval,))
        self._write(updated)
        return updated

    def verify(self, artifact_id: str) -> tuple[bool, tuple[str, ...], str]:
        try:
            record = self.load(artifact_id)
        except RiskError as exc:
            return False, (str(exc),), ""
        return True, (), record.digest
