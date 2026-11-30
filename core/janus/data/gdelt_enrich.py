"""Pure enrichment steps for GDELT articles.

Everything here maps a list of observations to a list of observations: no
network, no clock reads, no store access. The adapter calls these before the
scheduler stores a row, so the stored news observation already carries the
entity links, the syndication record, and a confidence that is not a constant.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Iterable, Mapping

from ..memory.entities import normalize_text
from ..memory.models import Observation

_HEADLINE_SUFFIX_RE = re.compile(r"\s+-\s+([^-]{1,40})$")

LINK_METHOD_ALIAS = "alias_in_title"
LINK_METHOD_UNLINKED = "unlinked"

BASE_CONFIDENCE = 0.5
UNLINKED_PENALTY = 0.1
SYNDICATION_BONUS = 0.1
SYNDICATED_BONUS_THRESHOLD = 2


def normalize_headline(title: str, outlets: Iterable[str] = ()) -> str:
    """Canonical headline: ``normalize_text`` with a known outlet suffix dropped.

    ``outlets`` is the normalized outlet names/domains seen in the batch. Only a
    trailing `` - <tail>`` that names one of them is removed; a tail that carries
    meaning (``... - down 5%``) stays in the key, so two distinct stories never
    collapse into one. Without a known outlet nothing is stripped: a lone
    ``- name`` is as likely to be part of the story as a wire credit.
    """

    return normalize_text(_strip_outlet_suffix(str(title or ""), outlets))


def _strip_outlet_suffix(title: str, outlets: Iterable[str]) -> str:
    match = _HEADLINE_SUFFIX_RE.search(title)
    if match is None:
        return title
    known = {normalize_text(outlet) for outlet in outlets}
    known.discard("")
    if not known:
        return title
    tail = normalize_text(match.group(1))
    if tail and (tail in known or set(tail.split()) & known):
        return title[: match.start()]
    return title


def _domain(observation: Observation) -> str:
    value = observation.value or {}
    return str(value.get("domain") or "")


def _batch_outlets(observations: Iterable[Observation]) -> frozenset[str]:
    """Outlet names a batch knows: full domains and their first label."""

    outlets: set[str] = set()
    for observation in observations:
        domain = _domain(observation).strip()
        if not domain:
            continue
        outlets.add(normalize_text(domain))
        outlets.add(normalize_text(domain.split(".")[0]))
    outlets.discard("")
    return frozenset(outlets)


def dedupe_syndicated(
    observations: Iterable[Observation], window_hours: int = 48
) -> list[Observation]:
    """Fold cross-outlet re-publications into the earliest observation.

    Articles are grouped by ``normalize_headline``; a normalized headline is
    empty when the article has no title, and such rows are never grouped: each
    keeps its own id with ``syndicated_from: []``. The anchor keeps its id, url,
    raw_uri and raw_hash; every folded member is recorded in
    ``anchor.value["syndicated_from"]`` sorted by (domain, url). A later member
    on the *same* domain as the anchor, or one outside the inclusive window
    measured from the anchor, survives as its own row.
    """

    items = list(observations)
    outlets = _batch_outlets(items)
    groups: dict[str, list[Observation]] = {}
    folded: list[Observation] = []
    for observation in items:
        headline = normalize_headline(
            str((observation.value or {}).get("title") or ""), outlets
        )
        if not headline:
            value = dict(observation.value or {})
            value["syndicated_from"] = []
            folded.append(observation.model_copy(update={"value": value}))
            continue
        groups.setdefault(headline, []).append(observation)

    window = timedelta(hours=window_hours)
    for headline in sorted(groups):
        members = sorted(groups[headline], key=lambda item: (item.published_at, item.id))
        anchor = members[0]
        anchor_domain = _domain(anchor)
        syndicated: list[dict[str, str]] = []
        kept: list[Observation] = []
        for member in members[1:]:
            member_domain = _domain(member)
            within_window = member.published_at - anchor.published_at <= window
            if member_domain and member_domain != anchor_domain and within_window:
                syndicated.append(
                    {
                        "domain": member_domain,
                        "url": str((member.value or {}).get("url") or member.raw_uri or ""),
                    }
                )
                continue
            survivor_value = dict(member.value or {})
            survivor_value["syndicated_from"] = []
            kept.append(member.model_copy(update={"value": survivor_value}))
        value = dict(anchor.value or {})
        value["syndicated_from"] = sorted(
            syndicated, key=lambda item: (item["domain"], item["url"])
        )
        folded.append(anchor.model_copy(update={"value": value}))
        folded.extend(kept)
    return sorted(folded, key=lambda item: (item.published_at, item.id))


def _alias_pattern(alias: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![0-9a-z]){re.escape(alias)}(?![0-9a-z])")


def link_entities(
    observations: Iterable[Observation], alias_index: Mapping[str, str]
) -> list[Observation]:
    """Attach every entity whose normalized alias appears in the headline.

    Both sides of the match go through the same ``normalize_text``: the index
    keys are normalized here, so a raw ``{alias: entity_id}`` mapping built from
    ``EntityGraph`` rows works as well as a pre-normalized one. Matching is on
    word boundaries, so ``acme`` does not match ``acmecorp``. Two aliases of two
    entities produce both ids sorted, never a first-match winner.
    """

    canonical: dict[str, set[str]] = {}
    for alias, entity_id in alias_index.items():
        key = normalize_text(alias)
        if key:
            canonical.setdefault(key, set()).add(entity_id)
    patterns = [
        (_alias_pattern(alias), entity_id)
        for alias in sorted(canonical)
        for entity_id in sorted(canonical[alias])
    ]
    linked: list[Observation] = []
    for observation in observations:
        value = dict(observation.value or {})
        headline = normalize_text(str(value.get("title") or ""))
        entity_ids = sorted(
            {entity_id for pattern, entity_id in patterns if pattern.search(headline)}
        )
        value["entity_ids"] = entity_ids
        value["link_method"] = LINK_METHOD_ALIAS if entity_ids else LINK_METHOD_UNLINKED
        linked.append(observation.model_copy(update={"value": value}))
    return linked


def enrich_confidence(observation: Observation) -> float:
    """Confidence from the two enrichments: unlinked costs, syndication pays."""

    value = observation.value or {}
    score = BASE_CONFIDENCE
    if value.get("link_method") == LINK_METHOD_UNLINKED:
        score -= UNLINKED_PENALTY
    if len(value.get("syndicated_from") or []) >= SYNDICATED_BONUS_THRESHOLD:
        score += SYNDICATION_BONUS
    return round(min(1.0, max(0.0, score)), 2)


def ingest_window(
    as_of: datetime, lookback_hours: int = 72
) -> tuple[datetime, datetime]:
    """The ``(start, end)`` window to ask a source for, ending at ``as_of``."""

    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise ValueError("as_of must be timezone-aware")
    return as_of - timedelta(hours=lookback_hours), as_of


def enrich(
    observations: Iterable[Observation], alias_index: Mapping[str, str]
) -> list[Observation]:
    """The adapter's whole pipeline, in order: syndication, links, confidence."""

    deduped = dedupe_syndicated(observations)
    linked = link_entities(deduped, alias_index)
    return [
        observation.model_copy(update={"confidence": enrich_confidence(observation)})
        for observation in linked
    ]
