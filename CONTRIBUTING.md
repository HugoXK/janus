# Contributing

Thanks for taking a look at Janus.

Repository-level rules that every agent session and contributor reads first —
including the issue-review attestation format — live in `AGENTS.md`; this file
covers the code and review workflow.

## Development

```bash
make install            # uv sync --locked --extra dev + the pre-push guard
uv run pytest
uv run ruff check .
make sast
uv run janus schema check
uv run janus demo
uv build
```

`make sast` is the static-analysis pass: the pinned `ruff` `S` rule pack
(flake8-bandit shapes) over `core/janus` and `scripts`. A new `S` finding is a
red pull request, and suppressing one takes `# noqa: S<code>  # <reason>` on
the line, where the reason says why the value cannot come from outside. The
same command runs as the blocking `static-analysis` job in CI, and
`tests/test_sast_gate.py` fails if the two ever disagree.

The last line is the packaging gate: it must pass on a prepared lane worktree,
which carries local-only `*.local.md` symlinks at the build root. Those links
are never part of the sdist (`[tool.hatch.build.targets.sdist]` excludes them),
and `tests/test_packaging_build_root.py` proves the build still works when they
are present.

## Proving a test fails on another tree

`pyproject.toml` puts this repository's `core/` at the front of pytest's import
path, so a plain `uv run pytest` always imports the working tree. To show that
a new test also passes (or fails) on another tree, run it through the wrapper:

```bash
scripts/pytest-tree.sh /path/to/other/tree tests/test_the_probe.py -q
```

It points `PYTHONPATH` at `<tree>/core`, clears pytest's `pythonpath` override,
leaves the tree under test untouched, and prints `resolved: <janus.__file__>`
so the report shows which tree was imported. A directory without
`core/janus/__init__.py` is refused with `tree_not_janus: <tree>` and exit 2.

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

Use `make merge-pr PR=<number>` (or `scripts/merge-pr.sh <number>`).
`gh pr merge` and `--admin` are forbidden: the script is the only path that
runs the gates and the merge as one step.

The script runs five gate scripts, and only ever the copies whose bytes it
verified against `main`:

- `scripts/merge_gate_status.py` — the required-check rollup (`tests-ok`,
  `review-gate`, `merge-gate`);
- `scripts/check-verdict.py` — the PASS verdict, bound to the full 40-character
  head sha, 800 characters or longer, with the seats the risk tier asks for;
- `.github/scripts/merge_gate.py` — the security veto and the `security row:`
  delegate;
- `.github/scripts/review_gate.py` and `.github/scripts/seat_token.py` — the
  import closure `merge_gate.py` loads.

Each script is read from the contents API at `main`, compared with
`git hash-object` of the local file, written to a private `mktemp -d` directory
and executed from there with `env -u PYTHONPATH python3 -s`. A copy that drifted
from `main` is refused (`refusing to gate with a stale copy`), and so is a copy
that lost the capability the merge path needs. The run prints one line per
script:

```
gate script <path> blob <api-blob> sha256 <64-hex>
```

a merge record quotes all five. It also quotes the row line the veto prints,
`security row: comment <id> at <head>`, and that sha must equal the merged head.

The script writes that record in one POST, before it can print
`merge record: <repo>#<n> at <sha>`: the gated head, the merge commit, the
verdict review id and its `commit_id`, the `chief-merge-authorization` status
id, the checker's exit code and any Lead size exception passed as
`--size-exception`. A record rebuilt by hand after the fact must not look
scripted: it starts `## Merge record (reconstructed) - <repo>#<n>`, says who
rebuilt it and from which run, and carries
`<!-- merge-record-reconstructed: … -->` instead of the plain
`<!-- merge-record: <repo>#<n>@<sha> -->` marker. The dedupe in the script
looks for the plain marker only, so a reconstruction never suppresses the
real record; it is a repair, never the normal path.

A head that moves after gating aborts with
`merge-pr: head moved from <first-12> to <second-12>; re-run the gate`, in
addition to `gh pr merge --match-head-commit <head>`; the two are belt and
braces, not alternatives. `MERGE_PR_DRY_RUN=1` prints the exact merge command
(`would run: gh pr merge … --match-head-commit <head>`) and exits without
merging, but it still gates.

The script also refuses a PR that carries a blocking label — `state:hold`,
`needs-owner` or `security-block` — before it runs any gate script (#557). The
label set is read from the PR itself, a set that cannot be read is a refusal
rather than a pass, and the message names the label:
`merge-pr: refusing to merge #<n> at <head>: the <label> label is set`. The
wording deliberately avoids the three strings `auto-merge.sh` upgrades to
`--admin` (`is expected`, `base branch policy prohibits`, `add the .--auto.
flag`), so a correct refusal is never mistaken for a branch-policy bypass.

One expected refusal: `scripts/check-verdict.py` does not exist on `main` until
the PR that adds it merges, so running the new script before that merge prints
`merge-pr: cannot read scripts/check-verdict.py at <repo>@main (404); refusing
to gate`. That is correct — not a regression, and not to be worked around with a
path whitelist, which would let any copy of the checker run. After that merge
the file is on `main` and the five digest lines print.

For a `risk:T2`/`risk:T3` PR, the clearance row
(`Security: no blocker at <40-hex>` from a login in `SECURITY_LOGINS`, in a
comment that clears a 400-byte floor and names at least one path from the diff —
a bare sentence is ignored, **#876**) and any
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
