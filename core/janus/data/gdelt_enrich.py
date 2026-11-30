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

from ..memory.models import Observation

_HEADLINE_SUFFIX_RE = re.compile(r"\s+-\s+[^-]{1,40}$")
_NON_ALNUM_RE = re.compile(r"[^0-9a-z]+")

LINK_METHOD_ALIAS = "alias_in_title"
LINK_METHOD_UNLINKED = "unlinked"

BASE_CONFIDENCE = 0.5
UNLINKED_PENALTY = 0.1
SYNDICATION_BONUS = 0.1
SYNDICATED_BONUS_THRESHOLD = 2


def normalize_headline(title: str) -> str:
    """Canonical form of a headline: suffix stripped, casefolded, one space."""

    text = _HEADLINE_SUFFIX_RE.sub("", str(title or ""))
    return _NON_ALNUM_RE.sub(" ", text.casefold()).strip()


def _domain(observation: Observation) -> str:
    value = observation.value or {}
    return str(value.get("domain") or "")


def dedupe_syndicated(
    observations: Iterable[Observation], window_hours: int = 48
) -> list[Observation]:
    """Fold cross-outlet re-publications into the earliest observation.

    The anchor keeps its id, url, raw_uri and raw_hash; every folded member is
    recorded in ``anchor.value["syndicated_from"]`` sorted by (domain, url).
    A later member on the *same* domain as the anchor, or one outside the
    inclusive window measured from the anchor, survives as its own row.
    """

    groups: dict[str, list[Observation]] = {}
    for observation in observations:
        headline = normalize_headline(str((observation.value or {}).get("title") or ""))
        groups.setdefault(headline, []).append(observation)

    window = timedelta(hours=window_hours)
    folded: list[Observation] = []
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

    Matching is on word boundaries in the normalized headline, so ``acme`` does
    not match ``acmecorp``. Two aliases of two entities produce both ids sorted,
    never a first-match winner.
    """

    patterns = [
        (_alias_pattern(alias), entity_id)
        for alias, entity_id in alias_index.items()
        if alias
    ]
    linked: list[Observation] = []
    for observation in observations:
        value = dict(observation.value or {})
        headline = normalize_headline(str(value.get("title") or ""))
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
