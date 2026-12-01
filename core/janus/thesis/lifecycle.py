"""Explicit, reversible thesis lifecycle transitions with provenance (#144).

A thesis is not strengthened or broken because a dashboard changed colour.
Every transition here is an append-only record that:

* names a new status, a reason, and one or more observation ids;
* is only visible at or after its ``as_of``;
* links to the previous transition's digest, so deleting or reordering an entry
  is detected;
* is reversible: a later transition may restore an earlier status, and it cites
  its own evidence.

The log lives beside the SQLite store under ``$JANUS_HOME/lifecycle``. The
thesis row's ``status`` column is kept in step for existing queries, but the log
is the governance record; ``verify`` fails when the two disagree, so a direct
``update_status`` cannot silently rewrite history.

There is no wall clock in a transition and no execution path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from uuid import uuid4

from ..config import load_settings
from ..memory.models import Observation, Thesis, ThesisStatus, utcnow
from ..memory.store import JanusStore

LIFECYCLE_VERSION = "thesis-lifecycle-v1"

STATUSES = tuple(status.value for status in ThesisStatus)
_SIMPLE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class LifecycleError(ValueError):
    """Base class for thesis-lifecycle failures."""


class InvalidTransition(LifecycleError):
    """A transition field is malformed."""


class ThesisNotFound(LifecycleError):
    """No thesis row has the requested id."""


class ThesisNotVisible(LifecycleError):
    """The thesis or a transition is not visible at the requested cut."""


class MissingEvidence(LifecycleError):
    """An evidence observation does not exist."""


class StaleEvidence(LifecycleError):
    """An evidence observation was published or ingested after the cut."""


class LifecycleConflict(LifecycleError):
    """The stored chain or the thesis row disagrees with the transition log."""


class LifecycleIntegrityError(LifecycleError):
    """A stored lifecycle file is corrupt, reordered, or tampered with."""


def _aware(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidTransition(f"{label} is not ISO-8601: {value}") from exc
    else:
        raise InvalidTransition(f"{label} must be an ISO-8601 string or datetime")
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise InvalidTransition(f"{label} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidTransition(f"{label} must be a non-empty string")
    return value.strip()


def _safe_id(value: Any, label: str) -> str:
    text = _text(value, label)
    if not _SIMPLE_ID.match(text):
        raise InvalidTransition(
            f"{label} may contain only letters, digits, dot, dash, and underscore"
        )
    return text


def _status(value: Any, label: str = "status") -> ThesisStatus:
    if isinstance(value, ThesisStatus):
        return value
    if not isinstance(value, str) or value not in STATUSES:
        raise InvalidTransition(f"{label} must be one of {', '.join(STATUSES)}")
    return ThesisStatus(value)


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()


@dataclass(frozen=True)
class EvidenceRef:
    """The observation a transition cites, snapshotted at transition time.

    The ``raw_hash`` is the provenance digest the source row carried then. A
    later restatement that replaces the row is detected by ``verify`` rather
    than silently changing the meaning of an old transition.
    """

    observation_id: str
    raw_hash: str
    source: str
    published_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "observation_id", _safe_id(self.observation_id, "observation_id")
        )
        object.__setattr__(self, "raw_hash", _text(self.raw_hash, "raw_hash"))
        object.__setattr__(self, "source", _text(self.source, "source"))
        object.__setattr__(
            self, "published_at", _aware(self.published_at, "published_at")
        )

    @classmethod
    def from_observation(cls, observation: Observation) -> "EvidenceRef":
        return cls(
            observation_id=observation.id,
            raw_hash=observation.raw_hash,
            source=observation.source,
            published_at=observation.published_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "raw_hash": self.raw_hash,
            "source": self.source,
            "published_at": self.published_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "EvidenceRef":
        if not isinstance(payload, dict):
            raise InvalidTransition("evidence entry must be an object")
        try:
            return cls(
                observation_id=str(payload["observation_id"]),
                raw_hash=str(payload["raw_hash"]),
                source=str(payload["source"]),
                published_at=_aware(payload["published_at"], "published_at"),
            )
        except KeyError as exc:
            raise InvalidTransition(f"evidence is missing {exc}") from exc


@dataclass(frozen=True)
class Transition:
    transition_id: str
    thesis_id: str
    status: ThesisStatus
    from_status: ThesisStatus
    reason: str
    evidence: tuple[EvidenceRef, ...]
    as_of: datetime
    supersedes: str = ""
    digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "transition_id", _safe_id(self.transition_id, "transition_id")
        )
        object.__setattr__(self, "thesis_id", _safe_id(self.thesis_id, "thesis_id"))
        object.__setattr__(self, "status", _status(self.status))
        object.__setattr__(
            self, "from_status", _status(self.from_status, "from_status")
        )
        object.__setattr__(self, "reason", _text(self.reason, "reason"))
        evidence = tuple(self.evidence)
        if not evidence:
            raise InvalidTransition("a transition must cite at least one observation")
        if len({item.observation_id for item in evidence}) != len(evidence):
            raise InvalidTransition("evidence observation ids must be unique")
        object.__setattr__(self, "evidence", evidence)
        object.__setattr__(self, "as_of", _aware(self.as_of, "as_of"))
        if not isinstance(self.supersedes, str):
            raise InvalidTransition("supersedes must be a string digest")
        expected = _sha(self._content())
        if self.digest and self.digest != expected:
            raise InvalidTransition("transition digest does not match its content")
        object.__setattr__(self, "digest", expected)

    def _content(self) -> dict[str, Any]:
        return {
            "transition_id": self.transition_id,
            "thesis_id": self.thesis_id,
            "status": self.status.value,
            "from_status": self.from_status.value,
            "reason": self.reason,
            "evidence": [item.to_dict() for item in self.evidence],
            "as_of": self.as_of.isoformat(),
            "supersedes": self.supersedes,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._content()
        payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, payload: Any) -> "Transition":
        if not isinstance(payload, dict):
            raise InvalidTransition("transition must be an object")
        raw_evidence = payload.get("evidence")
        if not isinstance(raw_evidence, list):
            raise InvalidTransition("transition evidence must be a list")
        try:
            return cls(
                transition_id=str(payload["transition_id"]),
                thesis_id=str(payload["thesis_id"]),
                status=_status(payload["status"]),
                from_status=_status(payload["from_status"], "from_status"),
                reason=str(payload["reason"]),
                evidence=tuple(
                    EvidenceRef.from_dict(item) for item in raw_evidence
                ),
                as_of=_aware(payload["as_of"], "as_of"),
                supersedes=str(payload.get("supersedes", "")),
                digest=str(payload.get("digest", "")),
            )
        except KeyError as exc:
            raise InvalidTransition(f"transition is missing {exc}") from exc


@dataclass(frozen=True)
class LifecycleState:
    thesis_id: str
    transitions: tuple[Transition, ...]

    @property
    def head(self) -> Optional[Transition]:
        return self.transitions[-1] if self.transitions else None

    @property
    def head_digest(self) -> str:
        return self.head.digest if self.head is not None else ""

    def visible(self, as_of: datetime) -> tuple[Transition, ...]:
        return tuple(item for item in self.transitions if item.as_of <= as_of)


@dataclass(frozen=True)
class StatusReport:
    thesis_id: str
    as_of: datetime
    status: ThesisStatus
    since: datetime
    history: tuple[Transition, ...]
    head_digest: str
    next_expected_digest: str
    version: str = LIFECYCLE_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "thesis_id": self.thesis_id,
            "as_of": self.as_of.isoformat(),
            "status": self.status.value,
            "since": self.since.isoformat(),
            "history": [item.to_dict() for item in self.history],
            "head_digest": self.head_digest,
            "next_expected_digest": self.next_expected_digest,
            "limitations": [
                "a transition records what was known at its as_of; it is not a "
                "prediction of how the thesis will resolve",
                "the cited observations are snapshotted by raw_hash; a later "
                "restatement is a new observation, not a rewrite",
                "research tooling only; no execution path",
            ],
        }


class ThesisLifecycle:
    """Append and read the transition log for one store."""

    def __init__(
        self,
        store: JanusStore,
        root: Optional[Path | str] = None,
    ) -> None:
        self.store = store
        if root is None:
            root = load_settings().home / "lifecycle"
        self.root = Path(root).expanduser()

    def _path(self, thesis_id: str) -> Path:
        _safe_id(thesis_id, "thesis_id")
        return self.root / f"{thesis_id}.json"

    def _thesis(self, thesis_id: str) -> Thesis:
        _safe_id(thesis_id, "thesis_id")
        thesis = self.store.get_thesis(thesis_id)
        if thesis is None:
            raise ThesisNotFound(f"thesis not found: {thesis_id}")
        return thesis

    def load(self, thesis_id: str) -> LifecycleState:
        path = self._path(thesis_id)
        if not path.exists():
            raise LifecycleIntegrityError(f"lifecycle log not found: {thesis_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LifecycleIntegrityError(
                f"invalid lifecycle JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict) or payload.get("lifecycle_version") != LIFECYCLE_VERSION:
            raise LifecycleIntegrityError("unsupported lifecycle version")
        if payload.get("thesis_id") != thesis_id:
            raise LifecycleIntegrityError("lifecycle file belongs to another thesis")
        raw_transitions = payload.get("transitions")
        if not isinstance(raw_transitions, list):
            raise LifecycleIntegrityError("transitions must be a list")
        transitions: list[Transition] = []
        previous_digest = ""
        previous_status: Optional[ThesisStatus] = None
        seen: set[str] = set()
        for entry in raw_transitions:
            transition = Transition.from_dict(entry)
            if transition.thesis_id != thesis_id:
                raise LifecycleIntegrityError(
                    f"transition {transition.transition_id} belongs to another thesis"
                )
            if transition.transition_id in seen:
                raise LifecycleIntegrityError(
                    f"duplicate transition id: {transition.transition_id}"
                )
            seen.add(transition.transition_id)
            if transition.supersedes != previous_digest:
                raise LifecycleIntegrityError(
                    f"transition chain broken at {transition.transition_id}"
                )
            if previous_status is not None:
                if transition.from_status != previous_status:
                    raise LifecycleIntegrityError(
                        f"transition {transition.transition_id} does not start "
                        f"from {previous_status.value}"
                    )
                if transition.as_of < transitions[-1].as_of:
                    raise LifecycleIntegrityError(
                        f"transition {transition.transition_id} moves backwards in time"
                    )
            previous_digest = transition.digest
            previous_status = transition.status
            transitions.append(transition)
        return LifecycleState(thesis_id=thesis_id, transitions=tuple(transitions))

    def _load_or_empty(self, thesis_id: str) -> LifecycleState:
        if not self._path(thesis_id).exists():
            return LifecycleState(thesis_id=thesis_id, transitions=())
        return self.load(thesis_id)

    def _write(self, state: LifecycleState) -> None:
        path = self._path(state.thesis_id)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        payload = {
            "lifecycle_version": LIFECYCLE_VERSION,
            "thesis_id": state.thesis_id,
            "transitions": [item.to_dict() for item in state.transitions],
        }
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)

    def _evidence(
        self, observation_ids: Iterable[str], *, as_of: datetime
    ) -> tuple[EvidenceRef, ...]:
        refs: list[EvidenceRef] = []
        seen: set[str] = set()
        for observation_id in observation_ids:
            identifier = _safe_id(observation_id, "observation_id")
            if identifier in seen:
                raise InvalidTransition(
                    f"duplicate evidence observation id: {identifier}"
                )
            seen.add(identifier)
            observation = self.store.get_observation(identifier)
            if observation is None:
                raise MissingEvidence(f"evidence observation not found: {identifier}")
            if observation.published_at > as_of or observation.observed_at > as_of:
                raise StaleEvidence(
                    f"evidence {identifier} was not visible at {as_of.isoformat()}"
                )
            refs.append(EvidenceRef.from_observation(observation))
        if not refs:
            raise InvalidTransition("a transition must cite at least one observation")
        return tuple(refs)

    def transition(
        self,
        thesis_id: str,
        *,
        status: str | ThesisStatus,
        reason: str,
        evidence: Iterable[str],
        as_of: datetime | str,
        transition_id: Optional[str] = None,
        expected_digest: Optional[str] = None,
    ) -> StatusReport:
        """Append one transition and return the state visible at ``as_of``.

        ``expected_digest`` is the caller's view of the current chain head. It
        is required when a log already exists and must equal the stored head, so
        two writers cannot silently replace each other's transition.
        """

        thesis = self._thesis(thesis_id)
        stamp = _aware(as_of, "as_of")
        if stamp > utcnow():
            raise InvalidTransition("as_of cannot be in the future")
        if stamp < thesis.as_of:
            raise ThesisNotVisible(
                f"thesis {thesis_id} is not visible at {stamp.isoformat()}"
            )
        new_status = _status(status)
        state = self._load_or_empty(thesis_id)
        head = state.head
        from_status: ThesisStatus
        if head is None:
            if thesis.status != ThesisStatus.active:
                raise LifecycleConflict(
                    f"thesis {thesis_id} has status {thesis.status.value} but no "
                    "lifecycle log; refusing to invent history"
                )
            from_status = thesis.status
        else:
            if thesis.status != head.status:
                raise LifecycleConflict(
                    f"thesis row status {thesis.status.value} does not match the "
                    f"lifecycle head {head.status.value}"
                )
            if expected_digest is None:
                raise LifecycleConflict(
                    "a lifecycle log already exists; pass its head digest to append"
                )
            if expected_digest != head.digest:
                raise LifecycleConflict(
                    f"expected digest {expected_digest} does not match {head.digest}"
                )
            from_status = head.status
        if new_status == from_status:
            raise InvalidTransition(
                f"thesis is already {new_status.value}; a transition must change it"
            )
        refs = self._evidence(evidence, as_of=stamp)
        transition = Transition(
            transition_id=transition_id or uuid4().hex,
            thesis_id=thesis_id,
            status=new_status,
            from_status=from_status,
            reason=reason,
            evidence=refs,
            as_of=stamp,
            supersedes=state.head_digest,
        )
        # Validate the candidate against the stored chain *before* it reaches the
        # file. `load()` would catch these on the next read, but by then the bad
        # transition is already persisted and the only recovery is hand-editing
        # the JSON — a rejected append must leave no partial log (S1 AC2).
        if any(item.transition_id == transition.transition_id for item in state.transitions):
            raise LifecycleIntegrityError(
                f"duplicate transition id: {transition.transition_id}"
            )
        if head is not None and transition.as_of < head.as_of:
            raise LifecycleIntegrityError(
                f"transition {transition.transition_id} moves backwards in time"
            )
        next_state = LifecycleState(
            thesis_id=thesis_id,
            transitions=state.transitions + (transition,),
        )
        # The log is written first so a row status can never name a transition
        # the log does not have; if the row update then fails, put the previous
        # log back rather than leaving the two out of step.
        self._write(next_state)
        try:
            self.store.update_thesis_status(thesis_id, new_status)
        except Exception:
            if state.transitions:
                self._write(state)
            else:
                self._path(thesis_id).unlink(missing_ok=True)
            raise
        return self.report(thesis_id, as_of=stamp)

    def report(self, thesis_id: str, *, as_of: datetime | str) -> StatusReport:
        thesis = self._thesis(thesis_id)
        stamp = _aware(as_of, "as_of")
        if stamp < thesis.as_of:
            raise ThesisNotVisible(
                f"thesis {thesis_id} is not visible at {stamp.isoformat()}"
            )
        state = self.load(thesis_id) if self._path(thesis_id).exists() else LifecycleState(
            thesis_id=thesis_id, transitions=()
        )
        history = state.visible(stamp)
        if history:
            latest = history[-1]
            status = latest.status
            since = latest.as_of
            head_digest = latest.digest
        elif state.transitions:
            # A cut before the first transition: the thesis still had the status
            # the first transition left, which `transition()` pins to the row's
            # creation status. Answering with `thesis.status` here would leak the
            # future through a query about the past.
            status = state.transitions[0].from_status
            since = thesis.as_of
            head_digest = ""
        else:
            status = thesis.status
            since = thesis.as_of
            head_digest = ""
        if state.head is not None and thesis.status != state.head.status:
            raise LifecycleConflict(
                f"thesis row status {thesis.status.value} does not match the "
                f"lifecycle head {state.head.status.value}"
            )
        return StatusReport(
            thesis_id=thesis_id,
            as_of=stamp,
            status=status,
            since=since,
            history=history,
            head_digest=head_digest,
            next_expected_digest=state.head_digest,
        )

    def verify(self, thesis_id: str) -> dict[str, Any]:
        """Recompute the chain and evidence against the store."""

        thesis = self._thesis(thesis_id)
        errors: list[str] = []
        transitions: tuple[Transition, ...] = ()
        head_digest = ""
        if self._path(thesis_id).exists():
            try:
                state = self.load(thesis_id)
                transitions = state.transitions
                head_digest = state.head_digest
            except LifecycleError as exc:
                errors.append(str(exc))
        if transitions:
            expected: ThesisStatus = ThesisStatus.active
            for transition in transitions:
                if transition.from_status != expected:
                    errors.append(
                        f"transition {transition.transition_id} starts from "
                        f"{transition.from_status.value}, expected {expected.value}"
                    )
                expected = transition.status
                for ref in transition.evidence:
                    observation = self.store.get_observation(ref.observation_id)
                    if observation is None:
                        errors.append(
                            f"evidence {ref.observation_id} is missing from the store"
                        )
                        continue
                    if observation.raw_hash != ref.raw_hash:
                        errors.append(
                            f"evidence {ref.observation_id} drifted: stored "
                            f"{observation.raw_hash}, cited {ref.raw_hash}"
                        )
            if thesis.status != transitions[-1].status:
                errors.append(
                    f"thesis row status {thesis.status.value} does not match the "
                    f"lifecycle head {transitions[-1].status.value}"
                )
        return {
            "version": LIFECYCLE_VERSION,
            "thesis_id": thesis_id,
            "ok": not errors,
            "errors": errors,
            "status": thesis.status.value,
            "transitions": len(transitions),
            "head_digest": head_digest,
        }
