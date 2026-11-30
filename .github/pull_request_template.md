## Summary

<!-- What changed, and why? One or two paragraphs. -->

## Linked issues

<!-- Closes #... -->

## Type of change

- [ ] Feature
- [ ] Fix
- [ ] Refactor
- [ ] Tests
- [ ] Docs / CI

## Verification

- [ ] `uv run ruff check .`
- [ ] `uv run pytest`
- [ ] `uv run janus schema check`
- [ ] `uv run janus demo`
- [ ] No secrets, API keys, or licensed data added
- [ ] New public behavior is documented

## Review

Reviewer checklist:

- [ ] Scope matches the linked issue
- [ ] Tests cover the new behavior and the failure path
- [ ] Point-in-time rules are preserved (no future data, no overwriting as-filed facts)
- [ ] No financial advice or return promises in copy
- [ ] Merge only after `tests-ok`, `review-gate`, and `merge-gate` are green
- [ ] The verdict names the current head as the adjacent full 40-character SHA
      (`Verdict: PASS at <sha>`); a short prefix, a bare `commit_id`, or a SHA on
      another line does not bind
- [ ] No live `security-block` stands on this PR, as the one structured check in
      `merge_gate.py` reads it (contract: ADR 0004 §4): the label, or a
      `Security-block:` / `<!-- security-block -->` statement. A `Security-clear:`
      / `<!-- security-clear -->` / `Security: no blocker at …` statement lifts
      it only if written after the block by a login in `SECURITY_LOGINS`. The
      allowlist is tested first, and under the default shared login the author's
      login is in it, so the author **can** lift a block posted by another seat.
      A login outside `SECURITY_LOGINS` lifts nothing, except that an author
      whose login is outside `SECURITY_LOGINS` can retract a block it posted
      itself or one derived from the label
