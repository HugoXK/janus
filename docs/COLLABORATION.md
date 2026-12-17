# Team collaboration

Janus is local-first and single-user by default. Team mode adds named callers
with per-caller stores **without** a hosted account, a sync service, or a shared
token. The local default keeps working when every team feature is switched
off.

## The workspace

A workspace is a directory with a `workspace.json` marker:

```bash
janus team init --home ~/janus-team --name research
janus team add-caller alice --home ~/janus-team
janus team add-caller bob   --home ~/janus-team
janus team verify --home ~/janus-team
```

`add-caller` registers `callers/<id>/` with a `caller.json`, the same layout the
MCP tenancy rule uses; it names the store path but creates no database. The
`janus.db` appears when the MCP wiring first opens that caller's store. Alice
and Bob share the workspace directory, not a token and not a database:

```text
~/janus-team/
  workspace.json
  callers/
    alice/caller.json      # janus.db appears when the store is opened
    bob/caller.json
```

`janus team verify` refuses a caller whose store is the shared
`<home>/janus.db`, or two callers whose stores are one file. Identity is the
file, not its name: existing stores are compared by device/inode, so a hardlink
is caught as well as a symlink. A caller id is matched exactly; `Alice` after
`alice` is a collision, never a second name for the same store. Owner-only
permissions (`0700` on a directory, `0600` on a file) are applied only when
`init` creates them; a workspace directory that already existed keeps the mode
the operator gave it.

There is no account database. Tokens stay in the operator's environment:

```bash
export JANUS_MCP_TOKENS='{"callers":[
  {"id":"alice","token":"<32+ characters>","scopes":["read","write"]},
  {"id":"bob","token":"<32+ characters>","scopes":["read","admin"]}
]}'
export JANUS_MCP_ISOLATION=1
```

Each call still presents its own `JANUS_MCP_TOKEN`; the registry maps the token
to the caller and the caller to its store. Keep the tokens out of shell history
and out of the repository.

## Writes need a second person

A write tool does not run on its first call. It records a pending approval bound
to the caller, the tool, the canonical argument hash, and an expiry. An `admin`
caller approves or denies it:

```bash
janus mcp approvals
janus mcp approve apv-...
janus mcp deny apv-...
```

The default is separation of duties: the caller that requested the write cannot
be the caller that approves it. `JANUS_MCP_REQUIRE_SEPARATE_APPROVER=0` is the
documented downgrade and logs that it is in effect; leave it unset otherwise.
Writes stay disabled unless `JANUS_MCP_WRITE_APPROVALS=1`.

## One place to see and decide every caller's pending writes

`janus mcp approvals` sees only the store the current token points at. In a
shared workspace the pending requests are spread across every caller's store,
so the workspace view reads all of them and writes decisions back where they
belong:

```bash
janus team approvals --home ~/team
janus team approvals --home ~/team --as-of 2026-02-02T12:00:00+00:00 --json
janus team decide apv-... --approve --by bob --home ~/team
```

The list is read-only (`mode=ro`): it never creates a caller's database and
never migrates one; a caller with no store is named `store_missing` on stderr
instead of being silently skipped, and a file that cannot be read as a Janus
store is named `store_unreadable`. Each row carries exactly `id`,
`caller_id`, `tool`, `argument_hash`, `expires_at`, and `store` (a path inside
the workspace, not an absolute one). `--as-of` reads an approval whose decision
came later as still `pending`, the same truncation `janus mcp approvals` uses.

`decide` writes the decision into the store that owns the approval and appends
an audit row there whose `detail` reads `decided by <caller>`. Deciding your own
request exits 2 with `self_approval_refused` and leaves the row pending;
`--allow-self-approval` is the documented downgrade and records
`self_approval_override` in the audit detail, so the exception is visible in the
trail rather than inferred.

## One export for every caller's audit trail

Each caller owns a store, so "who approved what" is spread across files. The
export projects every `mcp_audit` row into one document without writing to any
of them:

```bash
janus team audit export --home ~/team --out audit.json
janus team audit export --home ~/team --as-of 2026-02-02T12:00:00+00:00 --out then.json
```

Rows carry `caller_id`, `tool`, `argument_hash`, `approval_id`, `decision`,
`recorded_at`, `store`, and `seq`, ordered by caller, then instant, then sequence,
so two exports of the same home are byte-identical and can be diffed. `store` is
the path inside the workspace (`callers/alice/janus.db`), never an absolute path,
so sharing an export does not publish the operator's filesystem layout.

The manifest is honest about its own limits. `incomplete` is true when any store
reports pruned rows, when any caller's store or `mcp_audit` table is absent, or
when a caller's store cannot be read or reached — a trail that is not on disk is
not a shorter trail, and neither is one that is on disk but unreadable.
`missing_stores` counts the absent ones, each named `no_audit_table`;
`unreadable_stores` counts the ones named `store_unreadable` (a permission
refusal, a store whose parent directory the process cannot reach, or a file that
is not a SQLite database); and `pruned_total` sums the pruned rows. An
unreadable caller contributes zero rows, so a healthy caller's rows are byte-identical to an
all-readable run. `pruned_total` is the store's current counter, not a value
reconstructed at `--as-of`, so an as-of export can over-report pruning but never
under-report it; that direction is the safe one and the manifest says so rather
than implying precision it does not have. The command prints
`incomplete: pruned=<n> missing=<n> unreadable=<n>` when the export is
incomplete. The read path is `mode=ro` and never calls `open_store`, so it cannot
create a database, migrate a schema, or remove an audit row.

The handling rules for the exported artifact are in
[the threat model](SECURITY-THREAT-MODEL.md#surface-sharing-and-approvals).

## What this is not

- No hosted identity provider, no account directory, and no OAuth flow.
- No background sync or shared live database. Each caller owns a SQLite store.
- No shared token and no browser-side key: each caller presents its own token
  from its own environment.
- No promise that two installs converge. A store is a local file, not a
  replication protocol.
