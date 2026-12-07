#!/usr/bin/env bash
# Post one formal review and print the line the merge record quotes (#559 item 5).
#
# The write-anyway path: on 2026-12-05 a reviewer invocation ran
# `check-verdict` on #514, got `DO NOT MERGE`, and POSTed the review anyway.
# The first guard built for that ("a red checker cannot be followed by a review")
# was circular: `check-verdict` reads the verdicts, so a head with no verdict is
# red by construction, and after the first verdict the #565 duplicate rule turns
# it red again. Gating the POST on it made this wrapper unable to post anything
# (#559 R1). The direction is the other way round: a verdict is what
# `check-verdict` later consumes.
#
# So this wrapper guarantees only what it can check by itself: one POST per
# invocation, a body whose verdict line binds the head it is posted at, a
# non-zero exit when the POST fails, and the quotable `review <id> at <sha>` line
# the merge record quotes. That body/head binding is the satisfiable half of
# #569's intent; the checker's verdict logic stays where it belongs, in the
# merge path.
#
# The body check is necessary but not the binding (#679): GitHub attaches a
# review to the PR's *current* head, not to the head this script read. The POST
# therefore carries `commit_id: <checked sha>`, and the head is re-read just
# before the POST; a push in that window refuses the review and names both shas.
#
# Usage: scripts/post-review.sh <pr> --body-file <file> [--event APPROVE]
#
# Exit 0 after exactly one review POST. A missing body, an unreadable head or a
# failed POST is non-zero with no review posted.
#
# Head binding is the gate's rule, not a second one (#669): the body must carry
# the full 40-hex head *adjacent* to `Verdict: PASS|REQUEST_CHANGES`, exactly as
# `review_gate.bound_verdict()` parses it. A head that appears only inside a
# fenced block or a `>` quote binds nothing at the gate, so the wrapper refuses
# it here instead of posting a review the gate will never count.
set -euo pipefail

if [ "$#" -lt 1 ]; then
  printf 'post-review: usage: %s <pr> --body-file <file> [--event APPROVE|REQUEST_CHANGES|COMMENT]\n' \
    "${BASH_SOURCE[0]}" >&2
  exit 2
fi
PR="$1"
shift

# The one parser both sides use (#669): the gate imports it, and this wrapper
# calls it rather than re-deriving "does the body mention the head" with grep.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
GATE_DIR="$SCRIPT_DIR/../.github/scripts"
PYTHON="${PYTHON:-python3}"

BODY=""
EVENT="APPROVE"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --body-file)
      BODY="${2:?--body-file needs a path}"
      shift 2
      ;;
    --event)
      EVENT="${2:?--event needs a value}"
      shift 2
      ;;
    *)
      printf 'post-review: unknown argument %s\n' "$1" >&2
      exit 2
      ;;
  esac
done

if [ -z "$BODY" ]; then
  echo "post-review: --body-file is required" >&2
  exit 2
fi
if [ ! -s "$BODY" ]; then
  printf 'post-review: %s is missing or empty; refusing to post\n' "$BODY" >&2
  exit 2
fi
case "$EVENT" in
  APPROVE | REQUEST_CHANGES | COMMENT) ;;
  *)
    printf 'post-review: --event %s is not a review event\n' "$EVENT" >&2
    exit 2
    ;;
esac

REPO="${REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}"

HEAD="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"
if [ -z "$HEAD" ]; then
  printf 'post-review: no headRefOid for #%s in %s; refusing to post\n' "$PR" "$REPO" >&2
  exit 1
fi
printf 'post-review: posting on #%s at %s\n' "$PR" "$HEAD"

# The satisfiable half of #569's guard, with the gate's own parser (#669): a
# body that never binds the live head would be a verdict on some other commit,
# and a body whose only mention of the head is fenced or quoted binds nothing at
# all. `grep -F` accepted both, so one review reached the wire that the gate
# could never count; now the accept set is `bound_verdict(...) is not None`.
if [ ! -f "$GATE_DIR/review_gate.py" ]; then
  printf 'post-review: %s is not readable; cannot bind the body to the head\n' \
    "$GATE_DIR/review_gate.py" >&2
  exit 1
fi
if ! BOUND="$("$PYTHON" -c '
import sys

scripts_dir, head = sys.argv[1], sys.argv[2]
sys.path.insert(0, scripts_dir)
import review_gate

print(review_gate.bound_verdict(sys.stdin.read(), head) or "")
' "$GATE_DIR" "$HEAD" < "$BODY")"; then
  printf 'post-review: could not evaluate the verdict binding in %s; refusing to post\n' \
    "$BODY" >&2
  exit 1
fi
if [ -z "$BOUND" ]; then
  printf 'post-review: %s does not name %s adjacent to the verdict; refusing to post\n' \
    "$BODY" "$HEAD" >&2
  exit 1
fi

if [ "${POST_REVIEW_DRY_RUN:-}" = "1" ]; then
  printf 'would post review at %s\n' "$HEAD"
  exit 0
fi

# Belt and braces for the same window (#679): the payload pins `commit_id`, but
# a head that moved between the read at the top and this line means the verdict
# was checked against a head that no longer exists. Refuse rather than post a
# review at a head the body never names.
if ! HEAD_AT_POST="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"; then
  printf 'post-review: could not re-read the head of #%s in %s; refusing to post\n' \
    "$PR" "$REPO" >&2
  exit 1
fi
if [ -z "$HEAD_AT_POST" ]; then
  printf 'post-review: no headRefOid for #%s in %s before the POST; refusing to post\n' \
    "$PR" "$REPO" >&2
  exit 1
fi
if [ "$HEAD_AT_POST" != "$HEAD" ]; then
  printf 'post-review: #%s moved from %s to %s between the verdict check and the POST; refusing to post\n' \
    "$PR" "$HEAD" "$HEAD_AT_POST" >&2
  exit 1
fi

PAYLOAD="$(jq -cn --arg event "$EVENT" --arg sha "$HEAD" --rawfile body "$BODY" \
  '{event: $event, body: $body, commit_id: $sha}')"
if ! RESPONSE="$(printf '%s' "$PAYLOAD" \
  | gh api --method POST "repos/$REPO/pulls/$PR/reviews" --input -)"; then
  printf 'post-review: review POST failed for #%s at %s; no review posted\n' \
    "$PR" "$HEAD" >&2
  exit 1
fi
REVIEW_ID="$(printf '%s' "$RESPONSE" | jq -r '.id // empty')"
if [ -z "$REVIEW_ID" ]; then
  printf 'post-review: review POST returned no id for #%s at %s; cannot print the quotable line\n' \
    "$PR" "$HEAD" >&2
  exit 1
fi

printf 'review %s at %s\n' "$REVIEW_ID" "$HEAD"
