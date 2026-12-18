# Review checklist

One page, three passes: what the author checks before opening a PR, what the
reviewer checks before writing a verdict, and what the merger checks before the
merge button. Every command here is one of the gates defined in the
`Makefile`; `tests/test_review_checklist.py` fails when this page and the gates
drift apart.

## Author, before opening the PR

1. **One issue, one branch, one PR.** The card is `state:ready`; the branch name
   carries its number; the PR body names it with `Fixes #<n>` (or `Refs #<n>`
   when the slice is partial, with a sentence saying what is left).
   Two open PRs claiming one card is mechanically visible before review:
   `python scripts/check_dup_carrier.py --repo HugoXK/janus` prints one line per
   collision (`n=480 n=482 fixes=#454`) and exits 1. It is an inspection, not a
   gate: it is not wired into `merge-pr.sh` or CI.
2. **Run the gates on the tip**, in this order, and paste the output into
   the PR body. The list is `CONTRIBUTING.md`'s block, not a second convention:
   the guard test parses that fence and fails when the two disagree, so adding a
   gate means editing one place.

   ```
   make install            # uv sync --locked --extra dev + the pre-push guard
   uv run pytest
   uv run ruff check .
   make sast
   uv run janus schema check
   uv run janus demo
   uv build
   ```

3. **Point-in-time.** Any feature that reads data accepts `as_of`; a
   computation without one is a review blocker (`CONTRIBUTING.md`, Principles).
4. **Determinism.** Indicators, backtests and calibration must produce the same
   numbers twice. A new test proves it.
5. **Tests, including the error path.** New behaviour gets a positive test and
   at least one refusal test (bad input, missing file, invalid state). Never
   delete or loosen an assertion to get green.
6. **Records.** No API key, broker credential or licensed data in the diff; a
   design change updates the ADR or the relevant `docs/` page.

## Reviewer, before writing a verdict

1. **Read the diff against the card**, not the PR's own summary. The card's
   acceptance criteria are the specification.
2. **Write the verdict against the current tip SHA.** The verdict names the full
   40-character SHA it reviewed; a later commit voids it. One head, one verdict
   — do not re-post a PASS on the same head.
3. **Claim a seat first.** `risk:T3` needs two distinct declared seats bound to
   the same SHA; `risk:T1` and `risk:T2` need one compliant PASS (a `risk:T1` PR
   whose changed paths raise the floor inherits the higher tier's requirement).
   The claim comment is `claim: <seat> at <sha>` before any review and carries
   that seat's `Seat-token-sha256:` (see [docs/REVIEW.md](REVIEW.md)). `<seat>`
   must be on the in-repo roster (`REVIEWER_SEATS` in
   `.github/scripts/seat_token.py`): a name outside it is refused with the roster
   listed, and a verdict's `Reviewer:` line, when present, must name the seat
   that claimed the head.
   A verdict whose `Seat-token:` does not bind to a claim at the live head is
   refused, and `Written-by:` is a human label, not an authorization.
   **The claim must precede the verdict.** The gate reads the claim comment's
   `created_at` and the verdict's `submitted_at` (a comment verdict's
   `created_at`) and refuses a claim strictly later than the verdict it
   authorizes: a claim says "I am taking this seat", so a claim posted after the
   work it vouches for is a ticket bought after the race. Equal instants pass —
   GitHub reports whole seconds, so a claim and a verdict in the same second are
   indistinguishable and the tie goes to the reviewer. A claim from a real login
   that carries no `created_at` is refused rather than assumed early.
   **The claim must be untouched.** The gate refuses a claim whose `updated_at`
   differs from `created_at` by more than two seconds, whose `editor` is set, or
   whose `updated_at` is missing — including an author's own edit (#749). Delete
   the edited comment and post a fresh claim; never edit another account's
   comment in place.
   The effective tier is `max(declared label, floor(changed paths))`: editing
   `.github/scripts/**`, `.github/workflows/**`, the merge scripts, CODEOWNERS,
   the Makefile or a gate test forces T2 whatever the label says.
4. **Re-run, do not trust.** Run the gates yourself on the reviewed tip and
   record the commands and output under `Ran:`. CI results belong under
   `Findings:`, never under `Ran:`.
5. **Look for the counterexample.** Name one input the new code mishandles, or
   state why none exists. A verdict without a `Correctness` line is not a review.
6. **Labels.** Replace `needs-review` with exactly one of `review:approved` or
   `review:changes`; the two never coexist with `needs-review`.
7. **Never commit to the branch under review.** A reviewer who needs a change
   asks for it; the author pushes it.

## Verifying a release signature locally

The manifest records each artifact digest and the `SBOM.json` digest; the
signature proves who signed the manifest bytes. `release verify` treats every
file under `dist/` as an artifact, so keep `MANIFEST.sig.rsa` beside `dist/`,
not inside it. Given the published public key and signature:

```sh
uv run janus release verify --dist dist --manifest dist/MANIFEST.json \
  --sig-asym MANIFEST.sig.rsa --public-key release-public.pem \
  --expect-tag v0.2.0
```

Exit `0` means the artifact bytes, the SBOM digest and the signature match;
exit `1` is a mismatch verdict and exit `2` is bad input (for example a missing
key or an unreadable manifest). The private key is never needed to verify.

## Merger, before merging

1. **The verdict is a PASS on the PR's current head SHA.**
   `make merge-pr PR=<n>` re-runs the checks, runs the repo-local verdict check
   `scripts/check-verdict.py`, re-reads the security row and pins the head it
   gated, so it must return 0. The head is read twice: a head that moved after
   gating aborts with `merge-pr: head moved from <first-12> to <second-12>;
   re-run the gate`, on top of `gh pr merge --match-head-commit <head>`. The
   operator's host-side `check-verdict.sh` is not a path in this repo; it asks
   the same question one step earlier, and `scripts/check-verdict.py` is the
   path that ships.
2. **The required seats** for the effective tier have a PASS at that SHA:
   `risk:T3` two distinct declared seats, `risk:T1` and `risk:T2` one. The
   author is never one of them. The gate computes
   `max(declared label, floor(changed paths))`, so a `risk:T1` PR that touches an
   enforcement path is reported as `risk floor: T2 > declared T1 (<path>)` and
   still needs its seat. The count is not only the merge script's: `review-gate`
   reads the same table (`SEATS_BY_TIER` in `.github/scripts/seat_token.py`,
   #556), so a `risk:T3` head with one seat is red before anyone reaches for a
   merge button, and a shortfall reads
   `seat: risk:t3 needs 2 seats at <head>; found Janus Reviewer 1`.
3. **All required checks are green** on that SHA: `tests-ok`, `review-gate`,
   `merge-gate`. Each context is read by its **newest attempt at that head**
   (#557 AC10): an older failure does not outvote a newer success, an older
   success does not hide a newer failure, and a run whose `head_sha` is another
   head does not count at all. A re-run that turns a red green counts only for
   the run it re-ran.
4. **No `security-block`** label or comment is open on the PR. `merge-pr.sh`
   also refuses `state:hold` and `needs-owner` labels, and refuses the merge
   when the label set cannot be read (#557). The label set is read twice — before
   the gates and again immediately before the merge argv — so a hold added while
   the gates run is seen instead of outrun (#561 R1).
5. **For the effective `risk:T2`/`risk:T3` tier, a Security clearance row is
   bound to that SHA:** a comment whose first line is
   `Security: no blocker at <40-hex>` by a login in `SECURITY_LOGINS`.
   `scripts/merge-pr.sh` enforces it (`merge_gate.py --require-security-row`);
   the merge record quotes the line the veto prints, `security row: comment
   <id> at <head>`, and that sha must equal the merged head. The row follows the
   effective tier, not the label: the path floor raises a declared T1, and a
   `risk:T2`/`T3` label replaced by `risk:T1` after the newest review on the
   live head is refused unless the row covers that head (the timeline braces).
   A marker or a `Security-clear:` header lifts a veto but never satisfies this
   row — it names no head. The comment must also be substantive (**#876**): a
   400-byte floor and at least one concrete path from the diff, so a bare
   65-byte clearance line is ignored and the refusal names the comment and the
   reason instead of reporting the row as missing.

   This is mechanical, not operator diligence: the `merge-gate` required check
   evaluates the row on its no-argument path (`require_row` is true whenever
   `--veto-only` was not passed), so a tiered PR with no row goes red on the
   check itself. `merge-pr.sh` re-reads the row immediately before merging as
   belt-and-braces. A `pull_request` run keeps its currency when a row is
   posted: an `issue_comment` run never creates its own check, it re-runs the
   `pull_request` run already attached to the head. That re-run keeps the
   original `GITHUB_SHA` and re-checks out the original `base.sha`, so a green
   `merge-gate` means "green on the commit and base the run was created with",
   never "re-evaluated against today's `main`"; a new commit is the way to pick
   up a newer `main`.
6. **Merge only through the script:**

   ```
   make merge-pr PR=<n>
   ```

   `gh pr merge` and `--admin` are forbidden: the script re-checks the latest run
   per required check and re-reads the security veto immediately before merging.

   The script runs only the copies of its gate scripts whose bytes it verified
   against `main` (`scripts/merge_gate_status.py`, `scripts/check-verdict.py`,
   `.github/scripts/merge_gate.py`, `.github/scripts/review_gate.py`,
   `.github/scripts/seat_token.py`), prints one
   `gate script <path> blob <api-blob> sha256 <64-hex>` line per copy, and the
   merge record quotes every one. A copy that drifted is refused with
   `refusing to gate with a stale copy`. One refusal is expected rather than a
   regression: until `scripts/check-verdict.py` itself is on `main`, the run
   stops with `merge-pr: cannot read scripts/check-verdict.py at <repo>@main
   (404); refusing to gate`, and no path whitelist may lift it.
7. **After merge**, remove `needs-review` if it is still present, and let the
   `Fixes #<n>` line close the card. Do not close issues by hand.
