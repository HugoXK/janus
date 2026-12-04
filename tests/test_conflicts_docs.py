"""The conflict policy page is the contract; this file stops it drifting.

`docs/CONFLICTS.md` names the symbols that enforce each rule. These tests read
the page the way a reviewer does — as text — and compare it with the module:
every callable or class named there must still exist, the heading set must be
complete, the stated ranking tuple must match `_score()`, and the refusal must
be described explicitly rather than alluded to.
"""

from __future__ import annotations

import inspect
import re
from datetime import datetime, timezone
from pathlib import Path

import janus.memory.conflicts as conflicts
from janus.memory.conflicts import detect_conflicts
from janus.memory.models import Observation, ObservationKind

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "CONFLICTS.md"
BACKLOG = ROOT / "docs" / "BACKLOG.md"

SECTIONS = (
    "## Source tiers",
    "## Both values are retained",
    "## Corroboration and recency",
    "## Resolution and the refusal",
    "## Override provenance",
)

# Backticked callables (``source_tier()``), methods (``OverrideStore.record()``)
# and classes/constants (``OverrideRecord``, ``SOURCE_TIERS``). Lowercase bare
# names are payload keys and attributes by the page's own convention, so they are
# not resolved.
CALLABLE = re.compile(r"`([_a-z][A-Za-z0-9_]*)\(\)`")
METHOD = re.compile(r"`([A-Z][A-Za-z0-9_]*)\.([_a-z][A-Za-z0-9_]*)\(\)`")
CONSTANT_OR_CLASS = re.compile(r"`([A-Z][A-Za-z0-9_]*)`")
RANKING_LINE = re.compile(r"^\(([a-z][a-z_, ]*)\)$", re.MULTILINE)


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def _obs(
    obs_id: str,
    source: str,
    value: float,
    *,
    confidence: float = 1.0,
    published_at: datetime | None = None,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=ObservationKind.fundamental,
        source=source,
        published_at=published_at or datetime(2026, 1, 1, tzinfo=timezone.utc),
        value={"fact": "eps", "value": value},
        confidence=confidence,
        raw_hash=f"hash:{obs_id}",
    )


def test_doc_exists_and_has_every_section() -> None:
    assert DOC.is_file(), "docs/CONFLICTS.md is the documented resolution policy"
    text = _doc()
    for heading in SECTIONS:
        assert heading in text, f"docs/CONFLICTS.md is missing the section {heading!r}"


def test_every_named_symbol_resolves() -> None:
    text = _doc()
    names = set(CALLABLE.findall(text)) | set(CONSTANT_OR_CLASS.findall(text))
    assert len(names) >= 10, f"expected the page to name the enforcing symbols, got {names}"
    missing = sorted(name for name in names if not hasattr(conflicts, name))

    methods = METHOD.findall(text)
    missing_methods = sorted(
        f"{owner}.{name}"
        for owner, name in methods
        if not hasattr(getattr(conflicts, owner, object()), name)
    )

    assert not missing, (
        "docs/CONFLICTS.md names symbols that no longer exist in "
        f"janus.memory.conflicts: {missing}"
    )
    assert not missing_methods, (
        "docs/CONFLICTS.md names methods that no longer exist: "
        f"{missing_methods}"
    )


def test_ranking_order_matches_the_code() -> None:
    match = RANKING_LINE.search(_doc())
    assert match, (
        "docs/CONFLICTS.md must state the ranking tuple on its own line, "
        "one name per position, highest first"
    )
    documented = [name.strip() for name in match.group(1).split(",")]

    source = inspect.getsource(conflicts._score)
    body = re.search(r"return \(([^)]*)\)", source)
    assert body, "could not read the ranking tuple out of _score()"
    implemented = [part.strip().split(".")[-1] for part in body.group(1).split(",")]

    assert documented == implemented
    assert documented == ["tier", "confidence", "corroboration", "published_at"]


def test_doc_states_the_tie_refusal_explicitly() -> None:
    text = _doc()
    assert "selected_id is None" in text
    assert 'resolution == "unresolved"' in text


def test_backlog_links_the_policy_page() -> None:
    assert "docs/CONFLICTS.md" in BACKLOG.read_text(encoding="utf-8")


def test_documented_order_selects_the_tier_over_confidence_and_recency() -> None:
    # Tier outranks confidence and recency, as the ranking section claims.
    older = _obs(
        "a",
        "sec_edgar",
        1.10,
        confidence=0.10,
        published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    newer = _obs(
        "b",
        "gdelt",
        2.20,
        confidence=0.99,
        published_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    (group,) = detect_conflicts([older, newer])
    assert group.selected_id == "a"
    assert group.resolution == "resolved"


def test_documented_refusal_leaves_a_tie_unresolved() -> None:
    # Equal tier, confidence and publication time: nothing distinguishes the
    # evidence, so the group is refused instead of picking a winner.
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    left = _obs("a", "rss", 1.10, published_at=now)
    right = _obs("b", "rss", 2.20, published_at=now)
    (group,) = detect_conflicts([left, right])
    assert group.selected_id is None
    assert group.resolution == "unresolved"
