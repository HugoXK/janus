# Troubleshooting

Every entry has three fields: what a reader sees, the string that names it, and
the one command that gets past it. The guard `tests/test_troubleshooting_codes.py`
refuses an entry whose `Emitted:` string no longer exists under `core/janus/**`
or `scripts/**`, or whose `Fix:` names a command that is not registered, so a
stale entry turns the suite red instead of sending a reader after a message the
code stopped emitting.

## A caller's MCP token is rejected

**Symptom:** An MCP tool call comes back unauthorized even though the client sends a token.
**Emitted:** `unknown caller token`
**Fix:** `janus team add-caller alice --home ~/.janus`

## The configured store backend cannot be opened

**Symptom:** A command exits 2 the moment it opens the store, before it reads anything.
**Emitted:** `unsupported store backend`
**Fix:** `janus config show`

## The store was written by an older build

**Symptom:** A command refuses to run against an existing database after an upgrade.
**Emitted:** `store schema version`
**Fix:** `janus migrate`

## A market code is not known

**Symptom:** A calendar or session query is refused, listing the codes that do resolve.
**Emitted:** `unknown MIC`
**Fix:** `janus calendar sessions --from 2026-01-05 --to 2026-01-05`

## A persona promotion has too little held-out evidence

**Symptom:** `persona evolve` refuses to promote a candidate even though training fitness improved.
**Emitted:** `holdout_too_small`
**Fix:** `janus persona evolve --as-of 2026-01-01`

## An audit checkpoint asks for a signing key that is not set

**Symptom:** `audit checkpoint` refuses to write an anchor without a key path.
**Emitted:** `JANUS_AUDIT_KEY`
**Fix:** `janus audit checkpoint --key audit.pem --out checkpoint.json`

## The configured timezone does not exist

**Symptom:** Every command that renders a local time fails at start-up.
**Emitted:** `unknown timezone`
**Fix:** `janus config doctor`

## A DSN names no registered backend

**Symptom:** Configuration is refused because the configured `JANUS_DSN` names no backend this build supports.
**Emitted:** `has no backend`
**Fix:** `janus config show`
