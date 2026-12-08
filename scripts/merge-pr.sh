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
# Capability is what a copy *does*, not what its source says (#668): step 2 runs
# `scripts/gate_probe.py` over the copies with fixed fixtures and reads back the
# return codes and messages. A file that only names `--require-security-row` or
# the three required contexts in prose used to satisfy the old greps and then
# gate nothing.
#
# Usage: scripts/merge-pr.sh <pr-number> [--size-exception "<one line>"]
#        MERGE_PR_DRY_RUN=1 scripts/merge-pr.sh <pr-number>
set -euo pipefail

PR="${1:?usage: scripts/merge-pr.sh <pr-number> [--size-exception \"<one line>\"]}"
shift
SIZE_EXCEPTION=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --size-exception)
      SIZE_EXCEPTION="${2:?--size-exception needs the Lead sentence}"
      # AC10 (#702), kept as accepted behaviour in #708: the body copies the
      # exception verbatim, so a newline could forge a second `security row:` or
      # `gated head:` line. Collapsing control characters to one line is the
      # deliberate fix; do not turn this into a rejection.
      SIZE_EXCEPTION="$(printf '%s' "$SIZE_EXCEPTION" \
        | tr -s '\r\n\t' ' ' | tr -d '\000-\010\013\014\016-\037\177')"
      [ -n "$SIZE_EXCEPTION" ] \
        || die "refusing --size-exception: it collapses to an empty line"
      shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
REPO="${REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DRY_RUN="${MERGE_PR_DRY_RUN:-0}"
# `mergeable_state=unstable` is accepted only for the exact non-required
# contexts listed here; a read failure is a refusal, never an empty list (#708).
ADVISORY_ALLOWLIST="$ROOT/scripts/merge-pr-advisory-checks.txt"

die() {
  printf 'merge-pr: %s\n' "$*" >&2
  exit 1
}

# AC9 (#702): every sha is derived in this run; `#701`'s 38-hex gated head
# must refuse here rather than reach a comment.
require_full_sha() {
  local field="$1" value="$2"
  if [ "${#value}" -ne 40 ] || [ -n "${value//[0-9a-f]/}" ]; then
    die "refusing the merge record: $field '$value' is not 40 lowercase hex; nothing was posted"
  fi
}

# AC11/AC12 (#702): binding is a precondition of the merge; the writer repeats
# it. Only `comment <id> at <40-hex>` binds — the `not required` sentinel is a
# row to carry into the record, never a head to compare.
require_security_row_binding() {
  local security_head
  [ -n "$SECURITY_BINDING" ] || return 0
  security_head="$SECURITY_BINDING"
  require_full_sha "security-row head" "$security_head"
  [ "$security_head" = "$HEAD" ] \
    || die "refusing the merge record: the security row binds '$security_head', not the pinned gated head '$HEAD'; nothing was posted"
}

# `#650`: an empty bucket and a missing scope both arrive as 403. The body says
# which, and `rate_limit` is free, so it can name the reset instant.
is_rate_limit() {
  case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
    *"rate limit"*) return 0 ;;
  esac
  return 1
}

rate_limit_message() {
  local reset reset_at
  reset="$(gh api rate_limit 2>/dev/null \
    | jq -r '.resources.core.reset // .rate.reset // empty' 2>/dev/null || true)"
  if [ -n "$reset" ]; then
    reset_at="$(python3 -c 'import datetime, sys; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))' "$reset" 2>/dev/null || true)"
    if [ -n "$reset_at" ]; then
      printf 'GitHub API rate limit exceeded; the REST bucket resets at %s' "$reset_at"
      return 0
    fi
    printf 'GitHub API rate limit exceeded; the REST bucket resets at epoch %s' "$reset"
    return 0
  fi
  printf 'GitHub API rate limit exceeded'
}

GATE_SCRIPTS=(
  scripts/merge_gate_status.py
  scripts/check-verdict.py
  .github/scripts/merge_gate.py
  .github/scripts/review_gate.py
  .github/scripts/seat_token.py
)
# The five hash lines the record quotes, in the order they were printed.
GATE_LINES=()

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
    if is_rate_limit "$reason"; then
      die "refusing to gate: $(rate_limit_message) while reading $path at $REPO@main"
    fi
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
  gate_line="$(printf 'gate script %s blob %s sha256 %s' \
    "$path" "$api_blob" "$(sha256sum "$target" | cut -d' ' -f1)")"
  printf '%s\n' "$gate_line"
  GATE_LINES+=("$gate_line")
done

# 2. The copies must still be able to do the job the merge path asks of them,
#    and that is decided by behaviour, not by source text (#668). The probe is
#    fetched from `main` with the same blob check as the gate scripts, so a
#    drifted local probe cannot vouch for a copy it did not verify.
PROBE_PATH=scripts/gate_probe.py
if ! probe_payload="$(gh api "repos/$REPO/contents/$PROBE_PATH?ref=main" 2>"$TMP/contents.err")"; then
  reason="$(tr '\n' ' ' <"$TMP/contents.err" | sed 's/  */ /g;s/^ //;s/ $//')"
  if is_rate_limit "$reason"; then
    die "refusing to gate: $(rate_limit_message) while reading $PROBE_PATH at $REPO@main"
  fi
  die "cannot read $PROBE_PATH at $REPO@main (${reason:-no output}); refusing to gate"
fi
probe_blob="$(printf '%s' "$probe_payload" | jq -r '.sha // empty')"
[ -n "$probe_blob" ] || die "cannot read $PROBE_PATH at $REPO@main (no blob); refusing to gate"
[ "$(git -C "$ROOT" hash-object -- "$PROBE_PATH" 2>/dev/null || true)" = "$probe_blob" ] \
  || die "$PROBE_PATH differs from $REPO@main; refusing to gate with an unverified probe"
printf '%s' "$probe_payload" | jq -r '.content' | base64 -d >"$GATE/gate_probe.py" 2>/dev/null \
  || die "cannot decode $PROBE_PATH at $REPO@main; refusing to gate"
echo "probe script $PROBE_PATH blob $probe_blob sha256 $(sha256sum "$GATE/gate_probe.py" | cut -d' ' -f1)"

# A probe that cannot run, times out, or refuses a capability is a refusal that
# names the command and the exit code (#668 AC5); it never degrades to "skip
# this capability and merge anyway".
PROBE_RC=0
PROBE_OUTPUT="$(env -u PYTHONPATH timeout 60 python3 -s "$GATE/gate_probe.py" \
  --gate-dir "$GATE" 2>&1)" || PROBE_RC=$?
if [ "$PROBE_RC" -ne 0 ]; then
  printf '%s\n' "$PROBE_OUTPUT" >&2
  die "gate capability probe failed (rc $PROBE_RC) for $GATE/gate_probe.py --gate-dir $GATE; refusing to gate"
fi
printf '%s\n' "$PROBE_OUTPUT"
# A probe that prints nothing is a broken probe, not a pass: the merge path
# reads a per-capability verdict, and "no output" is the one shape that could be
# mistaken for silence-by-success.
printf '%s\n' "$PROBE_OUTPUT" | grep -q '^capability .*: ok' \
  || die "gate capability probe printed no capability verdict for $GATE/gate_probe.py --gate-dir $GATE; refusing to gate"

# 3. Run the copies, not the checkout. `-s` keeps the script's own directory on
#    `sys.path` (that is the only source of the merge_gate/review_gate/
#    seat_token closure) while `env -u PYTHONPATH` keeps every other directory
#    off it. `-I` would imply `-P`, dropping the script directory and breaking
#    the sibling imports.
#
#    `#650`: the old pipeline piped `gh`'s error body into the rollup, so a
#    quota outage surfaced as "required checks are not green". Read the response
#    first, name a rate limit when that is the cause, and only pipe JSON.
if ! checks_payload="$(gh api "repos/$REPO/commits/$HEAD/check-runs?per_page=100" 2>"$TMP/checks.err")"; then
  reason="$(tr '\n' ' ' <"$TMP/checks.err" | sed 's/  */ /g;s/^ //;s/ $//')"
  if is_rate_limit "$reason"; then
    die "refusing to gate: $(rate_limit_message) while reading the required checks for $HEAD"
  fi
  die "cannot read the required checks for $HEAD (${reason:-no output}); refusing to gate"
fi
if ! printf '%s' "$checks_payload" | jq -e . >/dev/null 2>&1; then
  die "cannot read the required checks for $HEAD (the response was not JSON); refusing to gate"
fi
printf '%s' "$checks_payload" \
  | env -u PYTHONPATH python3 -s "$GATE/merge_gate_status.py" "$HEAD" \
  || die "required checks are not green on $HEAD; refusing to merge"

# The check-run conclusions above are cached from the last `pull_request`
# event. A `security-block` label or comment posted afterwards does not re-run
# the gate, so re-read the veto now. `--require-security-row` makes the same
# veto demand a `Security: no blocker at <head>` row for this head.
SECURITY_OUTPUT="$(env -u PYTHONPATH GH_REPO="$REPO" python3 -s "$GATE/merge_gate.py" \
  --veto-only --require-security-row --pr "$PR")" || {
  printf '%s\n' "$SECURITY_OUTPUT" >&2
  die "security veto refused the merge of #$PR at $HEAD"
}
printf '%s\n' "$SECURITY_OUTPUT"
SECURITY_ROW="$(printf '%s\n' "$SECURITY_OUTPUT" | grep -m1 '^security row:' || true)"
SECURITY_BINDING=""
SECURITY_COMMENT_ID=""
# The record may carry exactly two shapes: the `not required` sentinel, or a
# `comment <id> at <40-hex>` row with an optional ` — reason` suffix. A silent
# gate is a broken gate, not a pass, and an unrecognised tail is refused rather
# than skipped (#708). This one parser is both the shape check and the binding.
case "$SECURITY_ROW" in
  "security row: not required") ;;
  "security row: comment "*)
    if [[ "$SECURITY_ROW" =~ ^security\ row:\ comment\ ([0-9]+)\ at\ ([0-9a-f]{40})(\ —\ .*)?$ ]]; then
      SECURITY_COMMENT_ID="${BASH_REMATCH[1]}"
      SECURITY_BINDING="${BASH_REMATCH[2]}"
    else
      die "refusing the merge record: the security row '$SECURITY_ROW' does not name 'comment <id> at <40-hex>' or 'not required'; nothing was posted"
    fi ;;
  "") die "refusing the merge: the security veto gate printed no 'security row:' line for #$PR at $HEAD; a silent gate is not a pass and nothing was posted" ;;
  *) die "refusing the merge record: the security row '$SECURITY_ROW' does not name 'comment <id> at <40-hex>' or 'not required'; nothing was posted" ;;
esac
[ -z "$SECURITY_BINDING" ] || [ -n "$SECURITY_COMMENT_ID" ] \
  || die "refusing the merge record: the security row binds a head but no comment id; nothing was posted"
require_security_row_binding

# The verdict must name this head, be long enough, and carry the seats the
# risk tier asks for. The row check delegates to the verified copy.
CHECK_VERDICT_RC=0
env -u PYTHONPATH GH_REPO="$REPO" python3 -s "$GATE/check-verdict.py" \
  "$REPO" "$PR" --head "$HEAD" --merge-gate "$GATE/merge_gate.py" \
  || CHECK_VERDICT_RC=$?
[ "$CHECK_VERDICT_RC" -eq 0 ] \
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

# 5. Write the merge record inside this script (#563). The record is the only
#    artefact that binds the merged sha to the five gate-script lines and the
#    security row; when it is a separate manual step it is optional, and the
#    proof is three merges with no record at all. A failure here is non-zero and
#    names the merge sha, so a merge is never silent.
write_merge_record() {
  local merge_sha="$1"
  local marker body record_json existing api_parents first_parent second_parent security_head
  require_full_sha "gated head" "$HEAD"
  require_full_sha "merge commit" "$merge_sha"
  require_full_sha "verdict commit_id" "$VERDICT_COMMIT_ID"
  require_full_sha "chief-merge-authorization head" "$HEAD"
  # Parent pair comes from the API, never typed, compared as ordered full strings.
  api_parents="$(gh api "repos/$REPO/commits/$merge_sha" \
    | jq -r '(.parents // [])[] | .sha' || true)"
  first_parent="$(printf '%s\n' "$api_parents" | sed -n 1p)"
  second_parent="$(printf '%s\n' "$api_parents" | sed -n 2p)"
  require_full_sha "first parent" "$first_parent"
  require_full_sha "second parent" "$second_parent"
  [ "$second_parent" = "$HEAD" ] \
    || die "refusing the merge record: API second parent '$second_parent' is not the pinned gated head '$HEAD'; nothing was posted"
  require_security_row_binding
  marker="<!-- merge-record: $REPO#$PR@$merge_sha -->"
  # `--paginate` + `jq -s`: one page is the fast path, but a PR with more than
  # 100 comments must still find its record (#592) — otherwise the lookup misses
  # it and posts a second one.
  if ! existing="$(gh api --paginate "repos/$REPO/issues/$PR/comments?per_page=100" \
    | jq -s --arg marker "$marker" '[.[][] | select((.body // "") | contains($marker))] | length')"; then
    die "merged #$PR at $HEAD (merge sha $merge_sha) but cannot read the existing comments; the merge record was not written"
  fi
  if [ "$existing" != "0" ]; then
    echo "merge record already present for $REPO#$PR at $merge_sha; not writing a second"
    return 0
  fi
  body="$(printf '## Merge record - %s#%s\n\ngated head: %s\nmerge commit: %s' \
    "$REPO" "$PR" "$HEAD" "$merge_sha")"
  body+=$'\n'"verdict: review $VERDICT_REVIEW_ID at $VERDICT_COMMIT_ID"$'\n'
  body+="chief-merge-authorization: status $CMA_STATUS_ID"$'\n'
  body+="check-verdict rc: $CHECK_VERDICT_RC"$'\n'
  if [ -n "$SIZE_EXCEPTION" ]; then
    body+="lead size exception: $SIZE_EXCEPTION"$'\n'
  fi
  body+=$'\n'"${SECURITY_ROW}"$'\n\n'
  for gate_line in "${GATE_LINES[@]}"; do
    body+="${gate_line}"$'\n'
  done
  body+=$'\n'"${marker}"$'\n'
  record_json="$(jq -cn --arg body "$body" '{body: $body}')"
  if ! printf '%s' "$record_json" | gh api --method POST \
    "repos/$REPO/issues/$PR/comments" --input - >/dev/null; then
    die "merged #$PR at $HEAD (merge sha $merge_sha) but the merge record was not written"
  fi
  echo "merge record: $REPO#$PR at $merge_sha"
}

# #702: the record pairs the merge commit with the gated head, so a tree that
# cannot resolve that head (tonight's: seven copied files + `git init`) must
# refuse *before* the merge, not after it.
require_bindable_head() {
  if git -C "$ROOT" cat-file -e "$HEAD^{commit}" 2>/dev/null; then
    return 0
  fi
  if [ -n "$(git -C "$ROOT" remote 2>/dev/null || true)" ] \
    && git -C "$ROOT" fetch --quiet --no-tags origin "$HEAD" >/dev/null 2>&1 \
    && git -C "$ROOT" cat-file -e "$HEAD^{commit}" 2>/dev/null; then
    return 0
  fi
  die "gate tree $ROOT cannot resolve gated head ${HEAD:0:12}: the commit is not in the tree and no origin can fetch it, so the merge commit could not be bound to the head and #$PR was not merged; give the gate tree an origin from $REPO"
}

# The record pairs the gated head with the merge commit, so the merge commit
# has to *be* the merge of that head, not merely contain it (#654). `gh pr merge
# --merge` produces exactly two parents and `^2` is the merged head; ancestry
# alone accepted a merge whose second parent was another branch.
require_gated_head_ancestor() {
  local merge_sha="$1" second_parent
  if ! git -C "$ROOT" cat-file -e "$merge_sha^{commit}" 2>/dev/null \
    && [ -n "$(git -C "$ROOT" remote 2>/dev/null || true)" ]; then
    # A shallow or history-less tree may reach it through its origin; a fetch
    # that still fails is the refusal named below, never a missing record.
    git -C "$ROOT" fetch --quiet --no-tags origin "$merge_sha" >/dev/null 2>&1 || true
  fi
  if ! git -C "$ROOT" cat-file -e "$merge_sha^{commit}" 2>/dev/null; then
    die "merge commit ${merge_sha:0:12} is not in $ROOT and no origin can fetch it (shallow or history-less tree?), so gated head ${HEAD:0:12} cannot be checked for #$PR; the merge record was not written"
  fi
  if ! git -C "$ROOT" merge-base --is-ancestor "$HEAD" "$merge_sha" 2>/dev/null; then
    die "gated head ${HEAD:0:12} is not an ancestor of merge commit ${merge_sha:0:12} for #$PR; the merge record was not written"
  fi
  if ! second_parent="$(git -C "$ROOT" rev-parse --verify --quiet "${merge_sha}^2" 2>/dev/null)"; then
    die "merge commit ${merge_sha:0:12} has no second parent, so it cannot be the merge of gated head ${HEAD:0:12} for #$PR; the merge record was not written"
  fi
  if [ "$second_parent" != "$HEAD" ]; then
    die "merge commit ${merge_sha:0:12} has second parent ${second_parent:0:12}, not gated head ${HEAD:0:12} for #$PR; the merge record was not written"
  fi
}

# #702 AC7: `check-verdict` rc=0 is not consent from the merge endpoint — on
# #701 stale failure rows held `mergeable_state` at `blocked`. Read it first.
#
# #761: `gh pr view --json` has no `mergeableState` field. That spelling is the
# REST pull payload key; the GraphQL-backed field is `mergeStateStatus`, and the
# old read was rejected by `gh` outright, leaving `stdout` empty — which is why
# every merge died on the `*)` arm with the empty-read tell `mergeable=unknown`.
# The enum is upper case (`CLEAN|UNSTABLE|BLOCKED|DIRTY|UNKNOWN|…`) while the
# arms below speak lower case, so the value is downcased inside the same `-q`
# expression that the read logs.
require_mergeable() {
  local mergeable state row
  if ! row="$(gh pr view "$PR" -R "$REPO" \
    --json mergeable,mergeStateStatus \
    -q '[.mergeable, (.mergeStateStatus // "unknown" | ascii_downcase)] | @tsv' \
    2>"$TMP/mergeable.err")"; then
    die "cannot read the merge endpoint's verdict for #$PR at $HEAD ($(tr '\n' ' ' <"$TMP/mergeable.err" | sed 's/  */ /g;s/^ //;s/ $//')); refusing to merge and no record was written"
  fi
  IFS=$'\t' read -r mergeable state <<<"$row"
  # An empty here-string still feeds `read` one line and it returns 0 with two
  # empty fields, so a failed read is refused by name: an empty field is not the
  # endpoint's `unknown`, and the two must not be confused again (#761).
  if [ -z "$mergeable" ] || [ -z "$state" ]; then
    die "cannot read the merge endpoint's verdict for #$PR at $HEAD (the response carried no mergeable/mergeStateStatus); refusing to merge and no record was written"
  fi
  case "$state" in
    clean) ;;
    unstable)
      # `unstable` is what GitHub reports when a *non-required* check failed.
      # Enumerate the same head's check runs and accept only the exact context
      # names in the repository allowlist; a missing or unreadable file refuses
      # (#708). `clean` never reads the file and needs no extra API call.
      local failing uncovered context
      failing="$(printf '%s' "$checks_payload" | jq -r --arg head "$HEAD" '
        .check_runs[]?
        | select((.head_sha // "") == $head)
        | select(.conclusion as $c | ["failure", "timed_out", "cancelled", "action_required"] | index($c))
        | .name' | sort -u)"
      if [ -z "$failing" ]; then
        die "merge endpoint says #$PR at $HEAD is unstable, but no failing check run at this head can be named; refusing to merge and no record was written"
      fi
      [ -r "$ADVISORY_ALLOWLIST" ] \
        || die "merge endpoint says #$PR at $HEAD is unstable, but the advisory allowlist '$ADVISORY_ALLOWLIST' cannot be read; refusing to merge and no record was written"
      uncovered=""
      while IFS= read -r context; do
        [ -n "$context" ] || continue
        case "$context" in
          "secret scan"|"static analysis (SAST)"|"dependency audit")
            die "merge endpoint says #$PR at $HEAD is unstable; failing context '$context' is a security context that may never be advisory; refusing to merge and no record was written" ;;
        esac
        if ! grep -Fxq -- "$context" "$ADVISORY_ALLOWLIST"; then
          uncovered+="${uncovered:+, }$context"
        fi
      done <<<"$failing"
      if [ -n "$uncovered" ]; then
        die "merge endpoint says #$PR at $HEAD is unstable; failing check(s): $(printf '%s' "$failing" | paste -sd, -); not in the advisory allowlist '$ADVISORY_ALLOWLIST': $uncovered; refusing to merge and no record was written"
      fi
      ;;
    *)
      die "merge endpoint says #$PR at $HEAD is not mergeable (mergeable=${mergeable:-unknown}, mergeable_state=${state:-unknown}); re-run the failing check suites and retry — no record was written"
      ;;
  esac
}

MERGE_COMMAND=(gh pr merge "$PR" -R "$REPO" --merge --delete-branch --match-head-commit "$HEAD")
if [ "$DRY_RUN" = "1" ]; then
  echo "would run: ${MERGE_COMMAND[*]}"
  exit 0
fi

# AC8 (#702): the record is complete at write time, so every id it names is read
# here, and a missing one refuses rather than being appended later. AC9: the head
# is validated first, before any id is read or comment posted.
require_full_sha "gated head" "$HEAD"
verdict_row="$(gh api --paginate "repos/$REPO/pulls/$PR/reviews?per_page=100" \
  | jq -s -r --arg head "$HEAD" \
    '[.[][] | select(.state == "APPROVED" and .commit_id == $head)] | last | [.id, .commit_id] | @tsv' || true)"
IFS=$'\t' read -r VERDICT_REVIEW_ID VERDICT_COMMIT_ID <<<"$verdict_row"
[ -n "$VERDICT_REVIEW_ID" ] && [ "$VERDICT_COMMIT_ID" = "$HEAD" ] \
  || die "cannot read the APPROVED verdict review and its commit_id for #$PR at $HEAD; refusing to merge (the record could not name it)"
# Newest status wins, ordered by (created_at, id). The statuses endpoint returns
# newest first, but the API's page order is not a contract: a re-sign must be the
# one the record names regardless of how the page is ordered (#708).
CMA_STATUS_ID="$(gh api --paginate "repos/$REPO/commits/$HEAD/statuses?per_page=100" \
  | jq -s -r '[.[][] | select(.context == "chief-merge-authorization")] | sort_by((.created_at // ""), (.id // 0)) | last | .id // empty' || true)"
[ -n "$CMA_STATUS_ID" ] \
  || die "cannot read the chief-merge-authorization status for #$PR at $HEAD; refusing to merge (the record could not name it)"

# A re-run must reach the record writer (#592). `gh pr merge` fails on a PR that
# is already merged, so a merge whose record POST was lost could never be
# recovered by running this script again — the evidence is a merged PR with no
# record. The guard turns the second run into a record repair instead of a
# second merge attempt that can only fail.
PR_STATE="$(gh pr view "$PR" -R "$REPO" --json state -q .state)"
if [ "$PR_STATE" = "MERGED" ]; then
  MERGE_SHA="$(gh pr view "$PR" -R "$REPO" --json mergeCommit -q '.mergeCommit.oid // empty')"
  [ -n "$MERGE_SHA" ] \
    || die "#$PR is already merged but its merge commit sha cannot be read; the merge record was not written"
  echo "PR #$PR is already merged at $MERGE_SHA; not merging again"
  require_gated_head_ancestor "$MERGE_SHA"
  write_merge_record "$MERGE_SHA"
  exit 0
fi

# AC1/AC7 (#702): both refusals precede the call, so `pr merge` is never
# followed by "the record was not written".
require_bindable_head
require_mergeable

# Pin the merge to the sha the gates above checked.
echo "Matching head $HEAD"
MERGE_RC=0
"${MERGE_COMMAND[@]}" || MERGE_RC=$?
if [ "$MERGE_RC" -ne 0 ]; then
  # `gh pr merge` merges first and deletes the branch second (#641 D2): with
  # `delete_branch_on_merge=true` the delete can 404 after a successful merge,
  # so that failure costs the exit code, not the record. A merge that did not
  # land stays a failure with no record.
  STATE_AFTER="$(gh pr view "$PR" -R "$REPO" --json state -q .state 2>/dev/null || true)"
  if [ "$STATE_AFTER" != "MERGED" ]; then
    die "merge of #$PR at $HEAD failed (gh exit $MERGE_RC, state ${STATE_AFTER:-unknown}); the merge record was not written"
  fi
  printf 'merge-pr: warning: gh exited %s after the merge landed (branch delete); the merge record will still be written\n' "$MERGE_RC" >&2
fi

MERGE_SHA="$(gh pr view "$PR" -R "$REPO" --json mergeCommit -q '.mergeCommit.oid // empty')"
[ -n "$MERGE_SHA" ] \
  || die "merged #$PR at $HEAD but cannot read the merge commit sha; the merge record was not written"
require_gated_head_ancestor "$MERGE_SHA"
write_merge_record "$MERGE_SHA"
