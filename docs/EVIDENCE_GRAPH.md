# Evidence graph

A thesis is a set of claims. The evidence graph keeps each claim's supporting
and contradicting observations side by side, so a mixed case is visible instead
of collapsing into one score.

```sh
janus evidence graph <thesis-id> --edges edges.json \
  --as-of 2026-02-01T00:00:00+00:00 [--min-strength 0.3] [--json]
```

## Nodes and edges

`claims_from_thesis` turns a stored thesis into stable claim ids:

| Clause | Id |
| --- | --- |
| statement | `thesis:<id>:statement` |
| assumptions | `thesis:<id>:assumption:<index>` |
| catalysts | `thesis:<id>:catalyst:<index>` |
| risks | `thesis:<id>:risk:<index>` |
| falsifiers | `thesis:<id>:falsifier:<index>` |

Ids are positional, so appending a clause never renames an earlier node. Extra
claims can be supplied in the edges file as
`{"claims":[{"claim_id","text","kind"}]}`.

Each edge is:

```json
{
  "edge_id": "e1",
  "claim_id": "thesis:<id>:statement",
  "observation_id": "obs-1",
  "polarity": "supports",
  "strength": 0.7,
  "note": "optional"
}
```

`polarity` is `supports` or `contradicts`; `strength` is a stated prior in
`[0, 1]`. The edge's `source` and `published_at` are read from the stored
observation, not from the request, so a caller cannot make evidence look older
or attribute it to another source. A missing observation is an error
(`observation not found`), and an edge naming an unknown claim raises
`UnknownClaim`.

## Point-in-time and status

Only edges published at or before `as_of` enter the view; a future edge is
excluded and counted as `excluded_after_as_of`. Edges below `--min-strength`
are excluded and counted as `excluded_weak`. Every claim is reported with:

| Status | Meaning |
| --- | --- |
| `supported` | at least one support, no contradiction |
| `contradicted` | at least one contradiction, no support |
| `mixed` | both sides are present; `conflict` is true |
| `unresolved` | no visible edge |

`net_strength` is `sum(supports) - sum(contradicts)` and is deliberately not a
verdict. Claims are sorted by id and edges by `(published_at, edge_id)`, so a
shuffled edges file produces the same report and digest.

## Failure states

Exit 0 is success. Exit 1 is a typed domain error and names the cause: unknown
thesis, unknown observation, unknown claim, a duplicate claim or edge id, invalid
polarity, strength outside `[0, 1]`, or a naive timestamp. A usage error is
rejected before the store opens.

The graph is research tooling: strength is a prior, not an estimated effect, and
a supported claim is not a forecast or an execution path.
