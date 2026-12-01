# Thesis lifecycle

A thesis is created with a status and explicit falsifiers. This module records
later status changes as **cited, append-only transitions**, not as an overwritten
status field.

```
active --(obs-1: guidance cut)--> weakened --(obs-2: guidance restored)--> active
```

Every transition cites one or more observation ids, is visible only at or after
its `as_of`, and links to the previous transition's digest. A transition is
reversible: a later one may restore an earlier status, and it must cite its own
evidence.

Research tooling only. A transition is not investment advice and has no
execution path.

## Record

| Field | Meaning |
| --- | --- |
| `transition_id` | stable id, supplied or generated |
| `thesis_id` | the thesis the transition belongs to |
| `from_status`, `status` | the status edge being recorded |
| `reason` | required non-empty rationale |
| `evidence` | one or more observation ids, snapshotted with `raw_hash`, `source`, and `published_at` |
| `as_of` | when the transition became visible; must not be in the future |
| `supersedes` | the previous transition's digest, or `""` for the first |
| `digest` | SHA-256 of the canonical content without the digest |

Evidence must exist and be visible at `as_of`: both its `published_at` and
`observed_at` must be at or before the cut. A missing observation is
`MissingEvidence`; one that is too new is `StaleEvidence`.

## Chain and write conflicts

- The first transition starts from the thesis's creation status, `active`.
- Each later transition must start from the previous status and carry the
  previous digest in `supersedes`.
- Appending to an existing log requires `expected_digest` (the current head).
  A missing or wrong value is `LifecycleConflict`, so two writers cannot
  silently replace each other.
- A no-op transition (`weakened -> weakened`) is `InvalidTransition`.
- Deleting, reordering, or editing an entry breaks `load`, and `verify` reports
  the reason instead of returning a status.

## Point in time

`report(thesis_id, as_of)` returns the latest transition with
`transition.as_of <= as_of`, plus the visible history and both the visible head
digest and the current chain head (`next_expected_digest`). A cut before the
thesis's own `as_of` is `ThesisNotVisible`, never an empty value.

The SQLite `thesis.status` column is kept in step for existing queries. The log
is the governance record: if the row and the latest transition disagree,
`report` raises `LifecycleConflict` and `verify` fails. Calling
`update_thesis_status` directly therefore cannot quietly rewrite history.

## Storage

The log is one JSON file per thesis under `$JANUS_HOME/lifecycle`, written
atomically with a temporary file and `os.replace`. There is no new SQLite
migration and no new dependency.

## Surfaces

```sh
janus thesis transition THESIS_ID \
  --status weakened --reason "guidance cut" --evidence obs-1 \
  --as-of 2026-01-20T00:00:00+00:00 --transition-id t1

janus thesis transition THESIS_ID \
  --status active --reason "guidance restored" --evidence obs-2 \
  --as-of 2026-02-10T00:00:00+00:00 --expected-digest <head>

janus thesis status THESIS_ID --as-of 2026-01-25T00:00:00+00:00
janus thesis verify THESIS_ID
```

`--as-of` goes through `_as_of_option`: a naive timestamp is a usage error
before the store is opened. `thesis verify` exits 1 when the chain, an evidence
hash, or the row status disagrees.

MCP tools:

| Tool | Scope | Purpose |
| --- | --- | --- |
| `janus_thesis_transition` | write | append a cited, reversible transition |
| `janus_thesis_status` | read | status and history visible at `as_of` |
| `janus_thesis_verify` | read | recompute the chain and evidence hashes |

## Limitations

- The log cites observations; it does not decide whether they actually weaken
  the thesis. That judgement stays with the analyst and the reason text.
- A restatement is a new observation. The snapshot hash detects an in-place
  rewrite of a cited row, but a new source row is not automatically linked.
- One file per thesis is local-first and single-writer; the `expected_digest`
  check prevents silent replacement, not concurrent file access.
