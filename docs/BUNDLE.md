# Reproducible research bundles

A research bundle is one directory that carries everything needed to say what
was computed and check that none of it changed: a verified as-of snapshot, the
model artifact, the forecast records, the report, the reproduction commands, and
a manifest that hashes every byte.

```sh
janus bundle create --out runs/2026-01-03 \
  --snapshot runs/snap-2026-01-03 \
  --as-of 2026-01-03T00:00:00+00:00 \
  --code-version "$(git rev-parse HEAD)" \
  --model models/logit-2026-01-03.json \
  --report reports/acme-2026-01-03.json \
  --forecasts reports/acme-forecasts.json \
  --command "janus review report ACME --as-of 2026-01-03T00:00:00+00:00"
janus bundle verify runs/2026-01-03
```

The manifest is canonical JSON and the bundle id is the SHA-256 of the manifest
without its own `bundle_id` field. Two bundles built from the same inputs have
the same id and the same per-file hashes.

## Layout

```
runs/2026-01-03/
  manifest.json
  snapshot/              # archived snapshot, incl. its own manifest.json
  models/<artifact_id>.json
  report.json
  forecasts.json
```

## Inputs

| Input | Requirement |
| --- | --- |
| `--snapshot` | an archive that passes `janus archive verify`, with `as_of` equal to the bundle `as_of` |
| `--model` | JSON object with a safe `artifact_id`; an optional `created_at` must not be after `as_of` |
| `--report` | valid JSON object or list |
| `--forecasts` | non-empty JSON list of objects with a unique `id`, an `as_of` at or before the bundle cut, and an optional probability in `[0, 1]` |
| `--code-version` | non-empty string; the commit or tag that ran the code |
| `--command` | repeatable; each command is recorded in the manifest |

A snapshot whose `as_of` differs from the bundle's is refused: mixing a stale
snapshot with a newer report would produce a bundle whose numbers cannot belong
to one point in time. A forecast stamped after the cut is refused for the same
reason. A missing report, model, or snapshot file is an error, not an empty
value.

The output directory must be empty or absent. The builder validates every input
before writing, so a bad forecast does not leave a half-created bundle, and it
never overwrites an existing run.

## Verification

`janus bundle verify <dir>` checks:

- every manifest path is relative and stays inside the bundle;
- every listed file exists, is a regular file, matches its SHA-256, and matches
  its byte size;
- the manifest carries one entry for each of the `snapshot`, `model`, `report`,
  and `forecasts` roles;
- every embedded snapshot member exists and is a regular file, the snapshot
  still passes `janus archive verify`, and its `snapshot_hash` matches the value
  recorded in the bundle manifest;
- `report.json` and `forecasts.json` still parse;
- the recomputed bundle id matches.

Any failure exits 1 and names the file or check. `--json` emits
`{"ok","errors","bundle_id","files"}`.

## What "reproduce" means here

Verification proves byte-level identity: the report and forecasts in the bundle
are the ones that were signed. It does **not** re-fit the model, so it cannot
prove a new fit would produce the same numbers. That is why the manifest records
the code version and the reproduction commands: a reviewer re-runs them at the
recorded `as_of` and compares against the hashes. A bundle is a research
artifact, not investment advice and not an execution path.
