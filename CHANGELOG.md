# Changelog

## [Unreleased]

### Added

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
