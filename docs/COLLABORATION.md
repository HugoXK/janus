# Team collaboration

Janus is local-first and single-user by default. Team mode adds named callers,
per-caller stores, an approval view, and portable audit evidence **without** a
hosted account, a sync service, or a shared token. The local default keeps
working when every team feature is switched off.

## The workspace

A workspace is a directory with a `workspace.json` marker:

```bash
janus team init --home ~/janus-team --name research
janus team add-caller alice --home ~/janus-team
janus team add-caller bob   --home ~/janus-team
janus team verify --home ~/janus-team
```

`add-caller` creates `callers/<id>/janus.db`, the same layout the MCP tenancy
rule uses. Alice and Bob share the workspace directory, not a token and not a
database:

```text
~/janus-team/
  workspace.json
  callers/
    alice/janus.db
    bob/janus.db
```

`janus team verify` refuses a caller whose resolved store is the shared
`<home>/janus.db`, or two callers that resolve to one file. A caller id is
matched exactly; `Alice` after `alice` is a collision, never a second name for
the same store.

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

## Approval view

The bundled console has a **Team** tab when the API is started with
team tokens and approvals enabled:

```bash
JANUS_MCP_WRITE_APPROVALS=1 janus serve \
  --team-tokens team-tokens.json
```

The browser asks for one caller's bearer token (the existing **Local access**
control), lists the approvals visible to that caller, and offers **Approve** and
**Deny**. The token is kept in the tab, never in the URL. The endpoints are:

| Route | Scope | Meaning |
| --- | --- | --- |
| `GET /api/approvals` | `admin` | Current pending and decided rows; `--as-of` is accepted as `?as_of=` |
| `POST /api/approvals/{id}` | `admin` | `{"decision":"approve"}` or `{"decision":"deny"}` |

A read-only or write-only token gets `403 insufficient_scope`. A server with no
MCP token configured answers `409 approvals_unconfigured` and names the switch
instead of pretending the list is empty. The local single-user CLI path does not
need the page.

## Audit evidence a reviewer can verify offline

The audit trail already records the caller, tool, argument hash, approval id,
and decision. `janus team audit-export` writes a canonical document plus a
digest over the rows:

```bash
janus team audit-export --out audit.json
janus team audit-export --out audit.json \
  --bundle bundle.json --trusted-key alice.pub
```

- `rows` contains exactly `recorded_at`, `caller_id`, `tool`, `argument_hash`,
  `approval_id`, `decision`, `code`, and `detail`.
- `digest` is `sha256:` over the canonical rows, so re-reading the same rows
  reproduces it.
- `--bundle` records the signed request's `request_id`, `requested_by`,
  `as_of`, `payload_hash`, and signer fingerprint beside the rows.
- `--trusted-key` makes the offline signature check part of the command. An
  invalid or expired bundle exits `1` and writes no export.

The export contains no token and no store contents. It is a file the recipient
can inspect without a network call to the sender.

## Share bundles

Share bundles are Ed25519-signed, bound to a request id, a nonce, and an expiry.
Verification is offline against a pinned public key:

```bash
janus share verify bundle.json --request-id <id>
janus share accept bundle.json --request-id <id>
```

`verify` authenticates without consuming. `accept` records the nonce once and
refuses a replay. The bundle carries the signer fingerprint derived from the key
that verified, so a receiver compares it with the value they pinned rather than
trusting a name in the document.

## What this is not

- No hosted identity provider, no account directory, and no OAuth flow.
- No background sync or shared live database. Each caller owns a SQLite store.
- No browser-side signing key. The page decides an approval; the CLI still
  produces and verifies bundles.
- No promise that two installs converge. A bundle is a reviewed artefact, not a
  replication protocol.
