# ADR 0004: Merge decisions use the latest required check per context

## Status

Accepted.

## Context

GitHub retains every check run attached to a head commit. A gate such as
`review-gate` fails before approval and succeeds after a review; both runs remain
listed for the same head. `gh pr checks` shows both, so a green PR can look red,
and a manual `gh pr merge` does not evaluate the checks at all on a repository
without branch protection.

The old `merge_gate.py` used `any(check == success)`, which could accept an older
success even when the latest `tests-ok` run had failed.

## Decision

1. `scripts/merge-pr.sh` is the supported merge path. It selects the **latest**
   run per required context for the current head and refuses to merge unless
   `tests-ok`, `review-gate`, and `merge-gate` are all successful. After that
   check and immediately before the merge it calls
   `merge_gate.py --veto-only --pr <n>`, which re-reads the PR and re-runs the
   live security veto; a veto posted after the gate's last event, or a failure
   to read the PR at all, aborts the wrapper.
2. `merge_gate.py` also selects the latest `tests-ok` run instead of any run.
3. `review_gate.py` binds a verdict to exactly one head: the token adjacent to
   the verdict phrase must be the full 40-character head SHA, on the same line,
   outside fenced blocks and `>` quotes. Two weaker bindings are gone: a
   review's `commit_id` (GitHub re-attaches it when the branch advances, so an
   old approval reports the new head) and the 7-character prefix anywhere in a
   comment (mineable at 2**28 work, and matched by any prose quoting the short
   SHA). There is no fallback path.
4. A live `security-block` is a veto, and it has exactly **one** implementation,
   in `merge_gate.py` (#193). It outranks a bound verdict, because a machine veto
   that an approval can outvote is advisory. Both of its sources are structured
   statements — the `security-block` label, and a comment whose first line is
   `Security-block:` / `Security-clear:`, or which carries the
   `<!-- security-block -->` / `<!-- security-clear -->` marker, or the
   line-anchored `Security: BLOCK at …` / `Security: no blocker at …`. Prose
   never vetoes and never lifts: with a single shared author login, a prose block
   has no recovery path, which fails closed into a wedge rather than safety.
   Clearance is bounded twice: it must be written **after** the block, and it is
   admitted by one of two channels: a login in `SECURITY_LOGINS`, or the author
   for a block in its own name or a label-derived one. The allowlist is tested
   first, so when the author's login is itself in `SECURITY_LOGINS` — the
   default, `HugoXK` — the author lifts any block, including one another seat
   posted; the author-only channel, which cannot reach a block a different login
   posted, applies only to authors outside the allowlist. Comments are read
   across every page, and a label whose `labeled` event cannot be located still
   blocks.
   `review_gate.py` makes no security decision; it once carried a second,
   prose-based veto, and the two gates disagreed in both directions.
5. Branch protection with the same required checks remains the only server-side
   enforcement; it requires a public repository or GitHub Pro.

## Consequences

- `make merge-pr PR=<number>` replaces manual `gh pr merge`.
- A stale failure from an earlier event cannot hide a newer success, and a newer
  failure cannot be hidden by an older success.
- A stale PASS or an approval on a superseded commit can no longer satisfy the
  gate, and a `security-block` cannot be outvoted by an approval. A PR that a
  reviewer merely discusses — including one that says no block is open — is not
  vetoed, because only a structured statement counts.
- One veto implementation means one rule to reason about. A future change to the
  veto semantics belongs in `merge_gate.py`; adding a second path in
  `review_gate.py` is the defect this ADR exists to prevent.
- A direct `gh pr merge` can still bypass the script; the pre-push guard and the
  ADR make that an explicit process violation, not an accident.

## Decision (2026-12-04): the T2/T3 clearance row is a gate, not a courtesy

`security_veto()` refuses only a live block, so a `risk:T2` PR with **no** row
merged through the sanctioned path three times on 2026-12-03: absence read as
clearance, and the merge path could not tell "nothing to report" from "nobody
wrote it". `merge_gate.py --require-security-row` now refuses a T2/T3 merge
unless some comment's first line is `Security: no blocker at <40-hex>` with that
full sha equal to the PR head, written by a login in `SECURITY_LOGINS`.
`scripts/merge-pr.sh` passes the flag on its pre-merge re-read, so it is enforced
where the merge actually happens rather than in a `pull_request` job that a
comment never triggers.

The row is read from issue comments, never from a review: a review's
`commit_id` is re-attached when the branch advances (decision 3 above), so an
old clearance would report the new head. A short sha is refused rather than
prefix-matched for the same reason. A `<!-- security-clear -->` marker or a
`Security-clear:` header still lifts a veto, but neither can satisfy the row
because neither names a head.
