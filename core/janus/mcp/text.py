"""Shape served record text at the MCP boundary (#495).

Every tool and resource serves text the caller did not write: observation
values, thesis statements, review lessons, persona descriptions. Some of those
code points are invisible but not inert — bidi overrides and isolates reorder
what a reader (human or model) sees, zero-width characters hide, and line
separators break a "one line" field into several. A pasted blob can also crowd
out the rest of a response.

This module is the one place that answers both, mechanically:

* :func:`scrub` replaces each removed code point with ``U+FFFD`` — never deletes
  it — so a reader can see that something was removed and offsets stay stable.
* :func:`cap_field` cuts one long string at
  :data:`MAX_SERVED_FIELD_CHARS` code points and appends an explicit marker.
* :func:`serve` composes them for one served record and adds the
  ``provenance`` word the caller branches on (or ``provenance_kind`` when the
  record already owns a ``provenance`` of its own).

What this cannot do is stated, not implied: it is not prompt-injection
detection. Ordinary prose that argues for a wrong conclusion survives intact,
because the rule that keeps the model honest is the deterministic-software
principle, not a filter. ``docs/MCP.md`` says so next to the tables.
"""

from __future__ import annotations

from typing import Any

#: A single served string field keeps at most this many code points.
MAX_SERVED_FIELD_CHARS = 8_192

#: What one removed code point becomes; makes the loss visible and length-stable.
REPLACEMENT = "\ufffd"

#: Appended to a cut field, inside the value so a text-only reader sees it.
TRUNCATION_SUFFIX = "… [truncated {dropped} chars]"

#: The marker key: which of :data:`PROVENANCE_WORDS` describes this record.
PROVENANCE_KEY = "provenance"

#: Used instead of :data:`PROVENANCE_KEY` when the record already carries a
#: ``provenance`` of its own. The online calibration report does
#: (``provenance.prediction_ids``), and overwriting it would replace a domain
#: document with a one-word marker — the caller needs both, so neither is lost.
PROVENANCE_KIND_KEY = "provenance_kind"

#: The three words :func:`serve` may serve.
PROVENANCE_WORDS = frozenset({"stored", "computed", "mixed"})

#: Removed code points, as closed ranges. Each is a *format* or *control*
#: character, not text: C0 controls except newline and tab, DEL, C1 controls,
#: the line/paragraph separators, the bidi controls and isolates, the
#: zero-width characters and the BOM. Every printable character, combining
#: mark, emoji, CJK character and Arabic/Hebrew *letter* is kept.
_REMOVED_RANGES: tuple[tuple[int, int], ...] = (
    (0x0000, 0x0008),  # C0 before tab
    (0x000B, 0x000C),  # C0 between tab and newline
    (0x000E, 0x001F),  # C0 after newline
    (0x007F, 0x009F),  # DEL and the C1 controls
    (0x200B, 0x200F),  # zero-width space/joiners and the two bidi marks
    (0x2028, 0x2029),  # line and paragraph separators
    (0x202A, 0x202E),  # bidi embeddings and the override
    (0x2066, 0x2069),  # bidi isolates
    (0xFEFF, 0xFEFF),  # byte-order mark
)

#: The individual code points, exported so a test can assert the set one by one.
REMOVED_CODE_POINTS = frozenset(
    code_point
    for start, end in _REMOVED_RANGES
    for code_point in range(start, end + 1)
)

_SCRUB_TABLE = {code_point: REPLACEMENT for code_point in REMOVED_CODE_POINTS}


def scrub(value: str) -> str:
    """Replace every removed code point in ``value`` with ``U+FFFD``.

    One pass, one code point at a time: no regular expression, so no substring
    such as ``"system:"`` is ever matched as a unit. Idempotent by
    construction, because the replacement is not itself removed.
    """

    return value.translate(_SCRUB_TABLE)


def scrub_tree(value: Any) -> Any:
    """Apply :func:`scrub` to every string leaf, preserving the structure.

    Mapping keys are schema field names written by this repository, not caller
    data, so they are kept as-is; values are recursed through dicts and lists.
    """

    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {key: scrub_tree(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_tree(item) for item in value]
    return value


def cap_field(value: str) -> tuple[str, int]:
    """Cut ``value`` at the cap and return ``(served, dropped_code_points)``.

    A value of exactly :data:`MAX_SERVED_FIELD_CHARS` code points is not
    truncated. The suffix is part of the value on purpose: a reader that only
    sees the text still learns it lost content.
    """

    if len(value) <= MAX_SERVED_FIELD_CHARS:
        return value, 0
    dropped = len(value) - MAX_SERVED_FIELD_CHARS
    suffix = TRUNCATION_SUFFIX.format(dropped=dropped)
    return value[:MAX_SERVED_FIELD_CHARS] + suffix, dropped


def _cap_tree(value: Any, path: str, truncated: list[str]) -> Any:
    """Cap every string leaf, recording the dotted path of each cut field."""

    if isinstance(value, str):
        capped, dropped = cap_field(value)
        if dropped:
            truncated.append(path)
        return capped
    if isinstance(value, dict):
        return {
            key: _cap_tree(item, f"{path}.{key}" if path else str(key), truncated)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _cap_tree(item, f"{path}.{index}" if path else str(index), truncated)
            for index, item in enumerate(value)
        ]
    return value


def serve(payload: Any, provenance: str) -> Any:
    """Shape one served record (or a list of them) for the caller.

    ``provenance`` is ``"stored"`` (a record read back as it was saved),
    ``"computed"`` (a document this process calculated) or ``"mixed"`` (both,
    as in a debrief). A record whose field was cut also gains
    ``truncated_fields`` naming the field(s), so a caller can branch on the loss
    instead of inferring it from the suffix.

    A record that already carries a ``provenance`` of its own (the online
    calibration report keeps the prediction ids there) is not overwritten: the
    word goes to ``provenance_kind`` instead, so both survive.
    """

    if isinstance(payload, list):
        return [serve(record, provenance) for record in payload]
    if not isinstance(payload, dict):
        return scrub_tree(payload)
    scrubbed = scrub_tree(payload)
    truncated: list[str] = []
    shaped = _cap_tree(scrubbed, "", truncated)
    existing = shaped.get(PROVENANCE_KEY)
    if existing is None or (isinstance(existing, str) and existing in PROVENANCE_WORDS):
        shaped[PROVENANCE_KEY] = provenance
    else:
        shaped[PROVENANCE_KIND_KEY] = provenance
    if truncated:
        shaped["truncated_fields"] = truncated
    return shaped
