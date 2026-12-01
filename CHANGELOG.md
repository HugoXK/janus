# Changelog

## [Unreleased]

### Added

- BeliefBench dev/holdout splits: packs carry a required `version` and an
  optional `split`, a `split: "holdout"` pack loads only with `--allow-holdout`
  after its bytes match `HOLDOUT.sha256`, and a question present in both packs is
  reported as the fifth contamination condition `holdout-overlap`. The manifest
  records `pack_id`, `pack_version`, `split` and `holdout_digest_verified`, so a
  score names the questions it was measured on (#136).
- DSH panel renderers: a pure `renderPanel(descriptor, payload)` in
  `dsh-plugin/src/panel-render.ts` gives the market, sector and stock panels one
  explicit state each — `ok` (with a distinct empty case), `not_materialized`
  naming `janus://<panel>`, and `error` with the reason — plus a fixture demo
  (`npm run render:fixtures`) that renders all three from committed fixtures with
  no network and no store (#20).
- Quantile forecasts read back end to end: `janus forecast list` prints the
  stored interval, and `janus forecast coverage` scores it against settled
  price returns with a Wilson interval and an explicit verdict (#37).
- A no-build web console in `core/janus/web/`, served at `/` by `janus serve`:
  one ledger read at one `as of` instant, with the watchlist, memory page and
  foresight page sharing that instant. Static assets are served before the
  bearer gate, the page sends a strict same-origin CSP, and unknown
  `/assets/*` paths answer 404 instead of the page (#54).

## [0.1.0]

Initial local-first research agent scaffold: bitemporal memory, analysis,
forecast ledger, calibration, review, personas, MCP/CLI, BeliefBench, and the
DSH descriptors.
