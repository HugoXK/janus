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
  rephrase, but a sentence is accepted only when every citation is a known fact
  id, every number in it appears in the cited facts, it shares real content with
  those facts, and it does not assert the opposite direction of a value they
  state. An invented citation, an uncited number, a vacuous sentence or a
  reversed one is refused with a reason rather than softened.

The support check is a deterministic heuristic -- content-token overlap plus a
small polarity lexicon -- not entailment: it catches the empty-sentence class
and the reversal class, and it cannot catch every misstatement, so an accepted
sentence can still misstate the fact it cites. ``coverage`` therefore measures
traceability (which facts an accepted sentence restates), never truth, and that
residual risk is part of the documented boundary.

Provider output is treated as untrusted input. The endpoint is read from the
environment or an explicit flag, never from the brief payload, and there is no
write path behind this module.
"""

from __future__ import annotations

import http.client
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
WORD = re.compile(r"[a-z][a-z'’.-]*")
PROVIDER_ENV = "JANUS_NARRATE_BASE_URL"
MODEL_ENV = "JANUS_NARRATE_MODEL"
KEY_ENV = "JANUS_NARRATE_API_KEY"
DEFAULT_MODEL = "gpt-4o-mini"
MAX_SENTENCES = 200

#: Words that carry no claim of their own. Kept small on purpose: the support
#: check must not excuse a sentence that only repeats grammar.
STOPWORDS = frozenset(
    {
        "a", "about", "after", "all", "also", "an", "and", "any", "are", "as",
        "at", "be", "been", "before", "being", "both", "but", "by", "can",
        "did", "do", "does", "during", "each", "for", "from", "had", "has",
        "have", "how", "if", "in", "into", "is", "it", "its", "may", "more",
        "most", "no", "of", "on", "once", "only", "or", "other", "our", "out",
        "over", "per", "same", "should", "so", "some", "such", "than", "that",
        "the", "their", "them", "then", "there", "these", "they", "this",
        "those", "through", "to", "under", "until", "up", "was", "we", "were",
        "what", "when", "where", "which", "while", "who", "with", "would",
    }
)

#: Opposite directions a brief fact can state. A sentence that asserts one side
#: while the facts it cites assert only the other is a reversal, not a
#: paraphrase: "risk-on" against a cited "risk-off", "collapsing" against a
#: cited "expand". Only the pairs the brief's own vocabulary uses are listed; a
#: pair that is not here is simply not caught, which is the documented gap.
POLARITY_PAIRS: tuple[tuple[frozenset[str], frozenset[str]], ...] = (
    (frozenset({"risk-on"}), frozenset({"risk-off"})),
    (
        frozenset({"expand", "expanding", "expanded", "expansion", "accelerate", "accelerating"}),
        frozenset(
            {
                "contract", "contracting", "contracted", "contraction", "shrink",
                "shrinking", "shrank", "collapse", "collapsing", "collapsed",
                "decelerate", "decelerating", "deteriorate", "deteriorating",
            }
        ),
    ),
    (
        frozenset({"higher", "high", "rise", "rising", "rose", "increase",
                   "increasing", "increased", "gain", "gains", "above", "strong",
                   "stronger"}),
        frozenset({"lower", "low", "fell", "fall", "falling", "decrease",
                   "decreasing", "decreased", "loss", "losses", "below", "weak",
                   "weaker"}),
    ),
    (frozenset({"positive"}), frozenset({"negative"})),
)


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
    cite it and the validator can check the answer without guessing. A repeated
    section name would make two facts answer to the same id, so it is refused
    rather than silently collapsed.
    """

    sections = payload.get("sections")
    if not isinstance(sections, list) or not sections:
        raise NarrateError("brief payload has no sections")
    as_of = payload.get("as_of")
    if not isinstance(as_of, str) or not as_of:
        raise NarrateError("brief payload has no as_of")
    facts: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for section in sections:
        if not isinstance(section, Mapping):
            raise NarrateError("brief section is not an object")
        name = section.get("name")
        lines = section.get("lines")
        if not isinstance(name, str) or not name:
            raise NarrateError("brief section has no name")
        if name in seen_names:
            raise NarrateError(f"brief payload repeats section name {name!r}")
        seen_names.add(name)
        if not isinstance(lines, list):
            raise NarrateError(f"brief section {name!r} has no lines")
        for index, line in enumerate(lines):
            if not isinstance(line, Mapping):
                raise NarrateError(f"brief section {name!r} line {index} is not an object")
            text = line.get("text")
            if not isinstance(text, str) or not text.strip():
                raise NarrateError(f"brief section {name!r} line {index} has no text")
            values = line.get("values")
            facts.append(
                {
                    "id": f"{name}#{index}",
                    "section": name,
                    "text": text,
                    "sources": _sources(line),
                    "as_of": line.get("as_of") or as_of,
                    # Structured fields are optional: the brief's text is the
                    # contract, and an unknown or malformed block simply
                    # narrates as prose.
                    "values": dict(values) if isinstance(values, Mapping) else {},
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
    backed = 0
    for fact in facts:
        text = fact["text"].strip()
        if text.startswith(INSUFFICIENT_PREFIX):
            text = "Data is insufficient: " + text[len(INSUFFICIENT_PREFIX) :]
        else:
            backed += 1
        sentence = {
            "section": fact["section"],
            "text": redact(text),
            "citations": _citation_for(fact),
        }
        if fact.get("values"):
            # The prose above is masked, so the structured copy has to be masked
            # too: the web read-out renders the block *instead of* the prose, and
            # a raw ``values["statement"]`` would put the unmasked string back on
            # screen where the safe copy used to be. ``redact`` masks at any
            # depth and drops whole values under a sensitive key, so structure
            # survives while the secret does not.
            sentence["values"] = redact(fact["values"])
        sentences.append(sentence)
    return {
        "as_of": payload["as_of"],
        "provider": "template",
        "sentences": sentences,
        "refused": [],
        # The share of facts that rest on stored data. A template sentence
        # that reports missing data is still a sentence, but it is not
        # coverage: printing 1.00 above four "Data is insufficient" lines
        # would tell a reader the opposite of what the card says. It measures
        # traceability, not truth, and it is a pure function of the brief
        # payload, so the same store and the same cut give the same number.
        "coverage": round(backed / len(facts), 6),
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


def _words(text: str) -> list[str]:
    return [word.strip(".'’-") for word in WORD.findall(text.lower())]


def _content_words(text: str) -> frozenset[str]:
    """The words of ``text`` that carry a claim, minus grammar and punctuation."""

    return frozenset(
        word
        for word in _words(text)
        if word and word not in STOPWORDS and any(char.isalpha() for char in word)
    )


def _reversal(
    sentence_words: frozenset[str], cited_words: frozenset[str]
) -> Optional[tuple[str, str]]:
    """The first opposing pair, when the sentence flips a direction the facts state.

    A side counts only when it is one-sided on each side of the comparison: a
    fact that states both directions (``spreads widening, liquidity narrowing``)
    is not contradicted by a sentence that repeats both, and vice versa. That
    keeps the check from refusing the template path, which copies facts verbatim.
    """

    for one, other in POLARITY_PAIRS:
        sentence_one, sentence_other = sentence_words & one, sentence_words & other
        cited_one, cited_other = cited_words & one, cited_words & other
        if sentence_one and not sentence_other and cited_other and not cited_one:
            return sorted(sentence_one)[0], sorted(cited_other)[0]
        if sentence_other and not sentence_one and cited_one and not cited_other:
            return sorted(sentence_other)[0], sorted(cited_one)[0]
    return None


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
        sentence_words = _content_words(text)
        cited_words = _content_words(cited_text)
        if not sentence_words & cited_words:
            # A known citation is not a supported claim: "The company reported
            # results." cites every fact id and says nothing they do not.
            refused.append(
                {"index": str(index), "reason": "sentence does not restate its cited fact"}
            )
            continue
        reversal = _reversal(sentence_words, cited_words)
        if reversal is not None:
            refused.append(
                {
                    "index": str(index),
                    "reason": "sentence contradicts its cited fact: "
                    + f"{reversal[0]} vs {reversal[1]}",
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
        # The share of facts restated by at least one accepted sentence. A
        # sentence is accepted only after the support check above, so citing a
        # fact without saying anything about it cannot inflate this number. It
        # measures traceability, not truth. A provider may compress; it may not
        # silently drop a section without the caller seeing the number.
        "coverage": round(len(covered) / len(facts), 6),
    }


def _prompt(payload: Mapping[str, Any], facts: list[dict[str, Any]]) -> str:
    allowed = "\n".join(f"- {fact['id']}: {redact(fact['text'])}" for fact in facts)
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
    except TimeoutError as exc:
        # A provider that accepts the connection and then stalls. A local model
        # server loading a checkpoint is the ordinary case, not an edge one.
        raise NarrateError(f"narration provider timed out after {timeout:g}s") from exc
    except http.client.HTTPException as exc:
        # RemoteDisconnected, IncompleteRead, BadStatusLine: the server closed
        # or truncated the response instead of answering.
        raise NarrateError(
            f"narration provider dropped the connection: {type(exc).__name__}"
        ) from exc
    except OSError as exc:
        raise NarrateError(f"narration provider connection failed: {exc}") from exc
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
