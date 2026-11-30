# Conflict resolution policy

Two observations can state different values for the same fact. Janus never lets
the later write win by default: both values are kept, one is selected only under
a stated rule, and a refusal is a first-class outcome. This page is the contract;
`core/janus/memory/conflicts.py` is the implementation.

`tests/test_conflicts_docs.py` is what keeps the two together. It resolves every
module symbol named below through `getattr` on `janus.memory.conflicts`, asserts
the five section headings, and checks the ranking order against the code rather
than against prose. Renaming a symbol or reordering the ranking tuple without
updating this page fails the suite.

Symbols are written in backticks; payload keys, attributes and local values are
not. Callables carry `()` and constants and classes are written as they are
defined.

## Source tiers

A source's credibility is a number, not a comment. `SOURCE_TIERS` holds the
documented table: SEC filings at 1.0, FRED at 0.95, Tiingo at 0.9, yfinance at
0.8, RSS at 0.65 and GDELT at 0.5. `DEFAULT_TIER` is 0.5 for everything else.

`source_tier()` looks a source up. The lookup is case-insensitive and treats
`-` and `_` as the same character, and only the part before a `:` is considered,
so `SEC-EDGAR`, `sec_edgar` and `sec_edgar:filings` all resolve to the same
tier. An unknown source does not raise: it receives `DEFAULT_TIER`. Tier values
live in code, not in the store, so a tier change re-ranks history on the next
scan; that is deliberate and is why the table is small and reviewed.

A caller may pass `tiers=` to `source_tier()`, `detect_conflicts()` or
`scan_store()` to override or extend the table for one run.

## Both values are retained

`detect_conflicts()` groups observations by an explicit fact key and keeps one
`ConflictValue` per observation in `ConflictGroup.values`, so both sides of a
disagreement are visible after resolution. Nothing is overwritten and nothing is
dropped.

The key comes from `conflict_key()`: `(entity_id, kind, fact)` where the fact is
the first present of the `fact`, `metric` or `field` payload keys. An
observation with none of those keys is ignored rather than compared — two
unrelated headlines are not a conflict.

`values` keeps one entry per observation, so corroborating duplicates repeat; a
consumer that wants distinct positions counts distinct `normalized` payloads.
Equality is over the whole value payload, serialised with sorted keys: auxiliary
keys such as `note` define the fact too, and two observations that differ only in
an auxiliary key are a conflict, not corroboration.

Groups are emitted in sorted key order, so a scan of the same store returns the
same sequence twice.

## Corroboration and recency

`_score()` produces the ranking key, highest first:

```
(tier, confidence, corroboration, published_at)
```

In words: source tier is considered first, then the observation's own
confidence, then how many observations repeat the identical payload, and only
then how recent the publication is. Corroboration is the count of observations
in the group whose `normalized` payload equals this one.

`values` is ordered by that key, descending, so the highest-ranked value comes
first. Recency breaks ties only among otherwise equal candidates; a stale
high-tier value beats a fresh low-tier one.

The same ordering is what `scan_store()` returns for a point-in-time read: it
queries observations published at or before `as_of` through
`query_observations_as_of(..., mode="published")` and resolves only what had been
published by then.

## Resolution and the refusal

A group with only one distinct payload is not a conflict and is not emitted. A
group with at least two distinct payloads always produces a record:

- **Resolved.** `selected_id` names the top-ranked observation and
  `resolution` is `"resolved"`. The `reason` string carries the inputs that
  decided it: tier, confidence, corroboration and publication time of the
  winner.
- **Refused.** If a distinct payload other than the top one has an equal
  ranking key, the group is left unresolved: `selected_id is None` and
  `resolution == "unresolved"`, with the reason stating that the top
  tier/confidence/recency is tied.

The refusal is the point of the policy. A tie means the evidence does not
distinguish the candidates, and inventing a winner would make a coin flip look
like a finding. Downstream code must handle `selected_id is None` explicitly; it
must not coerce an unresolved group onto its first value.

Identical payloads are compared by `normalized`, so a duplicate of the top value
does not make a tie with itself: the tie test only considers candidates whose
payload differs from the winner's.

## Override provenance

A human may overrule the ranking, but not silently. `OverrideRecord` is the
record: `id`, the group identity (`entity_id`, `kind`, `fact_key`), the chosen
`selected_observation_id`, the `alternatives` it displaced, `actor`, `reason`
and `created_at`.

`OverrideStore` is an append-only JSONL log. `OverrideStore.record()` validates that the chosen
observation belongs to the group and that an actor is named, then appends one
line; it refuses an anonymous override. The store is single-writer by contract:
callers must serialise writers for the same path. `OverrideStore.list()` skips unparseable
lines, such as a truncated final line, and reports the count in `skipped_lines`
instead of failing the whole read. `OverrideStore.latest()` returns the last record for a group
key.

`apply_override()` applies a record to a freshly detected group. The record must
match the group's identity. If the chosen observation is still present, the group
is returned with `resolution` `"override"` and a reason naming the actor and
their reason. If the store moved and the chosen observation is no longer part of
the conflict, the override is stale: the group is returned unresolved, with a
reason that says so. The stale case, added in `5196168b`, exists because an
override written against yesterday's evidence must not silently select a value
in today's group.

Overrides are audited records, not edits: the original `ConflictGroup` is not
mutated, and the log is the evidence of who decided what and why.
