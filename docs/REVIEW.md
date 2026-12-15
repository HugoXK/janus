# Review contract: a verdict belongs to a seat

This page is the machine-checkable half of the review process. `Written-by:` is a
human label, not an authorization: it names who says they wrote a verdict, and
nobody verifies it. A verdict is accepted because it proves the seat that claimed
the head wrote it — not because it is signed.

The gap is `#393`: one approved review and one PASS comment at the same head,
signed `HugoXK-bot`, came from a writer that was not a reviewer seat. The gate
saw no difference. `#399` closes it with a claim token.

## The claim comment

The seat dispatcher writes **one comment per claimed seat** on the PR, before any
verdict:

```
claim: <seat> at <40-hex head>
Seat-token-sha256: <64 hex>
session: <session-id>
```

- `<seat>` is a reviewer seat from the roster in `.github/scripts/seat_token.py`
  (`REVIEWER_SEATS`: `Janus Reviewer 1`, `Janus Reviewer 2`, `Janus Reviewer 3`),
  not a GitHub login
  and not a free string (#557 AC9). A login is refused (`Written-by:` and claim
  seats name seats), and a name outside the roster is refused with the roster
  listed, because a seat the dispatcher can mint by typing it is no roster at
  all. The list lives in the module both callers import; no gate reads a
  tree-external roster. A verdict may carry `Reviewer: <seat>` to declare the
  seat signing it, and when it does, that name must `casefold()`-equal the claim's
  seat — otherwise the merge is refused naming both (#506: the verdict declared
  `Janus Reviewer 2` while the claim named `Janus Reviewer 1`).
- `<40-hex head>` is the full head sha the token was issued for.
- `<64 hex>` is `sha256(<raw token>)`. Only the hash is public, and it must be a
  digest the seat itself published at that head before the claim is minted
  (#656) — see the order below.
- `session:` is optional and names the DSH session that took the seat (#559
  item 4). The dispatcher resolves it against the live-session list it holds,
  and the binding line records `claim session <id> live`; when the gate has no
  live list to compare with, it records the id and says
  `not resolved against a live-session list` rather than claiming a check it
  did not run. A session that resolves to **no** live record is refused — a
  claim that names a dead session is a seat nobody is actually holding. An
  empty `session:` line or two `session:` lines are refused as dispatch typos,
  like a malformed hash.
- The dispatcher's `claim:` line must be the *first non-empty line* of that
  comment; quoting it in prose or in a fenced block does not create a claim.
  (A seat's publication is the other direction and is read anywhere in its
  comment — see below.)

The steps are ordered: **the seat publishes its digest → the dispatcher mints the
claim quoting it → the seat submits the verdict.** sha256 is not invertible, so a
claim minted before any seat published the digest can never be satisfied
(`#652`/`#653`). The mint point refuses it (#656): `seat_token.py mint …` exits
`1` naming the seat, the head and the missing publication, printing no `claim:`
line; it exits `0` only when the review account published that exact digest at
this head, and then its two lines are verbatim the claim the gate reads.

### Claims are immutable

A claim authorises a verdict through the body text the gate reads. If that text
can be edited in place, an account that signs verdicts can rewrite the digest
line of a dispatcher claim and then sign a PASS checked against its own edit
(#749). The gate therefore compares a claim's `created_at` with its `updated_at`
and, when the API supplies it, asserts `editor: null`. A difference greater than
two seconds, a non-null `editor`, a missing `updated_at`, or an unreadable
timestamp refuses the claim by name — author, editor when known, and both
timestamps — rather than downgrading it to a legacy claim. The rule is
fail-closed for the author too: an author's own edit invalidates the claim.

The remedy is to delete the edited comment and post a fresh claim at the same
head. Another untouched claim at that head still binds, so an edited comment
does not poison the PR. Team rule adopted 2026-12-08: **never edit another
account's comment in place** — post a correction as a new comment.

A publication is a comment by the **review account** (`HugoXK-bot`), not a claim.
It carries **exactly one bare digest line** anywhere in the body — the prose
around it does not matter — and it names the head it is for. A `claim:` line is
optional; when present it must name the same head. That is the shape #652
comment `7469280566` used, prose first and the digest in a fenced mint template:

```
Seat digest for Janus Reviewer 1 — this is not a claim and binds nothing.
…
Seat-token-sha256: <64 hex>
```

Two bare digest lines, or two different digest values in one comment, publish
nothing; two publications of different digests at the same head are refused as
duplicates. A digest posted by the dispatcher (`HugoXK`) is not a publication —
the two credentials stay disjoint. A fenced or quoted digest counts only because
the *review account* wrote it for that head; a stranger's comment is never
evidence.

The gate reads the same publications. `verify()` — the parser behind
`review_gate.evaluate()` and `merge_gate.py` — refuses a verdict unless the
digest its claim carries was published by the review account for that head, and
the refusal names that condition. A hand-typed `claim:` that was never minted
from a publication therefore no longer binds a PASS.

Claims are read from the PR over the API, never from a local file, so
`auto-merge.sh`, a fresh clone and CI reach the same verdict for the same PR.

### Which comments count

Only a claim comment written by the **seat dispatcher** counts, and the
dispatcher is the main account (`HugoXK`) — the one the Lead already posts
handoff comments from. **Claims are posted by the Lead, never by the seat.** The
two credentials are kept disjoint on purpose: `HugoXK-bot` signs verdicts, and if
it could also publish claims, the account behind a forged PASS could mint the
claim the gate checks it against, which is the `#393` failure `#399` exists to
close. Every other comment on the PR is invisible to the gate, whatever it says:

- A claim-shaped comment from any other login (`claim: some passer-by at <head>`)
  is **ignored**. On a public repository any account can write one, and a gate
  that read it could be refused from outside the team — one line would block
  every merge on the PR.
- A **pre-protocol claim** — a `claim:` line with no `Seat-token-sha256:` line at
  all — is ignored too. Comments from before this protocol (for example `#410`'s
  `7403703902`) cannot be deleted by the seat, and they cannot authorize anything
  either: a token with no digest to match is not a claim. If no claim matches a
  verdict, the refusal says how many legacy claims were skipped.
- A dispatcher comment that **intends** the protocol and is malformed — a
  `Seat-token-sha256:` line that is not 64 hex, a hash with no leading `claim:`
  line, two hash lines, a seat label that is a login — is refused **by name**.
  That is a dispatch-side typo the operator can fix; ignoring it would leave the
  seat waiting for a claim the gate never read.

## The raw token

The dispatcher delivers the raw 32-hex token to the seat out of band (its own
chat). The PR carries the claim's hash before the verdict, and the verdict itself
is public, so the token is readable from the moment the seat posts it. The
guarantee is head-binding, not secrecy:

- a copy replayed **at the same head** is a second PASS for the same seat, which
  seat counting already counts once;
- a copy replayed **at a moved head** is void, because the claim's digest is bound
  to the old head and a new head needs a new claim.

What the published digest buys is that nobody can mint a verdict line that was
never issued. If you need more than that, the token has to leave the PR body.

**One token per (seat, head sha).** The token is void when the head moves: a
verdict at a new head needs a new claim and a new token. A second token for the
same seat and head — or the same token claimed by two seats — is refused, not
accepted.

**One token may sign more than one verdict at the same head.** Re-posting a
verdict with the same token resolves to the same seat, so seat counting stays
honest; what is refused is a *second digest* for the same seat and head. Reuse
is a convenience for a re-posted verdict, not a second seat.

## The verdict

The verdict body carries exactly one bare line:

```
Seat-token: <32 hex>
```

`sha256(token)` must equal the claim's `Seat-token-sha256`, and the claim's head
must equal the `Verdict: … at <sha>` head. The token line is parsed after fenced
code blocks and `>`-quoted lines are stripped: a quoted example never counts as
the verdict's own line, and it never shadows the real one either.

The same rule binds the head, so reviewers post through
`scripts/post-review.sh` rather than by hand: the body's `Verdict:` line must
carry the full 40-hex head immediately after it (`Verdict: PASS at <sha>`). A
head that appears only inside a fenced block or a `>` quote binds nothing, and
the wrapper refuses it with `does not name <sha> adjacent to the verdict`
instead of posting a review the gate will never count (#669).

The POST itself carries that head as `commit_id`, and the wrapper re-reads the
head immediately before posting: a push that lands between the check and the
POST refuses the review with both shas named rather than attaching a verdict to
a head its body never names (#679).

The claim must also exist **before** the verdict, and the head must carry no
more live verdicts than the tier's seat count: two `APPROVED` reviews by the same
seat at one head are refused, with every live review id named so the older one
can be dismissed as `Superseded by review <id> on <head>` (`#565`). A review
already in state `DISMISSED` is not live and does not count. The gate compares the claim
comment's `created_at` with the verdict's `submitted_at` (a comment verdict's
`created_at`) and refuses a claim strictly later than the verdict it authorizes
(#545): a claim says "I am taking this seat", so one posted after the work it
vouches for is a ticket bought after the race. Equal timestamps pass — GitHub
reports whole seconds, so the tie is not evidence either way. A claim from a
real login with no `created_at` is refused, never assumed early; the operator
CLI's bare bodies are files rather than comments and keep their old behaviour.

Only a **submitted** review is a verdict. A draft (`PENDING`) review carries
`submitted_at: null` and a real `created_at`, so it would sort ahead of an
already submitted PASS and be refused for a field it can never have; the gate
therefore orders submitted reviews only (#554). When the reviewer has drafts on
the PR and no submitted verdict, the waiting message names their ids and says
`submit it so it counts`.

## What the gate does with it

`review_gate.evaluate()` — used by the `review-gate` workflow and by
`merge_gate.py` (and therefore by the `merge-gate` workflow) — refuses a PASS
unless the token binds to a claim at the live head. `merge_gate.py` imports the
same `evaluate()`; `.github/scripts/seat_token.py` is the one parser for both,
and the operator's `check-verdict.sh` must call the same parser rather than keep
a second implementation (adding that call is an operator step, not repo code).

Named refusals, all of them red:

| Reason | Message starts with |
| --- | --- |
| no token line | `seat: verdict has no bare \`Seat-token:\` line` |
| account signature | `seat: \`Written-by:\` names the GitHub account …` |
| hash mismatch | `seat: Seat-token does not match the claim's Seat-token-sha256` |
| moved head | `seat: the token was issued for …; a token is void when the head moves` |
| duplicate token | `seat: … second token for the same seat and head is refused` |
| malformed hash | `seat: claim … has a \`Seat-token-sha256:\` line that is not 64 hex characters` |
| empty or duplicate session line | `seat: claim comment carries …` / `… has a \`session:\` line with no session id` |
| dead session | `seat: the claim at … names session … but no live session has that id` |
| ignored claim | `claim comment <id> by <login> ignored: only a dispatcher login (hugoxk) may claim` |
| duplicate live verdict | `head … carries <n> live verdicts by …` (`#565`) |
| missing claim | `seat: no claim comment for head …` |
| claim after the verdict | `seat: the claim at … was created …, after the verdict was submitted …` |
| claim with no time | `seat: the claim at … has no created_at …` |
| verdict with no time | `seat: the verdict has no submitted_at …` |
| only drafts from the reviewer | `waiting for 'Verdict: PASS at …` … `drafts (#…)` … `a draft is not a verdict — submit it so it counts` |

## Operator step for the shell path

`check-verdict.sh` and `auto-merge.sh` live outside this repository and are
shared tooling; this change does not edit them silently. To enforce the same
rule on the manual merge path, the shell check replaces its
`grep -q '^Written-by:'` presence test with a call to the shared parser:

```sh
gh api "repos/HugoXK/$repo/issues/$pr/comments?per_page=100" \
  --jq '[.[].body]' > /tmp/claims.json
python3 .github/scripts/seat_token.py \
  --head "$head" --verdict /tmp/verdict.body --claims /tmp/claims.json
```

`auto-merge.sh` keeps draining only on `check-verdict.sh` rc 0 and keeps every
existing skip (`state:hold`, `security-block`, `needs-owner`, the `risk:T2`
handoff); the seat check is added to that checker, not swapped for any of them.
`Written-by:` stays as the human attribution in the verdict and the merge record.
