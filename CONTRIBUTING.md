# Contributing

Thanks for taking a look at Janus.

Repository-level rules that every agent session and contributor reads first —
including the issue-review attestation format — live in `AGENTS.md`; this file
covers the code and review workflow.

## Development

```bash
uv sync --extra dev
uv run pytest
uv run ruff check .
uv run janus schema check
uv run janus demo
uv build
```

The last line is the packaging gate: it must pass on a prepared lane worktree,
which carries local-only `*.local.md` symlinks at the build root. Those links
are never part of the sdist (`[tool.hatch.build.targets.sdist]` excludes them),
and `tests/test_packaging_build_root.py` proves the build still works when they
are present.

## First contribution

Everything you need to land a docs or test PR is on two pages:

- `docs/CODE-TOUR.md` — where each part of the tree lives and the one command
  that exercises it.
- `docs/REVIEW-CHECKLIST.md` — the five gates, what a reviewer checks, and how a
  merge is allowed to happen.
- `docs/REVIEW.md` — the seat/token contract: a verdict is bound to the seat that
  claimed the head, and `Written-by:` is attribution, not authorization. The Lead
  posts the claim with the main credential (`HugoXK`) and passes the raw token to
  the seat; the review account (`HugoXK-bot`) signs the verdict and cannot claim.

The short version: take a card that is `state:ready`, one issue gets one branch
and one PR, run the gates on the tip, and put the command output in the PR body.
You do not need private context to start; if a page is missing a detail, that is
a docs card worth filing after the issue freeze.

## Principles

- **Point-in-time or it didn't happen.** Every feature that reads data must
  support an `as_of` view.
- **LLMs reason; software computes.** Indicators, backtests, and calibration
  stay deterministic.
- **No advice, no execution.** Janus is research tooling. Do not add broker
  execution or return promises.
- **Free by default.** The core loop must run without a paid API.
- **Small surfaces.** Prefer a narrow, testable module over a large framework.

## Merging

Use `make merge-pr PR=<number>` (or `scripts/merge-pr.sh <number>`). It selects
the latest run per required check for the PR head and refuses to merge unless
`tests-ok`, `review-gate`, and `merge-gate` are green. After that check and
immediately before merging, it re-runs the security veto
(`merge_gate.py --veto-only`) so a `security-block` label or comment posted
after the last gate run still stops the merge. Do not use `gh pr merge`
directly.

For a `risk:T2`/`risk:T3` PR, the clearance row
(`Security: no blocker at <40-hex>` from a login in `SECURITY_LOGINS`) and any
open `security-block` are merge-blocking **by construction**, not by operator
diligence: the `merge-gate` required check evaluates both on its no-argument
path. Posting a row does not create a check of its own — a comment fires no
`pull_request` event, so the gate re-runs the `pull_request` run already
attached to the head, which keeps the original `GITHUB_SHA` and `base.sha`. A
green `merge-gate` therefore means green on the commit and base that run was
created with; only a new commit re-evaluates against a newer `main`.

## Pull requests

- Never push directly to `main`; every change goes through a PR.
- A PR needs a review and green checks before merge.
- Required checks: `tests-ok`, `review-gate`, and `merge-gate`.
- Add or update tests.
- Adding an MCP tool is one file under `core/janus/mcp/tools/` plus
  `python scripts/gen_mcp_registry.py --write`; the tool table in
  `docs/MCP.md` is generated and `--check` (run by `uv run pytest`)
  fails when it drifts. Do not edit that table by hand.
- Keep the demo working: `uv run janus demo`.
- Update the relevant ADR or doc when a design decision changes.
- Do not commit API keys, broker credentials, or licensed data.
- Link the issue from `docs/BACKLOG.md` and keep the PR focused.
