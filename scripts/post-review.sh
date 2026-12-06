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
# invocation, a readable body that names the head it is posted at, a non-zero
# exit when the POST fails, and the quotable `review <id> at <sha>` line the
# merge record quotes. That body/head binding is the satisfiable half of #569's
# intent; the checker's verdict logic stays where it belongs, in the merge path.
#
# Usage: scripts/post-review.sh <pr> --body-file <file> [--event APPROVE]
#
# Exit 0 after exactly one review POST. A missing body, an unreadable head or a
# failed POST is non-zero with no review posted.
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

HEAD="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"
if [ -z "$HEAD" ]; then
  printf 'post-review: no headRefOid for #%s in %s; refusing to post\n' "$PR" "$REPO" >&2
  exit 1
fi
printf 'post-review: posting on #%s at %s\n' "$PR" "$HEAD"

# The satisfiable half of #569's guard: the verdict body must name the head it
# would be bound to. `check-verdict` cannot do this job before the POST (see the
# header), but a body that never mentions the live head would be a verdict on
# some other commit, so that is refused here without reading the PR's reviews.
if ! grep -Fiq -- "$HEAD" "$BODY"; then
  printf 'post-review: %s does not name %s, the head it would be posted at; refusing to post\n' \
    "$BODY" "$HEAD" >&2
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

printf 'review %s at %s\n' "$REVIEW_ID" "$HEAD"
