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
   `tests-ok`, `review-gate`, and `merge-gate` are all successful.
2. `merge_gate.py` also selects the latest `tests-ok` run instead of any run.
3. `review_gate.py` binds a verdict to exactly one head: the token adjacent to
   the verdict phrase must be the full 40-character head SHA, on the same line,
   outside fenced blocks and `>` quotes. Two weaker bindings are gone: a
   review's `commit_id` (GitHub re-attaches it when the branch advances, so an
   old approval reports the new head) and the 7-character prefix anywhere in a
   comment (mineable at 2**28 work, and matched by any prose quoting the short
   SHA). There is no fallback path.
4. A live `security-block` comment is a veto: the gate returns failure even when
   a bound verdict exists, because a machine veto that an approval can outvote
   is advisory. Only the newest non-author comment mentioning a
   `security-block` decides, and it lifts the veto only when it says the block
   is cleared. The PR author's own comments are ignored, so they can neither
   raise nor clear it.
5. Branch protection with the same required checks remains the only server-side
   enforcement; it requires a public repository or GitHub Pro.

## Consequences

- `make merge-pr PR=<number>` replaces manual `gh pr merge`.
- A stale failure from an earlier event cannot hide a newer success, and a newer
  failure cannot be hidden by an older success.
- A stale PASS or an approval on a superseded commit can no longer satisfy the
  gate, and a `security-block` cannot be outvoted by an approval.
- A direct `gh pr merge` can still bypass the script; the pre-push guard and the
  ADR make that an explicit process violation, not an accident.
