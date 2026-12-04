#!/usr/bin/env bash
set -euo pipefail

PR="${1:?usage: scripts/merge-pr.sh <pr-number>}"
REPO="${REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HEAD="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"

echo "PR #$PR head $HEAD"
gh api "repos/$REPO/commits/$HEAD/check-runs?per_page=100" \
  | python3 "$(dirname "$0")/merge_gate_status.py" "$HEAD"

# The check-run conclusions above are cached from the last `pull_request` event.
# A `security-block` label or comment posted after that event does not re-run
# the gate, so re-read the veto now, immediately before the merge. Fail closed:
# `set -e` aborts when this command cannot run or returns a veto.
GH_REPO="$REPO" GH_TOKEN="${GH_TOKEN:-$(gh auth token)}" \
  python3 "$ROOT/.github/scripts/merge_gate.py" --veto-only --require-security-row --pr "$PR"

# Pin the merge to the sha the gate above checked: if a new commit lands between
# the gate and here, the merge is refused instead of merging an unverdicted head.
echo "Matching head $HEAD"
gh pr merge "$PR" -R "$REPO" --merge --delete-branch --match-head-commit "$HEAD"
