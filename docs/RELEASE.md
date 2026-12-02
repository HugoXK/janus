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
python3 scripts/generate_sbom.py --out dist/SBOM.json
uv run janus release manifest --dist dist --out dist/MANIFEST.json
```

`--root` selects the repository whose version files are read (default `.`):
`pyproject.toml [project].version`, `core/janus/__init__.py __version__`,
`dsh-plugin/package.json` and `dsh-plugin/package-lock.json`. If those four
disagree, or when the shared value is not a semantic version (`X.Y.Z` with an
optional pre-release/build suffix), the command exits `2` and names the problem —
a manifest never records a version the release check would reject. `--tag`
overrides the tag default (`v<version>`); the next slice wires `${GITHUB_REF_NAME}`
from the workflow into that flag, no workflow step passes it yet.

The command fails closed (exit `2`, nothing written) when `--dist` is not a
directory, when it holds no artifacts besides the SBOM, or when `SBOM.json` is
missing.

## Verify before installing

```sh
uv run janus release verify --dist dist --manifest dist/MANIFEST.json --expect-tag v0.1.0
```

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

This slice brings **integrity**, not **authenticity**. The manifest proves that
the bytes in `dist/` are the bytes the manifest was written over; it does not
prove who wrote them, because nothing is signed yet. Signing the manifest
(HMAC over the canonical JSON, `MANIFEST.sig`) is the next slice, together with
wiring `make release` and the release workflow to build and check it. A release
that has not been signed should not be described as a verified supply chain; the
manifest proves the bytes match, not that the manifest itself came from us.
