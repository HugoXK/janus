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
    --sig dist/MANIFEST.sig --expect-tag v0.1.0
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
one crafted entry cannot hide the rest of the report. A file that exists but
cannot be read becomes `unreadable: … (<reason>)`, a verdict line rather than a
traceback.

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
`dist/.gitignore`, while the upload step's `files: dist/*` never ships dotfiles, so
declaring one would make a release built by this page fail its own install-side
check. Every other file under `dist/` is an artifact.

## Compatibility matrix

| Component | Supported |
| --- | --- |
| Python | `>=3.11` (`pyproject.toml` `requires-python`) |
| Node | 22 (`setup-node` in `.github/workflows/release.yml`) |
| Contract schema | `SCHEMA_VERSION = 5` (`core/janus/contracts.py`) |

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
