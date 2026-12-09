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

## What this is not

- No hosted identity provider, no account directory, and no OAuth flow.
- No background sync or shared live database. Each caller owns a SQLite store.
- No shared token and no browser-side key: each caller presents its own token
  from its own environment.
- No promise that two installs converge. A store is a local file, not a
  replication protocol.
