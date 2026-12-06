#!/usr/bin/env bash
# Merge a pull request at the sha the gates actually checked, using the gate
# scripts that are on `main` (#413).
#
# Five scripts decide a merge — the required-check rollup, the verdict checker,
# and the three-file `merge_gate.py` import closure:
#
#   scripts/merge_gate_status.py   tests-ok / review-gate / merge-gate green?
#   scripts/check-verdict.py       is a PASS verdict bound to this exact head?
#   .github/scripts/merge_gate.py  security veto + `security row:` delegate
#   .github/scripts/review_gate.py  (imported by merge_gate.py)
#   .github/scripts/seat_token.py   (imported by review_gate.py)
#
# Each one is compared with its blob on `main`, copied into a `mktemp -d` gate
# directory, hashed, and executed from there. A local copy that drifted, a
# contents read that failed, or a gate script that lost the capability the
# merge path needs is a refusal, never a silent pass.
#
# Usage: scripts/merge-pr.sh <pr-number>
#        MERGE_PR_DRY_RUN=1 scripts/merge-pr.sh <pr-number>
set -euo pipefail

PR="${1:?usage: scripts/merge-pr.sh <pr-number>}"
REPO="${REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DRY_RUN="${MERGE_PR_DRY_RUN:-0}"

die() {
  printf 'merge-pr: %s\n' "$*" >&2
  exit 1
}

GATE_SCRIPTS=(
  scripts/merge_gate_status.py
  scripts/check-verdict.py
  .github/scripts/merge_gate.py
  .github/scripts/review_gate.py
  .github/scripts/seat_token.py
)
REQUIRED_CONTEXTS=(tests-ok review-gate merge-gate)

if [ -z "${GH_TOKEN:-}" ]; then
  GH_TOKEN="$(gh auth token)"
  export GH_TOKEN
fi

HEAD="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"
[ -n "$HEAD" ] || die "no headRefOid for #$PR in $REPO"
echo "PR #$PR head $HEAD"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
GATE="$TMP/gate"
mkdir -p "$GATE"

# 0. Labels are a precondition of the merge itself, not a discovery filter
#    (#557). `auto-merge.sh` refuses to look at a PR carrying one of these, but
#    a direct `scripts/merge-pr.sh <n>` read no label at all — which is how
#    #506 merged 1m45s after a `state:hold` landed. The refusal is issued
#    before any gate script runs, so it cannot be a side effect of the head or
#    of the verdict, and its wording must not match the three strings
#    `auto-merge.sh` upgrades to `--admin` (`is expected` / `base branch policy
#    prohibits` / `add the .--auto. flag`): a refusal that looks like one of
#    those becomes a protected-branch bypass. A label set that cannot be read
#    is a refusal, not a pass: `.labels[]?.name` is not enough, because a
#    parseable response without a `.labels` array (`{"message": "Not Found"}`,
#    `{"labels": null}`, `{"labels": "state:hold"}`, `{"labels": [{"id": 7}]}`)
#    makes jq exit 0 with no output and the hold would be invisible.
BLOCKED_LABELS=(state:hold needs-owner security-block)

# Read the label set and refuse by name. Called twice: before any gate script
# runs, and again immediately before the merge argv (#561 R1), because the gate
# run takes minutes and a `state:hold` added in that window would otherwise be
# visible only to the next caller. Both calls are reads, so the second one costs
# one API call and cannot itself change the outcome of the gates.
check_labels() {
  local labels_json labels reason
  if ! labels_json="$(gh pr view "$PR" -R "$REPO" --json labels 2>"$TMP/labels.err")"; then
    reason="$(tr '\n' ' ' <"$TMP/labels.err" | sed 's/  */ /g;s/^ //;s/ $//')"
    die "cannot read labels for #$PR in $REPO (${reason:-no output}); refusing to merge"
  fi
  if ! labels="$(printf '%s' "$labels_json" | jq -r '
    if (.labels | type) != "array" then
      error("response carries no .labels array")
    else
      .labels[] | if (type == "object") and ((.name | type) == "string") then .name
                 else error("a .labels entry is not an object with a string .name") end
    end' 2>"$TMP/labels.jq.err")"; then
    reason="$(tr '\n' ' ' <"$TMP/labels.jq.err" | sed 's/  */ /g;s/^ //;s/ $//')"
    die "cannot read labels for #$PR in $REPO (${reason:-no output}); refusing to merge"
  fi
  for label in "${BLOCKED_LABELS[@]}"; do
    if printf '%s\n' "$labels" | grep -Fxq -- "$label"; then
      die "refusing to merge #$PR at $HEAD: the $label label is set"
    fi
  done
}

check_labels

# 1. Verify every gate script against `main`, then materialize the bytes that
#    were hashed. Nothing runs from the checkout.
for path in "${GATE_SCRIPTS[@]}"; do
  if ! payload="$(gh api "repos/$REPO/contents/$path?ref=main" 2>"$TMP/contents.err")"; then
    reason="$(tr '\n' ' ' <"$TMP/contents.err" | sed 's/  */ /g;s/^ //;s/ $//')"
    case "$reason" in
      *404*) die "cannot read $path at $REPO@main (404); refusing to gate" ;;
    esac
    die "cannot read $path at $REPO@main (${reason:-no output}); refusing to gate"
  fi

  api_blob="$(printf '%s' "$payload" | jq -r '.sha // empty')"
  api_body="$(printf '%s' "$payload" | jq -r '.content // empty')"
  [ -n "$api_blob" ] || die "cannot read $path at $REPO@main (contents response carried no blob); refusing to gate"

  local_blob="$(git -C "$ROOT" hash-object -- "$path" 2>/dev/null || true)"
  [ -n "$local_blob" ] || die "cannot hash $path in $ROOT; refusing to gate"
  [ "$local_blob" = "$api_blob" ] \
    || die "gate script $path local blob $local_blob != $REPO@main blob $api_blob; refusing to gate with a stale copy"

  target="$GATE/$(basename "$path")"
  printf '%s' "$api_body" | base64 -d >"$target" 2>/dev/null \
    || die "cannot decode $path from $REPO@main; refusing to gate"
  printf 'gate script %s blob %s sha256 %s\n' \
    "$path" "$api_blob" "$(sha256sum "$target" | cut -d' ' -f1)"
done

# 2. The copies must still be able to do the job the merge path asks of them.
#    `merge_gate.py` ignores flags it does not know, so an old copy would gate
#    nothing and still exit 0.
grep -q -- '--require-security-row' "$GATE/merge_gate.py" \
  || die "gate script .github/scripts/merge_gate.py does not implement --require-security-row; refusing to gate"

missing=""
for context in "${REQUIRED_CONTEXTS[@]}"; do
  if ! grep -q -- "$context" "$GATE/merge_gate_status.py"; then
    missing="${missing:+$missing, }$context"
  fi
done
[ -z "$missing" ] \
  || die "gate script scripts/merge_gate_status.py does not name required contexts $missing; refusing to gate"

# 3. Run the copies, not the checkout. `-s` keeps the script's own directory on
#    `sys.path` (that is the only source of the merge_gate/review_gate/
#    seat_token closure) while `env -u PYTHONPATH` keeps every other directory
#    off it. `-I` would imply `-P`, dropping the script directory and breaking
#    the sibling imports.
gh api "repos/$REPO/commits/$HEAD/check-runs?per_page=100" \
  | env -u PYTHONPATH python3 -s "$GATE/merge_gate_status.py" "$HEAD" \
  || die "required checks are not green on $HEAD; refusing to merge"

# The check-run conclusions above are cached from the last `pull_request`
# event. A `security-block` label or comment posted afterwards does not re-run
# the gate, so re-read the veto now. `--require-security-row` makes the same
# veto demand a `Security: no blocker at <head>` row for this head.
env -u PYTHONPATH GH_REPO="$REPO" python3 -s "$GATE/merge_gate.py" \
  --veto-only --require-security-row --pr "$PR" \
  || die "security veto refused the merge of #$PR at $HEAD"

# The verdict must name this head, be long enough, and carry the seats the
# risk tier asks for. The row check delegates to the verified copy.
env -u PYTHONPATH GH_REPO="$REPO" python3 -s "$GATE/check-verdict.py" \
  "$REPO" "$PR" --head "$HEAD" --merge-gate "$GATE/merge_gate.py" \
  || die "verdict check failed for #$PR at $HEAD; refusing to merge"

# 4. Re-read the head immediately before the merge: the two reads are belt and
#    braces with `--match-head-commit`, and the refusal names both sides.
NEW_HEAD="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"
if [ "$NEW_HEAD" != "$HEAD" ]; then
  die "head moved from ${HEAD:0:12} to ${NEW_HEAD:0:12}; re-run the gate"
fi

# The gates above take minutes; a hold added in that window must not be outrun
# by a merge that read the labels once at the start (#561 R1). This is a plain
# re-read, so a label already present is refused with the same message as step 0.
check_labels

MERGE_COMMAND=(gh pr merge "$PR" -R "$REPO" --merge --delete-branch --match-head-commit "$HEAD")
if [ "$DRY_RUN" = "1" ]; then
  echo "would run: ${MERGE_COMMAND[*]}"
  exit 0
fi

# Pin the merge to the sha the gates above checked.
echo "Matching head $HEAD"
"${MERGE_COMMAND[@]}"
