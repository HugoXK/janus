#!/usr/bin/env bash
# Post one formal review, but only when the verdict checker is green (#559 item 5).
#
# The write-anyway path: on 2026-12-05 a reviewer invocation ran
# `check-verdict` on #514, got `DO NOT MERGE`, and POSTed the review anyway.
# Nothing in the repository tied a review POST to a passing `check-verdict`;
# `scripts/check-verdict.py` was only called by `scripts/merge-pr.sh`. This
# wrapper is the repo-side guard: a red checker cannot be followed by a review
# in the same invocation, whichever host-side session is live.
#
# Usage: scripts/post-review.sh <pr> --body-file <file> [--event APPROVE]
#
# Exit 0 after exactly one review POST (and print the quotable line the merge
# record quotes). Any checker refusal, a head that moved while the checker ran,
# or a failed POST is non-zero with no review posted.
set -euo pipefail

PR="${1:?usage: scripts/post-review.sh <pr> --body-file <file> [--event APPROVE|REQUEST_CHANGES|COMMENT]}"
shift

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
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

HEAD="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"
if [ -z "$HEAD" ]; then
  printf 'post-review: no headRefOid for #%s in %s; refusing to post\n' "$PR" "$REPO" >&2
  exit 1
fi
printf 'post-review: gating #%s at %s\n' "$PR" "$HEAD"

set +e
CHECK_OUTPUT="$(python3 "$ROOT/scripts/check-verdict.py" "$REPO" "$PR" --head "$HEAD" 2>&1)"
CHECK_RC=$?
set -e
printf '%s\n' "$CHECK_OUTPUT"
if [ "$CHECK_RC" -ne 0 ]; then
  printf 'post-review: check-verdict rc=%s at %s; no review posted\n' \
    "$CHECK_RC" "$HEAD" >&2
  exit 1
fi

# The checker read the PR minutes ago; a head that moved since then is not the
# head the verdict would bind.
NEW_HEAD="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"
if [ "$NEW_HEAD" != "$HEAD" ]; then
  printf 'post-review: head moved from %s to %s while the checker ran; no review posted\n' \
    "$HEAD" "$NEW_HEAD" >&2
  exit 1
fi

PAYLOAD="$(jq -cn --arg event "$EVENT" --rawfile body "$BODY" \
  '{event: $event, body: $body}')"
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

printf 'review %s at %s via check-verdict rc=0\n' "$REVIEW_ID" "$HEAD"
