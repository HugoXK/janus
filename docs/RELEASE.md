# Release manifest and install-side verification

A release is two files under `dist/` plus a manifest that says what they are:
`uv build` produces the sdist and the wheel, `scripts/generate_sbom.py` produces
`SBOM.json`, and `janus release manifest` writes `MANIFEST.json` — one
`{path, sha256, bytes}` entry per artifact, the SBOM's own digest, and the
version all four holders agree on. `janus release verify` then re-reads the
directory and fails on a single changed byte.

The manifest is **clock-free**: no `timestamp` is written, paths are sorted, and
keys are sorted on dump. Two runs over the same `dist/` are byte-identical, so a
manifest diff means the artifacts really changed.

## Reproducible builds

`uv.lock` is committed, so every job installs the same resolved set with
`uv sync --locked --extra ...`; a stale lock is a failed build rather than a
silent resolution. The build is pinned to `SOURCE_DATE_EPOCH`, which the build
backend writes into the archive instead of the wall clock:

```sh
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) uv build
```

The CI `build` job builds twice into separate directories and refuses a release
when the digests differ. It is same-environment, not proof across runners: the
lockfile, the Python version and the build backend are inputs, and a change to
any of them is a new build identity. Wheel/sdist are pure Python; the
`dsh-plugin` tarball uses its own committed npm lockfile.

## Build the manifest

```sh
uv build
python3 scripts/generate_sbom.py --output dist/SBOM.json
uv run janus release manifest --dist dist --out dist/MANIFEST.json
```

`--root` selects the repository whose version files are read (default `.`):
`pyproject.toml [project].version`, `core/janus/__init__.py __version__`,
`dsh-plugin/package.json` and `dsh-plugin/package-lock.json`. If those four
disagree, or when the shared value is not a semantic version (`X.Y.Z` with an
optional pre-release/build suffix), the command exits `2` and names the problem —
a manifest never records a version the release check would reject. `--tag`
overrides the tag default (`v<version>`). The release workflow passes
`${GITHUB_REF_NAME#v}` to `--expect-tag` on the verify step, so a tag build cannot
publish a manifest that names a different version.

The command fails closed (exit `2`, nothing written) when `--dist` is not a
directory, when it holds no artifacts besides the SBOM, or when `SBOM.json` is
missing.

## Sign the manifest

```sh
JANUS_RELEASE_KEY=… uv run janus release manifest --dist dist --out dist/MANIFEST.json --sign
```

`--sign` writes `MANIFEST.sig` next to the manifest: an HMAC-SHA256 over the
manifest **file bytes**, with the same envelope fields as the shared signing
module — `{key_id, algorithm: "hmac-sha256", digest}` (`--key-id` defaults to
`default`). Signing the same manifest twice produces byte-identical output, and
the signature contains no clock field.

The key is read only from the environment variable named by `--key-env`
(default `JANUS_RELEASE_KEY`), never from a flag and never written anywhere. When
that variable is absent or empty the command exits `2` with
`JANUS_RELEASE_KEY is not set` and writes neither the manifest nor the signature:
a release without a key is a release that was not signed, and the workflow treats
it as a failed build.

## Sign with an asymmetric key

The HMAC envelope proves that the verifier and the signer share a secret. A
public release should also prove **who** signed it, so the repository ships an
RSASSA-PKCS1-v1_5 / SHA-256 envelope over the same manifest bytes: the private key
stays with the release job, the public key is published, and an installer never
needs a signing secret.

Generate a 3072-bit key once with `openssl genpkey -algorithm RSA`, keep the
private half in a KMS or a mode-`0600` file that is never committed, and publish
the SPKI public half with the release. Sign and verify:

```sh
uv run janus release sign-asym --manifest dist/MANIFEST.json \
  --key release-private.pem --out dist/MANIFEST.sig.rsa

uv run janus release verify --dist dist --manifest dist/MANIFEST.json \
  --sig-asym dist/MANIFEST.sig.rsa --public-key release-public.pem \
  --expect-tag v0.4.0
```

The envelope is `{algorithm: "rsa-sha256", key_id, signature}`: `signature` is
base64 over the RSA signature of the manifest **file bytes**, and `key_id`
defaults to the SHA-256 fingerprint of the SubjectPublicKeyInfo, so a verifier
can name the key without a key directory. The signer accepts PKCS#8 or PKCS#1
PEM/DER and the verifier an SPKI or PKCS#1 public key. A non-RSA key, truncated
DER, an unknown algorithm, or a signature whose length does not match the modulus
is bad input (exit `2`); a well-formed signature that does not match the manifest
is a verdict (`asymmetric signature invalid: …`, exit `1`) and keeps `ok` false
even when every artifact byte still matches. Both signatures can be checked in one
run with `--sig` and `--sig-asym`; `--sig-asym` requires `--public-key`, since a
signature checked against the manifest itself would prove nothing.

**Custody and rotation.** Keep the private key out of build images and CI logs. To
rotate, publish the new public key next to the old one and keep verifying old tags
with their old key; a compromised key is revoked by removing its public key and
re-signing the affected tags, never by editing a signature.

## Verify before installing

```sh
uv run janus release verify --dist dist --manifest dist/MANIFEST.json \
    --sig dist/MANIFEST.sig --expect-tag v0.4.0
```

`--sig` checks the signature against the manifest bytes and reports
`signature invalid: …` when they disagree. That error keeps `ok` false even when
every artifact still matches, so a tree that verifies by bytes cannot be
re-labelled with somebody else's manifest. An unreadable signature, one that is
not JSON, or one whose `algorithm` is not `hmac-sha256` is bad input: exit `2`,
like the other manifest-level defects.

From an installed wheel without the console script, the module form is
`python -m janus release verify ...` (the package ships `core/janus/__main__.py`
for exactly this).

Exit codes: `0` everything matches, `1` at least one byte-level error, `2` bad
input (missing `--dist`, unknown `manifest_version`, unreadable JSON, no
`artifacts` list, a `sbom.path` that is not `SBOM.json`, an artifact path that
escapes `--dist`, or a supplied `--expect-tag` that is not one full semantic
version after an optional leading `v` — empty, bare `v`, whitespace, a double
`v` prefix or a trailing newline). An omitted `--expect-tag` still skips the
tag check; an explicitly empty or malformed value is refused (exit `2`), never
treated as "not asked". `--json` emits
`{"ok", "artifacts", "errors", "input_errors"}` and the same verdict —
`input_errors` is non-empty exactly when the exit code is `2`; the text form is
`ok true|false artifacts <n>` plus one `error: …` line per problem.

A manifest path that is absolute, contains a `..` component, or resolves outside
`--dist` (a symlinked parent counts) is never opened: it is reported as
`unsafe path: … (escapes --dist)` and the remaining entries are still checked, so
one crafted entry cannot hide the rest of the report. A symlink cycle — a link to
itself, a pair of links to each other, or a loop behind a symlinked directory —
is the same bad input: `pathlib` stops raising on some Python versions (3.13+ can
return a path through the cycle), so the verifier also checks the entry with
`stat(2)` and treats `ELOOP` as `unsafe path:` on every supported interpreter. A
link that merely points at a file inside `dist/` is not bad input: it is reported
as `missing:` (a build never declares a symlink), exit `1`. A file that exists
but cannot be read becomes `unreadable: … (<reason>)`, a verdict line rather than
a traceback.

The checks are per file:

| Error | Meaning |
| --- | --- |
| `mismatch: <path> (expected sha256 …, got …)` | the file is present but changed |
| `missing: <path>` | the manifest lists a file that is not in `dist/` |
| `undeclared: <path>` | `dist/` holds a file the manifest does not list |
| `sbom mismatch: SBOM.json …` | the SBOM differs from the digest the manifest recorded |
| `tag mismatch: expected …, manifest has …` | `--expect-tag` disagrees with the manifest |
| `unsafe path: <path> (escapes --dist)` | the manifest names a path outside `dist/`; exit `2` |
| `unreadable: <path> (<reason>)` | the file is present but could not be read |

`MANIFEST.json` and `MANIFEST.sig` are never treated as artifacts of themselves
(top-level names only — a nested `nested/MANIFEST.json` added later is reported as
`undeclared`), symlinks are skipped rather than followed, and hidden files are
ignored. The hidden-file rule matches the workflow: `uv build` leaves a one-byte
`dist/.gitignore`, while the release step lists its assets explicitly
(`dist/python/*.whl`, `dist/python/*.tar.gz`, `dist/*.tgz`, `dist/SBOM.json`,
`dist/MANIFEST.json`, `dist/MANIFEST.sig`) so a dotfile is never shipped, and
declaring one would make a release built by this page fail its own install-side
check. Every other file under `dist/` is an artifact.

## Distribution: GHCR, PyPI and the npm tarball

A tag release runs `.github/workflows/release.yml` in seven jobs, and the
order is the failure containment:

1. **`gate`** — `scripts/release.py --expect-tag "${GITHUB_REF_NAME#v}"` must
   pass, and the same command with the deliberately wrong tag
   `0.0.0-not-a-release` must fail. A supplied `--expect-tag` must be one full
   semantic version after an optional leading `v`; empty, bare `v`, whitespace,
   a double `v` prefix or a trailing newline exits `2` instead of skipping the
   check. Conflicting flag combinations
   (`--bump`/`--write` with `--changelog-section`, `--stage-pypi` or
   `--expect-tag`; `--write` without `--bump`; `--pypi-claims` with another
   mode; `--changelog-section` with `--stage-pypi`; more than one mode at once)
   also exit `2` before any file is touched. The tag's `CHANGELOG.md` must also carry a
   `## [X]` section for the version (`--changelog-section`), so a release page
   cannot publish without its change list. The `--changelog-section` value
   itself must be non-empty and non-whitespace (otherwise it exits `2` naming
   the flag before any file is read), and the section must also be non-empty:
   a heading followed only by blank lines is rejected (`--changelog-section`
   exits `2`), and `scripts/release_notes.py` writes no output for it. Nothing
   is pushed before this job is green,
   so a mismatched tag cannot produce a partial release. The refusing run is a
   dry-run proof kept in the workflow log, not a second release path. The job
   also reads the tag commit's `tests-ok` check run once
   (`merge_gate.py --tests-ok "$GITHUB_SHA"`, the same read the merge gate uses)
   and refuses a run that is missing, not yet completed, or completed with a
   conclusion other than `success`: a tag must not publish while its suite is
   red or queued. A tag push does **not** start `ci.yml` (`.github/workflows/
   ci.yml` runs on `main`, pull requests and dispatch), so the check run is the
   one the commit's `main` run left behind: a tag on a commit tested green on
   `main` finds it, a tag pushed while that `main` run is still queued is
   refused as `pending` and the release is re-dispatched after the run
   finishes, and a tag on a commit that never ran on `main` is `missing` until
   the commit is tested there. The suite is not run a second time here.
2. **`release`** — build the artifacts and the SBOM, install them in clean
   containers (`python:3.12-slim` for the wheel, `node:22-slim` for the plugin
   tarball), stage the wheel and sdist into `dist/python/`, and only then write
   the manifest. The container checks are the install-side promise: the bytes
   that verify are the bytes that install. Staging first is what makes the
   manifest declare the paths the `sign` job will see: `scripts/release.py
   --stage-pypi` *moves* the two distributions, so a manifest built before the
   move names files that no longer exist there and `sign` stops the release on
   two `missing` and two `undeclared` rows. The staged directory holds
   distributions and nothing else, so PyPI can be handed it directly. This job
   holds only `contents: read`, and its checkout sets `persist-credentials:
   false`: the job runs `npm ci` and `uv build`, so a compromised dependency
   there must not find a repository-write token in `.git/config`.
3. **`sign`** — the only job that holds `JANUS_RELEASE_KEY`, and the only one
   that declares `environment: release`. It downloads `dist/`, runs
   `scripts/sign-manifest.py --sign` with the key, and uploads the result as
   the `signed-dist` artifact. That script imports the standard library and
   `janus.release_sign` only, so this job runs **no package manager and no
   third-party dependency code** — only repository files at the tag. The script
   signs the manifest bytes and then runs the install-side check
   (`verify_dist`) over the same `dist/`, so a changed artifact, an undeclared
   file or a wrong tag stops the release before publishing. A missing key exits
   `2` and uploads nothing. Its checkout also sets `persist-credentials: false`.
4. **`publish-pypi`** — publishes the wheel and sdist from `dist/python/` to
   PyPI through **OIDC trusted publishing** (`pypa/gh-action-pypi-publish`,
   `id-token: write`, `environment: pypi`). There is no PyPI password and no
   long-lived upload token in the repository secrets. The action runs
   `twine check` and `twine upload` over every entry in `packages-dir`, which is
   why `dist/` itself — also holding the npm tarball, the SBOM and the
   signed manifest — would fail the upload on the first tag.
5. **`publish-image`** — buildx pushes `ghcr.io/hugoxk/janus:<tag>` for
   `linux/amd64` and `linux/arm64`, then the workflow asserts the registry
   manifest with `docker buildx imagetools inspect` and runs
   `docker run --rm … demo`, checking the first line is `Janus demo`.
6. **`publish-github`** — uploads the wheel, sdist, npm tarball, SBOM and signed
   manifest as release assets and writes the release notes, which record the
   sha256 of every artifact including the wheel and then append the tag's
   `## [X]` CHANGELOG section. After the upload it re-reads the release with
   `gh release view` and fails the job unless the release is not a draft, its
   asset names are exactly the six expected (from `scripts/check_release_assets.py`),
   and its body carries the digest table and the tag's `## [X]` heading. Its
   checkout sets `persist-credentials: false`.
7. **`report-pypi`** — needs `publish-pypi` with `if: always()` (and the tag
   guard), so it runs whether the PyPI upload succeeded, failed or was skipped.
   It writes a `publish-pypi` outcome row (`success`, `failure`, `skipped`) to
   the run summary. It publishes nothing and holds `contents: read`.

Permissions are scoped per job, not inherited: the workflow declares
`contents: read`, `publish-github` is the only job that raises it to
`contents: write`, and no other job asks for write access to anything.

PyPI is a report, not a gate (#990): `publish-image` and `publish-github`
depend on the signed build (`sign` / `publish-image`), not on `publish-pypi`, so
a refused PyPI upload no longer skips the image or the GitHub Release and
`report-pypi` keeps the failure visible in the run summary. The PyPI job itself
is unchanged. The npm tarball is **not** published automatically (non-goal of
JAN-093); it is built, verified, and attached to the GitHub release, and
`npm publish dsh-plugin/…tgz` stays a manual step.

### Human prerequisites (once per repository)

Two switches are outside this repository and must exist before the first tagged
release:

1. **GHCR** — the workflow authenticates with `GITHUB_TOKEN`; the package
   `ghcr.io/hugoxk/janus` grants `write` to the repository through the
   organization's package permissions. If the package is created private, the
   owner sets visibility and the repository's package access explicitly; no
   extra secret is created.
2. **PyPI trusted publishing** — on PyPI, the project `janus` (or the name
   claimed for this repository) is configured with a *pending publisher* for
   GitHub Actions: owner `HugoXK`, repository `janus`, workflow
   `release.yml`, environment `pypi`. After the first successful publish the
   publisher becomes active. No password is added to secrets. The claims the
   workflow presents can be printed without calling GitHub or PyPI:
   `python3 scripts/release.py --pypi-claims v<version>`; the `gate` job prints
   them for every tag run.

The same human needs to create a `pypi` environment and a `release` environment
in the repository settings. Both names are declared by the workflow. A missing
environment does **not** fail closed: GitHub auto-creates it with no protection
rules and no required reviewers, so treat "the job ran" as no evidence that a
human approved anything. The `release` environment is where the signing key's
human gate belongs; creating it, requiring a reviewer and moving
`JANUS_RELEASE_KEY` there is `#487`, and until that lands the key is a
repository-level secret any workflow can read.

### Release checklist

1. The version agrees in `pyproject.toml`, `core/janus/__init__.py`,
   `dsh-plugin/package.json` and `dsh-plugin/package-lock.json` — the `gate` job
   refuses a tag that disagrees with any of them — and `tests-ok` on the tag
   commit is green: the gate reads the check run left by that commit's `main`
   CI and refuses a missing, unfinished or red run, so tag a commit whose `main`
   CI has finished green. The gate also compares the tag commit with `main` and
   refuses `diverged`/`behind`, so a tag on unmerged code cannot release. The
   weekly-release `first` and `tag` jobs run the same checks
   (`release.py --expect-tag v<version>` and `--changelog-section <version>`)
   before tagging, so a release PR with disagreeing version files or a
   missing/empty `## [X]` section fails in seconds and pushes no tag.
2. `JANUS_RELEASE_KEY` exists in the `release` environment (the `sign` job exits
   `2` without it, before anything is uploaded).
3. Push the annotated tag `v<version>` (or dispatch the workflow with
   `--ref v<version>`); the weekly-release job does the dispatch.
4. Watch the seven jobs: `gate`, `release`, `sign`, `publish-pypi`,
   `publish-image`, `publish-github`, `report-pypi`. A red `publish-pypi` is
   reported in the run summary and no longer blocks the image or the GitHub
   Release; a red `sign` means nothing was signed, so nothing publishes.
5. Check the release page: the notes — rendered by `scripts/release_notes.py`
   from `dist/` and `CHANGELOG.md` — list each artifact's digest and the folded
   `## [<version>]` section, and `docker run --rm ghcr.io/hugoxk/janus:<tag> demo`
   prints `Janus demo` for the amd64 and arm64 manifests.
6. In a clean shell, `pip install janus==<version>` and `janus --version` prints
   the tag's version; install the attached plugin tarball with
   `npm install /path/to/hugoxk-janus-dsh-<version>.tgz`.

### Artifact checks

| Check | Where | Fails when |
| --- | --- | --- |
| tag matches every version file | `gate` job | any of the four files disagrees |
| weekly release validates version files and changelog before tagging | weekly-release `first`/`tag` jobs | any of the four version files disagrees, or the `## [X]` section is missing/empty |
| the wrong tag is refused | `gate` job (dry run) | `release.py` accepts `0.0.0-not-a-release` |
| `tests-ok` is green on the tag commit | `gate` job | the run is missing, not completed, or its conclusion is not `success` |
| the tag commit is reachable from `main` | `gate` job | `compare` with `main` reports `diverged`/`behind`, or the API call fails |
| manifest and signature verify | `sign` job | one byte changed, or no key |
| wheel installs and prints its version | `release` job, clean `python:3.12-slim` | import or console-script breakage |
| plugin tarball installs | `release` job, clean `node:22-slim` | missing files in the npm tarball |
| both platforms under the GHCR tag | `publish-image` job | one platform missing from the registry manifest |
| the image runs the demo | `publish-image` job | non-zero exit or a changed golden header |
| wheel sha256 in the notes | `publish-github` job | the digest table cannot be generated |
| release notes rendered deterministically | `publish-github` job (`scripts/release_notes.py`) | `dist/` or the changelog section is missing, or two runs differ |
| release assets and notes re-read after upload | `publish-github` job (`scripts/check_release_assets.py`) | fails when draft or `published_at` is missing/empty, the asset set differs, the digest table header/rows are missing, a row is unexpected/wrong/duplicated, or the `## [X]` heading is not at line start |
| uploaded release assets match `MANIFEST.json` sha256 and byte counts | `publish-github` job (`scripts/verify_release_upload.py`) | a manifest entry is malformed (digest not 64 lowercase hex, or path not a root-level name / `python/<wheel\|sdist>`; exit `2`), the manifest top level is malformed (`manifest_version` not `1`, bad `sbom.path`/64-hex `sbom.sha256`, or `versions.tag` not a `vX.Y.Z` tag; exit `2` naming the field), an entry or `SBOM.json` digest does not match the manifest (`sbom mismatch: SBOM.json`), a manifest entry is missing, a sha256 or byte count differs, or the release carries an unexpected extra asset |

### Check a published release's assets

A published release should carry the six assets listed above for its tag. Read
the release JSON from the API and pipe it to the offline checker:

```sh
gh api repos/HugoXK/janus/releases/tags/<tag> | python3 scripts/check_release_assets.py
```

The script reads the payload from stdin (or `--file PATH`) and takes the tag
from the payload's `tag_name` (or `--tag vX.Y.Z`); it never calls the network.
It prints `::error::missing: <name>` and `::error::unexpected: <name>` for every
mismatch and `::error::<reason>` for a draft or unpublished release and for
body/digest problems, so GitHub Actions shows each problem as an error
annotation. `--json` prints the same
verdict as `{"ok", "tag", "missing", "unexpected", "errors"}`. Exit codes: `0`
when the release is published and its asset name set matches exactly, `1` when
it is a draft or unpublished or any asset is missing or unexpected, and `2`
when the payload is unreadable, invalid JSON, has no `assets` list, or the tag
is invalid.

### Regenerate the release notes

`publish-github` renders `release-notes.md` with the stdlib-only, offline script
`scripts/release_notes.py`:

```sh
python3 scripts/release_notes.py --dist dist --tag v<version> \
  --changelog CHANGELOG.md --out release-notes.md
```

The script emits the `## Janus <tag>` header, the image line naming
`linux/amd64` and `linux/arm64`, a `| artifact | sha256 |` table for every
regular non-dotfile directly under `dist/` and `dist/python/` sorted by
basename, and the tag version's `## [<version>]` section parsed by the same
code as `scripts/release.py --changelog-section`. It writes to stdout when
`--out` is omitted, is byte-identical for the same inputs, and exits `2` with a
clear message (writing no output file) when `dist/`, the changelog, or the
version section is missing or unreadable, or when that section is empty.

`--assets-dir DIR` is the alternative to `--dist` for an already-published tag:
it reads a flat directory as produced by `gh release download <tag>`, validates
the file set against `expected_assets(tag)` from
`scripts/check_release_assets.py` (missing, unexpected, symlink or non-regular
entries exit `2` naming the asset), and verifies every manifest-listed asset's
sha256 and byte count against the downloaded `MANIFEST.json` before rendering.
`MANIFEST.json`/`MANIFEST.sig` follow the self-verified rules of
`scripts/verify_release_upload.py` (not listed in their own manifest; naming
either is malformed; both stay required expected assets). Both readers check
the manifest's top level before comparing assets: `manifest_version` must be
`1`, `sbom.path` must be `SBOM.json` with a 64-character lowercase hex
`sbom.sha256`, and `versions.tag` must be a `vX.Y.Z` tag; a missing or
malformed field exits `2` naming the field. `--assets-dir` also refuses a
manifest whose `versions.tag` disagrees with `--tag`, and verifies the
recorded `sbom.sha256` against the downloaded `SBOM.json` bytes (`sbom
mismatch: SBOM.json`). A malformed manifest
or a truncated, swapped, missing or extra asset exits `2` naming the asset,
then the wheel and sdist are staged by suffix under `dist/python/` and the
other four at the root of a temporary tree, and rendered through the same
renderer. The two inputs are mutually exclusive and
produce byte-identical output for the same bytes. The script is stdlib-only and
never calls the network; both inputs keep the atomic `--out` write and write no
output on error.

To rebuild the notes for an already-published tag (for example after a skipped
or failed `publish-github` job left GitHub's auto-generated "What's Changed"
body), check out the tag for `CHANGELOG.md`, download its six assets, verify the
downloaded bytes before rendering, and render with no manual `dist/` staging
(`gh release download` and `gh release edit` are the only network calls; the
scripts themselves never call the network):

```sh
gh release download <tag> --dir downloaded-assets
python3 scripts/verify_release_upload.py --dist downloaded-assets --assets downloaded-assets
python3 scripts/release_notes.py --assets-dir downloaded-assets --tag <tag> \
  --changelog CHANGELOG.md --out release-notes.md
gh release edit <tag> --notes-file release-notes.md
```

The `verify_release_upload.py` step uses the downloaded `MANIFEST.json` as the
offline reference and checks each manifest-listed asset's sha256 and byte count
and the six-asset set (passing the downloaded directory as both `--dist` and
`--assets`; its signature is not re-checked here). A truncated, swapped,
missing or extra asset exits non-zero naming the asset, and `--assets-dir`
repeats the same byte verification before writing the notes, so
`gh release edit` never runs with a wrong digest table.

## When a publish job fails

`publish-pypi` needs `sign`, `publish-image` needs `sign`, and `publish-github`
needs `publish-image`. A red `publish-pypi` therefore does not skip the image or
the GitHub Release; `report-pypi` (`needs: publish-pypi`, `if: always()`) writes
the failed `publish-pypi` outcome to the run summary. A red `gate`, `release` or
`sign` still stops everything that follows.

The PyPI upload uses OIDC trusted publishing. The publisher entry on PyPI is
configured from the stable fields owner `HugoXK`, repository `janus`, workflow
`release.yml` and environment `pypi`; GitHub derives these claims:

- `repository`: `HugoXK/janus`
- `workflow_ref`: `HugoXK/janus/.github/workflows/release.yml@refs/tags/<tag>`
- `environment`: `pypi`

The derived `sub` claim also includes the numeric owner and repository IDs; for
the v0.3.0 run it was
`repo:HugoXK@87640074/janus@1469610901:environment:pypi`.

The `gate` job prints these claims for every tag run with
`python3 scripts/release.py --pypi-claims --tag "${GITHUB_REF_NAME}"`; locally,
`python3 scripts/release.py --pypi-claims v<version>` prints the same values.

`invalid-publisher` means the publisher entry on PyPI does not match those
claims. That is a PyPI-side project setting only the Owner can change; no
repository change creates the publisher.

To see which jobs failed and which were skipped, read the run's job records:

```sh
gh run view <run-id> --json jobs
```

For an immutable tag, the supported recovery is to re-run the failed jobs of the
same tag run:

```sh
gh run rerun <run-id> --failed
```

Never move, delete or re-tag `v0.3.0` to retry a publish: the tag and its commit
are release evidence. If `publish-github` was skipped or failed and the release
body carries neither the digest table nor the changelog section, rebuild the
notes offline from the tag's downloaded assets: `gh release download <tag> --dir
downloaded-assets`, verify the downloaded bytes with `python3
scripts/verify_release_upload.py --dist downloaded-assets --assets
downloaded-assets`, then `python3 scripts/release_notes.py --assets-dir
downloaded-assets --tag <tag> --changelog CHANGELOG.md --out release-notes.md`
(the scripts never call the network), and apply them with
`gh release edit <tag> --notes-file <file>` (see "Regenerate the release
notes"). After the re-run, verify the release, the image and the PyPI version:

```sh
gh api repos/HugoXK/janus/releases/tags/<tag>
gh release view <tag>
docker buildx imagetools inspect ghcr.io/hugoxk/janus:<tag>
curl -fsS https://pypi.org/pypi/janus/json
```

The last command must list the tag's version under `releases` (and report it in
`info.version` once it is the latest release).

## Compatibility matrix

| Component | Supported |
| --- | --- |
| Python | `>=3.11` (`pyproject.toml` `requires-python`) |
| Node | 22 (`setup-node` in `.github/workflows/release.yml`) |
| Contract schema | `SCHEMA_VERSION = 6` (`core/janus/contracts.py`) |

## Limitations

This is **integrity with a shared secret**, not **authenticity**. The manifest
proves that the bytes in `dist/` are the bytes the manifest was written over, and
`MANIFEST.sig` proves that whoever signed it held the same HMAC key. That is
**not a public-key signature**: it cannot prove *who* signed, it cannot be
checked without the same secret, and it does not protect against the publisher
itself. A party that obtains `JANUS_RELEASE_KEY` can forge a release that
verifies, which is why the key lives only in the release environment and is never
committed, printed or shared in a chat. A release that has not been signed should
not be described as a verified supply chain; the manifest proves the bytes match,
not that the manifest itself came from us.
