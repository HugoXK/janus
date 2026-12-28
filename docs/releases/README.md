# Releases

One release a week: **Friday 20:00 Asia/Shanghai (12:00 UTC)**, with a 13:00Z
catch-up delivery. The cadence is the same rule as Fledge's ADR 0030.

The next version is allocated from the highest tag that carries a **GitHub
Release**. A tag whose publish failed still exists, so it still consumes its
number: the planner refuses to advance past it (`unreleased-tag`) until either
the release is published or the tag is recorded in `abandoned.json` here. That
keeps the release feed from silently skipping a version. For a failed publish
job, see [When a publish job fails](../RELEASE.md#when-a-publish-job-fails).

`abandoned.json` holds tags that will never be published, with the evidence:

```json
{"abandoned": [{"tag": "v0.1.1", "commit": "<40-hex>", "reason": "why"}]}
```

The planner reports the abandoned tags it carries past as `supersedes`, and the
mechanical release pull request names them. A version that ships after an
abandoned tag is therefore a recorded decision, not a gap.

The first release of a UTC week bumps the minor; a later release in the same
week bumps the patch. A pre-release tag (`v0.2.0-alpha.1`) publishes its core
version (`0.2.0`) and consumes nothing.

The slot is filled at most once. The 13:00Z catch-up (and any manual dispatch
after the slot) refuses with `slot-shipped` when the newest tag was created at
or after the Friday 12:00Z boundary, so a late run cannot ship a second release
in the same week.

`scripts/release.py --bump X --write` updates the version files and the editable
root package entry in `uv.lock`, so `uv sync --locked` jobs do not fail on a
stale lock after a version bump. Any bullets accumulated under `[Unreleased]` in
`CHANGELOG.md` move verbatim into the new `## [X]` section (keeping subsections
such as `### Added`), leaving `[Unreleased]` empty; the tag gate requires that
section and the GitHub release body appends it after the artifact digest table.

`scripts/release.py --bump` only moves forward: it refuses a target that is equal
to or lower than the current version (SemVer precedence, build metadata ignored)
and refuses a tree whose four version files disagree. Its preflight validates
the current files, the target and the editable-root `uv.lock` entry before
writing anything, so a mismatched tree or a malformed lock leaves every file
byte-identical. Contradictory flag combinations (for example `--write` without
`--bump`, `--bump` with `--changelog-section`, `--stage-pypi` or
`--expect-tag`, or `--pypi-claims` with another mode) exit `2` before touching
any file; a supplied `--expect-tag` that is empty or bare `v` is also exit `2`.

`--write` is also transactional after preflight: it snapshots every target before
the first write, and if a write or the post-write version-agreement check fails it
restores all of them byte-for-byte (removing a `CHANGELOG.md` it created) and exits
1 with the original error.

At the start of a release or review pass, check that no scheduled workflow has
been left disabled in the Actions UI:

```sh
gh api repos/HugoXK/janus/actions/workflows | python3 scripts/check_workflow_health.py
```

The script is offline: it reads the API JSON from stdin (or a file path
argument) and exits `0` when no scheduled workflow is disabled, `1` when at
least one scheduled workflow is `disabled_manually` (naming each `name` and
`path`), and `2` on unreadable or invalid JSON or a payload without a
`workflows` list.
