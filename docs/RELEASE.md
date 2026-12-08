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

## Verify before installing

```sh
uv run janus release verify --dist dist --manifest dist/MANIFEST.json \
    --sig dist/MANIFEST.sig --expect-tag v0.2.0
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
`artifacts` list, a `sbom.path` that is not `SBOM.json`, or an artifact path that
escapes `--dist`). `--json` emits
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

A tag release runs `.github/workflows/release.yml` in six ordered jobs, and the
order is the failure containment:

1. **`gate`** — `scripts/release.py --expect-tag "${GITHUB_REF_NAME#v}"` must
   pass, and the same command with the deliberately wrong tag
   `0.0.0-not-a-release` must fail. Nothing is pushed before this job is green,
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
   sha256 of every artifact including the wheel.

Permissions are scoped per job, not inherited: the workflow declares
`contents: read`, `publish-github` is the only job that raises it to
`contents: write`, and no other job asks for write access to anything.

PyPI runs before GHCR on purpose: a failed PyPI upload stops the run before an
image tag can claim the version. The npm tarball is **not** published
automatically (non-goal of JAN-093); it is built, verified, and attached to the
GitHub release, and `npm publish dsh-plugin/…tgz` stays a manual step.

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
   publisher becomes active. No password is added to secrets.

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
   CI has finished green.
2. `JANUS_RELEASE_KEY` exists in the `release` environment (the `sign` job exits
   `2` without it, before anything is uploaded).
3. Push the annotated tag `v<version>` (or dispatch the workflow with
   `--ref v<version>`); the weekly-release job does the dispatch.
4. Watch the six jobs: `gate`, `release`, `sign`, `publish-pypi`,
   `publish-image`, `publish-github`. A red `publish-pypi` means nothing was
   published anywhere; a red `sign` means nothing was signed, so nothing
   publishes.
5. Check the release page: the notes table lists the wheel digest, and
   `docker run --rm ghcr.io/hugoxk/janus:<tag> demo` prints `Janus demo` for the
   amd64 and arm64 manifests.
6. In a clean shell, `pip install janus==<version>` and `janus --version` prints
   the tag's version; install the attached plugin tarball with
   `npm install /path/to/hugoxk-janus-dsh-<version>.tgz`.

### Artifact checks

| Check | Where | Fails when |
| --- | --- | --- |
| tag matches every version file | `gate` job | any of the four files disagrees |
| the wrong tag is refused | `gate` job (dry run) | `release.py` accepts `0.0.0-not-a-release` |
| `tests-ok` is green on the tag commit | `gate` job | the run is missing, not completed, or its conclusion is not `success` |
| manifest and signature verify | `sign` job | one byte changed, or no key |
| wheel installs and prints its version | `release` job, clean `python:3.12-slim` | import or console-script breakage |
| plugin tarball installs | `release` job, clean `node:22-slim` | missing files in the npm tarball |
| both platforms under the GHCR tag | `publish-image` job | one platform missing from the registry manifest |
| the image runs the demo | `publish-image` job | non-zero exit or a changed golden header |
| wheel sha256 in the notes | `publish-github` job | the digest table cannot be generated |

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
