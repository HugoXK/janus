# Agent and contributor rules

Repository-level rules that every agent session and contributor reads before
acting. `CONTRIBUTING.md` covers the code and review workflow; this file covers
the records that workflow rests on.

## Issue-review attestation (issue gate)

Issues are admitted by an `Issue-review: PASS` comment. Nothing machine-checks
an issue body any more: `#194` removed the comment-triggered check run because
it attached to the default-branch head. The record is therefore what a human
re-reads and compares, and it has to be complete enough to be recomputed
without asking the author.

### Required field block

Every `Issue-review: PASS at issue #<N>` comment carries these fields in the
comment body:

```
algorithm: sha256
sha256: <full 64-hex over the raw .body bytes>
bytes: <n>  characters: <n>  updated_at: <UTC timestamp>
read_at: <UTC timestamp>
command: gh api repos/<owner>/<repo>/issues/<N> | jq -j .body | sha256sum
not-this: gh api repos/<owner>/<repo>/issues/<N> --jq .body | sha256sum
```

- The full 64-hex digest is the primary value. A 12-character prefix is
  explicitly insufficient.
- `bytes` and `characters` are different numbers. Never label one as the other,
  and never state one of them only.
- `not-this:` is not decoration. `--jq .body` appends a trailing newline, so it
  produces a different digest and a different byte count; a command that is
  merely "close" produces a number that cannot be reproduced.

### Re-read before acting

Whoever acts on a PASS — triage, moving a card to `state:ready`, cutting a
branch, merging — re-reads the live body and compares the full digest first.
**Acting on a remembered hash is a stale-view offence**, the same class as
acting on a stale verdict.

Anything that changes the raw body bytes changes the digest: an edit, but also
a stripped trailing blank line or a re-serialisation. If the body moves, the
PASS is void and is re-issued, never repaired in place.

**Cost:** a stale PASS can admit unreviewed scope, nothing machine-checks the
body any more, and the mitigation is human re-read.

### Worked example

Issue `#198`'s own PASS, recomputed at read time:

```
$ gh api repos/HugoXK/janus/issues/198 | jq -j .body | sha256sum
47ab0d180b114a41f4e82215f0ee7df8f8c9ed90caf3cf34911ffe7c55578a6e  -
bytes 5,552   characters 5,516
```

The same body through `--jq` produces a different digest and a different byte
count:

```
$ gh api repos/HugoXK/janus/issues/198 --jq .body | sha256sum
4ff19a26ca3caea8dba38095583d46c653d23b10a5614a05387bf122a436b179  -
bytes 5,553
```

Recorded failure from `#196`, kept as the cautionary case. **Snapshot, not a
live value:** read at `2026-11-29T02:49:00Z`, against a body whose
`updated_at` was `2026-11-29T02:43:01Z`, recorded in comment `7249668563`. At
that read a circulated PASS claimed `ca8ad31bbdef8d41…` at "5,031 bytes", while
the raw body hashed to
`7b9c4886a5cb1698c268da786eba30ab69d52906829c70615ba941c118ee0dcd` at 5,046
bytes / 5,030 characters, and `ca8ad31b…` reproduced only over `body + "\n"` at
5,047 bytes. The claimed 5,031 matched neither serialisation — it was the
character count plus one, so number, digest and body each described a different
thing, and all three looked authoritative.

`#196`'s body moved after that snapshot. Re-deriving it today gives
`c9213aa27cc1c40ab718569146a08ed96b5b5c4a5b252f0811dfeac35aa61c29` at 6,148
bytes / 6,130 characters, and `7249724106` is the PASS that binds that value.
Recompute against the live body and the record that binds it; a snapshot's
numbers are history, and quoting them in the present tense is the stale-view
offence this rule exists to prevent.

### Out of scope for this rule

Option 1 (an external bot or app re-creating a machine signal) is sequenced
behind an Owner resource decision and is not implemented here. A future
mechanism that attaches a check run to a `main` head is refused by name: that is
the `#194` defect re-created inside its own fix.
