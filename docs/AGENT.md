# Bounded research plans

Janus deliberately has no autonomous trading agent. What it does have is a
reviewable contract for a *read-only* research agent: a plan names every MCP
tool call, its point-in-time cut and the reason for it, and an operator can
approve that exact plan with an Ed25519 key. Nothing in this path executes a
tool, reads a store or calls a network.

The aim is narrow and useful: a reviewer can say in advance what an agent is
allowed to do, and a later reader can prove that the recorded plan is the one
that was approved. It does not claim that an answer built from the plan is
true.

## Plan document

```json
{
  "version": "research-plan-v1",
  "objective": "Check whether ACME margins were guided higher in Q2.",
  "as_of": "2026-06-01T00:00:00+00:00",
  "created_at": "2026-05-31T00:00:00+00:00",
  "max_steps": 4,
  "steps": [
    {
      "step": 1,
      "tool": "janus_as_of_query",
      "as_of": "2026-06-01T00:00:00+00:00",
      "arguments": {"entity_id": "ACME"},
      "why": "Read the cut record before looking at any narrative."
    },
    {
      "step": 2,
      "tool": "janus_source_spans",
      "as_of": "2026-05-31T00:00:00+00:00",
      "arguments": {"observation_id": "obs-42"},
      "why": "Open the exact span the guidance claim depends on."
    }
  ]
}
```

Rules enforced by `janus agent plan verify`:

- `version` is `research-plan-v1`; unknown fields are refused rather than
  ignored, so a typo cannot silently disable a check.
- Every `tool` must be in the MCP registry and have scope `read`. Write tools
  (`janus_thesis_create`, `janus_forecast_settle`, ...) and admin tools
  (`janus_mcp_approval_list`, ...) are refused by name.
- `step` ids are positive, strictly increasing and at most `max_steps`, which
  is itself at most 100. A plan with more steps than its budget is invalid.
- `as_of` and `created_at` must be timezone-aware. No step may be cut after the
  plan's `as_of`, and `created_at` may not be after it either.
- `why` is required on every step and on the objective. A plan without a stated
  reason is not reviewable.
- Argument keys that conventionally mean "write here" or "use this credential"
  are refused at any nesting depth: `out`, `out_path`, `dest`, `save`, `write`,
  `identity`, `key`, `secret`, `token`, `password`, `api_key` and their
  `_`-suffixed forms.
- Each step carries a canonical `argument_hash`; the whole document carries a
  `plan_hash` over every field but itself. Editing an objective invalidates the
  declared hash.

## Verify, replay and approve

```sh
janus agent plan verify --plan plan.json
janus agent plan replay --plan plan.json --json
janus agent plan approve --plan plan.json \
  --identity ~/.janus/identity/ed25519.pem --out plan.approval.json \
  --approved-at 2026-06-01T12:00:00+00:00
janus agent plan verify --plan plan.json --approval plan.approval.json \
  --public-key <fingerprint>=<base64-public-key>
```

`verify` exits `0` for a valid plan, `1` when the plan breaks the read-only
contract (a write tool, an unsafe argument, a future cut, a bad hash) and `2`
for unreadable or malformed JSON and bad options. `replay` prints the canonical
ordered calls and their argument hashes; it is data for an executor, not an
execution.

`approve` signs the plan hash with an existing Ed25519 identity. It never
creates a key: a mistyped `--identity` is an error, not a new signer. The
approval file is created exclusively, so a second approval cannot silently
replace the first. The envelope carries:

```json
{
  "version": "plan-approval-v1",
  "algorithm": "ed25519",
  "plan_hash": "…",
  "approved_at": "2026-06-01T12:00:00+00:00",
  "signer": {"public_key": "…", "fingerprint": "…"},
  "signature": "…"
}
```

Verification checks the signature against the trusted fingerprint before any
other approval claim, so an approval for another plan is `plan_approval_mismatch`
and an untrusted signer is `plan_unknown_signer`. `--now` additionally refuses
an approval dated after the verification instant.

## Boundaries

- A plan is not an execution engine, a scheduler or an LLM. It records the
  contract; running it is the caller's job.
- A plan cannot widen a licence posture, mint an approval for a write tool or
  bypass the MCP server's own scope checks. Those checks remain authoritative.
- A signature proves who approved which bytes. It does not prove the plan is
  wise, the arguments are sufficient, or the eventual answer is true.
- Plans are research metadata, not investment advice.
