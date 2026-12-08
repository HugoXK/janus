# Scenario packs and the public leaderboard

BeliefBench scores probabilities on a fixed scenario pack. A pack is
reproducible only when its version, split, content hash, provenance and the run
manifest travel together. A **pack registry** is the small file that names those
records, and `janus eval packs` verifies them and builds the leaderboard from
the manifests rather than from hand-edited numbers.

## Registry format

```json
{
  "schema_version": 1,
  "packs": [
    {
      "id": "beliefbench-core-v1",
      "version": "1.0.0",
      "kind": "synthetic",
      "pack": "../../core/janus/eval/packs/beliefbench_core.json",
      "manifest": "manifests/beliefbench-core-v1.json",
      "licence": "in-repo authored; no third-party text"
    }
  ]
}
```

- `kind` is `synthetic`, `real` or `holdout`. A holdout entry loads only with
  the holdout exemption; a real entry is the operator-supplied path and is the
  only kind that may carry non-`in-repo` provenance. The verifier never fetches
  a pack and never redistributes one.
- `pack` and `manifest` are resolved relative to the registry file. A null
  `manifest` is allowed for a pack that is listed but not yet publishable; it is
  reported as `manifest_missing` and excluded from scoring, never scored as
  zero.
- `(id, version)` is unique. The file is a set, not a log.

The committed example is `docs/packs/registry.json`. It lists the synthetic dev
pack and the private holdout pack. Neither has a committed run manifest, so
`janus eval packs verify` reports `manifest_missing` for both; that is a visible
state, not a green score.

## Verify

```sh
janus eval packs verify --registry docs/packs/registry.json --json
janus eval packs verify --registry docs/packs/registry.json --require-manifest
```

`verify` loads each pack under its kind, checks that the registry id/version
match the pack, checks that a holdout entry is actually `split: holdout`, and —
when a manifest is named — checks `pack_sha256`, the scenario count and the
manifest schema. A refused entry is reported by registry identity and exits 1,
so one bad pack does not hide the rest.

The `--require-manifest` gate exits 3 when a listed pack has no manifest. That
is the publication gate: a run without its record is not publishable.

## Leaderboard

```sh
janus eval packs leaderboard \
  --registry docs/packs/registry.json \
  --out docs/leaderboards/packs.md
```

The artefact has one summary table and then one section per pack, grouped by
kind. Synthetic, real-data and holdout packs are never combined into one
ranking: a score measured on one kind is not comparable with another. Every
scored row names the pack, version, scenario count, licence, pack hash and the
manifest that makes the run reproducible. An excluded pack is named with its
reason.

The output is a pure function of the registry and the named manifests. It reads
no clock and has no network path, so regenerating it over the same inputs
produces the same bytes.

## Submitting a pack

1. Build the pack JSON with `pack_id`, `version`, `split`, `provenance` and the
   scenario list. A real-data pack is operator-supplied; do not commit licensed
   rows.
2. Run the arm and write its manifest:

   ```sh
   janus eval beliefbench --pack path/to/pack.json --manifest path/to/run.json
   ```

3. Add an entry to the registry with the pack, the manifest and the licence
   posture.
4. Run `janus eval packs verify --require-manifest` and
   `janus eval packs leaderboard --out ...` from a clean checkout.
5. Open a PR with the pack, the manifest and the generated leaderboard. A pack
   that fails verification is not merged.

Retiring a pack means removing its registry entry, not editing its published
score. A new version is a new `(id, version)` pair, so old results stay
readable.
