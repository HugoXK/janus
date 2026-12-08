"""Opt-in, read-only narration of a deterministic brief.

The deterministic brief is the source of truth. This module never computes a
number, ranks an entity, or writes a row: it turns the facts already rendered
by :mod:`janus.brief.render` into prose, and every sentence it emits carries the
citations of the facts it paraphrases.

Two modes share one contract:

- **Template** (the default) is offline and always available. It copies each
  fact's text with its stored source, so a no-provider install still gets a
  readable brief.
- **Provider** is opt-in through an OpenAI-compatible endpoint. The model may
  rephrase, but the validator accepts only sentences whose citations are known
  fact ids; an invented citation, an unsupported sentence, or a number that does
  not appear in its cited facts is refused rather than softened.

Provider output is treated as untrusted input. The endpoint is read from the
environment or an explicit flag, never from the brief payload, and there is no
write path behind this module.
"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Mapping, Optional

from ..logging import redact

INSUFFICIENT_PREFIX = "insufficient data — "
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
PROVIDER_ENV = "JANUS_NARRATE_BASE_URL"
MODEL_ENV = "JANUS_NARRATE_MODEL"
KEY_ENV = "JANUS_NARRATE_API_KEY"
DEFAULT_MODEL = "gpt-4o-mini"
MAX_SENTENCES = 200


class NarrateError(ValueError):
    """A narration input or provider reply cannot be accepted."""


def _sources(line: Mapping[str, Any]) -> list[str]:
    value = line.get("source")
    if value is None or value == "":
        return []
    return [part for part in str(value).split(",") if part]


def facts_from_brief(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Flatten the four-section brief into citable facts.

    A fact keeps the section, its text, the stored source ids and the cut. The
    identifier is stable (section plus position) so a provider can be asked to
    cite it and the validator can check the answer without guessing.
    """

    sections = payload.get("sections")
    if not isinstance(sections, list) or not sections:
        raise NarrateError("brief payload has no sections")
    as_of = payload.get("as_of")
    if not isinstance(as_of, str) or not as_of:
        raise NarrateError("brief payload has no as_of")
    facts: list[dict[str, Any]] = []
    for section in sections:
        if not isinstance(section, Mapping):
            raise NarrateError("brief section is not an object")
        name = section.get("name")
        lines = section.get("lines")
        if not isinstance(name, str) or not name:
            raise NarrateError("brief section has no name")
        if not isinstance(lines, list):
            raise NarrateError(f"brief section {name!r} has no lines")
        for index, line in enumerate(lines):
            if not isinstance(line, Mapping):
                raise NarrateError(f"brief section {name!r} line {index} is not an object")
            text = line.get("text")
            if not isinstance(text, str) or not text.strip():
                raise NarrateError(f"brief section {name!r} line {index} has no text")
            facts.append(
                {
                    "id": f"{name}#{index}",
                    "section": name,
                    "text": text,
                    "sources": _sources(line),
                    "as_of": line.get("as_of") or as_of,
                }
            )
    if not facts:
        raise NarrateError("brief payload has no facts to narrate")
    return facts


def _citation_for(fact: Mapping[str, Any]) -> list[str]:
    sources = list(fact["sources"])
    return sources or [f"as_of:{fact['as_of']}"]


def template_narration(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The offline prose: one sentence per fact, every one cited."""

    facts = facts_from_brief(payload)
    sentences = []
    for fact in facts:
        text = fact["text"].strip()
        if text.startswith(INSUFFICIENT_PREFIX):
            text = "Data is insufficient: " + text[len(INSUFFICIENT_PREFIX) :]
        sentences.append(
            {
                "section": fact["section"],
                "text": redact(text),
                "citations": _citation_for(fact),
            }
        )
    return {
        "as_of": payload["as_of"],
        "provider": "template",
        "sentences": sentences,
        "refused": [],
        "coverage": 1.0,
    }


def _known_citations(facts: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    known: dict[str, Mapping[str, Any]] = {}
    for fact in facts:
        known[fact["id"]] = fact
        for citation in _citation_for(fact):
            known.setdefault(citation, fact)
    return known


def _numbers(text: str) -> set[str]:
    return set(NUMBER.findall(text))


def validate_narration(
    payload: Mapping[str, Any], reply: Any
) -> dict[str, Any]:
    """Accept only cited, numerically supported sentences.

    One bad sentence is refused with a reason; it does not poison the whole
    reply. A reply with no acceptable sentence is an error, because an empty
    narration is not a fallback a caller can read.
    """

    facts = facts_from_brief(payload)
    known = _known_citations(facts)
    if not isinstance(reply, Mapping):
        raise NarrateError("provider reply is not an object")
    raw = reply.get("sentences")
    if not isinstance(raw, list) or not raw:
        raise NarrateError("provider reply has no sentences")
    if len(raw) > MAX_SENTENCES:
        raise NarrateError(f"provider reply has more than {MAX_SENTENCES} sentences")
    accepted: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            refused.append({"index": str(index), "reason": "sentence is not an object"})
            continue
        text = item.get("text")
        citations = item.get("citations")
        if not isinstance(text, str) or not text.strip():
            refused.append({"index": str(index), "reason": "sentence has no text"})
            continue
        if not isinstance(citations, list) or not citations:
            refused.append({"index": str(index), "reason": "sentence has no citations"})
            continue
        if any(not isinstance(citation, str) or citation not in known for citation in citations):
            refused.append(
                {"index": str(index), "reason": "sentence cites an unknown fact"}
            )
            continue
        cited_text = " ".join(known[citation]["text"] for citation in citations)
        unsupported = _numbers(text) - _numbers(cited_text)
        if unsupported:
            refused.append(
                {
                    "index": str(index),
                    "reason": "sentence has an uncited number: "
                    + ",".join(sorted(unsupported)),
                }
            )
            continue
        accepted.append(
            {
                "text": redact(text.strip()),
                "citations": list(dict.fromkeys(citations)),
            }
        )
    if not accepted:
        raise NarrateError("provider reply has no supported sentence")
    covered = {
        known[citation]["id"]
        for sentence in accepted
        for citation in sentence["citations"]
    }
    return {
        "as_of": payload["as_of"],
        "provider": "provider",
        "sentences": accepted,
        "refused": refused,
        # The share of facts the accepted sentences cite at least once. A
        # provider may compress; it may not silently drop a section without the
        # caller seeing the coverage number.
        "coverage": round(len(covered) / len(facts), 6),
    }


def _prompt(payload: Mapping[str, Any], facts: list[dict[str, Any]]) -> str:
    allowed = "\n".join(f"- {fact['id']}: {fact['text']}" for fact in facts)
    return (
        "Rewrite the following deterministic market-brief facts as concise prose. "
        "Use only the facts below. Every sentence must carry one or more fact ids "
        'in "citations". Never invent a number, a source, or a fact. Return JSON '
        'with a top-level "sentences" array of {"text", "citations"} objects.\n\n'
        f"as_of: {payload['as_of']}\n\nFacts:\n{allowed}"
    )


def provider_narration(
    payload: Mapping[str, Any],
    *,
    base_url: str,
    model: str = DEFAULT_MODEL,
    api_key: Optional[str] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Ask an OpenAI-compatible endpoint, then validate the reply.

    ``urllib`` is used directly so the default install has no provider SDK and
    the core CLI cannot import one accidentally. The key is optional because a
    local OpenAI-compatible server often has none.
    """

    facts = facts_from_brief(payload)
    body = json.dumps(
        {
            "model": model,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a read-only narration layer. You never compute, "
                        "rank, or advise; cite every claim by fact id."
                    ),
                },
                {"role": "user", "content": _prompt(payload, facts)},
            ],
        }
    ).encode("utf-8")
    request = urllib.request.Request(  # noqa: S310  # caller-configured http(s) endpoint only
        base_url.rstrip("/") + "/chat/completions",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}" if api_key else "Bearer local",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310  # caller-configured http(s) endpoint only
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise NarrateError(f"narration provider unreachable: {exc.reason}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NarrateError("narration provider returned invalid JSON") from exc
    try:
        content = data["choices"][0]["message"]["content"]
        reply = json.loads(content)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise NarrateError("narration provider reply is not the agreed JSON") from exc
    return validate_narration(payload, reply)


def narrate(
    payload: Mapping[str, Any],
    *,
    provider: Optional[Callable[[Mapping[str, Any], list[dict[str, Any]]], Any]] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
) -> dict[str, Any]:
    """Narrate ``payload``, using the provider only when one is configured."""

    if provider is not None:
        facts = facts_from_brief(payload)
        return validate_narration(payload, provider(payload, facts))
    url = base_url or os.environ.get(PROVIDER_ENV)
    if not url:
        return template_narration(payload)
    return provider_narration(
        payload,
        base_url=url,
        model=model or os.environ.get(MODEL_ENV) or DEFAULT_MODEL,
        api_key=api_key or os.environ.get(KEY_ENV),
    )


def render_narration_text(result: Mapping[str, Any]) -> str:
    """A compact text form: the prose, then the citations it rests on."""

    lines = [f"narration as_of={result['as_of']} provider={result['provider']}"]
    for sentence in result["sentences"]:
        lines.append(sentence["text"])
        lines.append("  citations: " + ", ".join(sentence["citations"]))
    if result.get("refused"):
        lines.append(f"refused={len(result['refused'])}")
    lines.append(f"coverage={result['coverage']:.6f}")
    return "\n".join(lines)


def coverage_or_zero(result: Mapping[str, Any]) -> float:
    value = result.get("coverage")
    if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return 0.0
    return float(value)
