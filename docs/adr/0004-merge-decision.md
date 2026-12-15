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
full sha equal to the PR head, written by a login in `SECURITY_LOGINS`. The
comment must also be evidence, not just the sentence (**#876**): a 400-byte floor
and at least one concrete path from the diff, so a bare 65-byte clearance line
is ignored and named with its reason in the refusal.
`scripts/merge-pr.sh` passes the flag on its pre-merge re-read, so it is enforced
where the merge actually happens rather than in a `pull_request` job that a
comment never triggers.

The row is read from issue comments, never from a review: a review's
`commit_id` is re-attached when the branch advances (decision 3 above), so an
old clearance would report the new head. A short sha is refused rather than
prefix-matched for the same reason. A `<!-- security-clear -->` marker or a
`Security-clear:` header still lifts a veto, but neither can satisfy the row
because neither names a head.

## Decision (2026-12-04): the clearance tier is `max(declared, floor(paths))`

`#409`. `#403` edited `merge_gate.py`, `review_gate.py`, `ci.yml` and
`merge-pr.sh` — the enforcement points — under `risk:T1` and merged without a
row. The label was the only input, and the label is author-writable, so the gate
now computes the effective tier as `max(declared label, floor(changed paths))`.

The floor is a table of globs next to `TIERED` in `merge_gate.py`:
`.github/scripts/**`, `.github/workflows/**`, `scripts/merge-pr.sh`,
`scripts/merge_gate_status.py`, `scripts/secret_canary.sh`,
`.github/CODEOWNERS`, `Makefile`, and the gate tests that would have to be
weakened to hide a regression. Globs rather than an enumerated list: a new gate
module or workflow defaults to T2. Matching is repo-root-relative and
case-sensitive; a rename counts on both paths; an unclassifiable path never
lowers a tier. When the floor exceeds the label the gate enforces the floor and
the message says both numbers and the path (`risk floor: T2 > declared T1
(.github/scripts/merge_gate.py)`) instead of returning "not required".

The floor cannot see a `core/janus/**` change to the auth path, a key path or the
audit chain, and outside the floor the label stays author-writable, so a second
guard reads `issues/<n>/timeline` once at gate time: a `risk:T2`/`risk:T3`
**unlabeled** event, then a later `risk:T1` **labeled** event newer than the
newest review's `submitted_at` on the live head, and no row covering that head,
is refused. A review on an older head pins nothing; a row at the live head
clears it. The two guards are independent — the floor reads paths, the braces
read the timeline and reviews — so removing either fails a test rather than
opening a silent hole.

The floor is a lower bound, never a ceiling: a declared `risk:T3` stays T3, an
ordinary `risk:T1` PR touching only non-enforcement paths still needs no row,
and merged PRs are not re-tiered.

## Decision (2026-12-06): a blocking label is a precondition of the merge path

`#557`. `scripts/merge-pr.sh` read no label at all: `state:hold`,
`needs-owner` and `security-block` filtered only the local `auto-merge.sh`
discovery step, so a direct `scripts/merge-pr.sh <n>` merged through a hold
(`#506` landed 1m45s after a `state:hold` arrived). Decision 1 now reads
`gh pr view --json labels` before it reads any gate script and refuses by label
name. Reading before the gate makes the refusal independent of the head and of
the verdict, and its wording avoids the three strings `auto-merge.sh` upgrades
to `--admin`; a refusal that looked like a protected-branch error would be a
bypass, not a refusal.

A label read that fails, or that returns a shape with no array of
`{"name": <string>}` objects, is a refusal and not a pass:
`jq -r '.labels[]?.name'` exits 0 with no output for `{"message": "Not Found"}`,
`{"labels": null}` or `{"labels": [{"id": 7}]}`, which would hide a hold behind
a parseable error body. An empty `labels` array stays a pass, because a PR with
no labels still merges.

## Decision (2026-12-06): a run counts for its own head and by its newest attempt

`#557` AC10. Decision 1 selects the latest run per required context, but "latest"
was the newest by timestamp among every attempt the API returned, and the head
the run belonged to was never read. Two ways to be wrong followed: an older
green attempt could outvote a newer red one, and a green run for another head
could stand in for this one. `scripts/merge_gate_status.py` now reads
`head_sha`: a run that names a head other than the one asked about refuses the
merge with the two heads named, and the newest attempt at this head decides.
Rows without `head_sha` keep their old meaning, because the operator path and
the fixtures supply them without one.

## Decision (2026-12-06): reviewer seats come from an in-repo roster

`#557` AC9. A claim's seat used to be a free string validated only for syntax:
`#498`'s `Janus Reviewer A` was a seat the dispatcher could mint by typing it,
and `#506` merged a verdict that declared `Janus Reviewer 2` while the claim
named `Janus Reviewer 1`, because nothing compared the two names. The roster is
`REVIEWER_SEATS` in `.github/scripts/seat_token.py` — the module both
`review_gate.py` and `scripts/check-verdict.py` import, so one list decides for
both paths. A claim outside it is refused with the seat named and the roster
listed. A verdict may declare `Reviewer: <seat>`; when it does, the name must
`casefold()`-equal the claiming seat, or the merge is refused naming both.
Absence of the line stays valid, because older verdicts carry none; the card's
two instances are the cases where a declaration existed and disagreed.
