# Data licensing and entitlement policy

Janus is local-first research tooling, not a data redistribution product. A
source's licence is enforced at the boundary where Janus would make a local
copy: if `storage` is `denied`, the adapter is never fetched, no
`observation` row is written, and the refusal is recorded in the append-only
audit chain. Storage is the gate because a local copy is what makes later
export and sharing possible; export and sharing have their own gates as well
and do not rely on the ingest gate alone.

This is **Option A** from JANUS-107: the licence posture is a property of the
source, and the gate is part of ingestion. There is no "fetch now, decide
later" path, no demo bypass, and no per-run override that can turn a denied
posture into an allowed one. A source absent from the table is unknown, and
unknown is denied.

## Posture table

`storage`, `export`, and `share` are closed values: `allowed` or `denied`.
`retention_days = none` means Janus applies no posture-driven retention window
to that source; an explicit `[[retention.rules]]` entry or `--rule` still
applies. Built-in rows are read from the vendor terms at authoring time and
are deliberately conservative. A wrong row is a legal exposure, so changing a
row is a review event, not an adapter detail.

| Source | Storage | Export | Share | Retention days | Attribution | Source of this row |
| --- | --- | --- | --- | --- | --- | --- |
| `sec_edgar` | allowed | allowed | allowed | none | U.S. Securities and Exchange Commission (EDGAR) | SEC public-domain filings and the [SEC developer access guidance](https://www.sec.gov/os/webmaster-faq#developers); no redistribution restriction on the filings themselves. |
| `fred` | allowed | allowed | allowed | none | Federal Reserve Bank of St. Louis (FRED) | [FRED legal notices](https://fred.stlouisfed.org/legal/): series may be reproduced with attribution to the Federal Reserve Bank of St. Louis. |
| `gdelt` | allowed | allowed | allowed | none | GDELT Project | [GDELT project description](https://www.gdeltproject.org/about.html): free and open event data, attribution requested. |
| `rss` | allowed | allowed | denied | none | Publisher of each feed item | Publisher terms apply per feed item and Janus cannot read them, so the aggregate `rss` source defaults to no redistribution. A feed whose terms permit sharing needs a reviewed code change to the table; an operator override cannot widen the decision. Attribution is the publisher's, not Janus's. |
| `tiingo` | allowed | denied | denied | none | Tiingo | [Tiingo terms of service](https://www.tiingo.com/terms): free-tier data is rate-limited and not for redistribution; Janus keeps a local working copy but does not export or share it. |
| `yfinance` | allowed | denied | denied | none | Yahoo Finance (via yfinance) | [Yahoo Terms of Service](https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html) and the yfinance unofficial client: personal, non-commercial use; delayed/unofficial data; no redistribution. |

The table is `BUILTIN_POSTURES` in `core/janus/data/licensing.py`. It covers
exactly the six shipped adapters; there is no `demo` row and no branch that
skips the gate for demo fixtures. `run_demo()` writes directly to the store
and never goes through `IngestionScheduler`, which is why the demo remains
usable without a posture row.

## Operator overrides

A local operator can narrow a row in `config.toml`:

```toml
[data.sources.tiingo]
storage = "allowed"          # allowed | denied
export = "denied"
share = "denied"
retention_days = 2555        # integer days, or omit for none
attribution = "Tiingo, internal licence"
```

Overrides are validated when settings load. An unknown source name, an
unknown field, a non-integer `retention_days`, or a value outside the closed
set raises `LicenseConfigError` naming the source, the offending value, and
the allowed set. A malformed override never silently falls back to the
built-in row.

An override may narrow a decision (`allowed` to `denied`) but not widen one
(`denied` to `allowed`). Widening a built-in posture needs a reviewed code
change to the table in `core/janus/data/licensing.py`, not a config line; an
attempted widening raises `LicenseConfigError` naming the source, field, base
decision, and attempted decision.

`janus license list` prints the effective table; `janus license show
<source>` prints one row including overrides; `janus license check` exits 1
and names every shipped adapter that has no valid posture; `janus license
audit --as-of <timestamp>` reads refusals from the audit chain.

## Gated outbound paths

All three paths call `guard_outbound` before they write anything. If any
source in the payload or snapshot is `denied` for that capability, or is
unknown, the call raises `LicenseExportDenied` with code
`license_export_denied`, writes exactly one `license_export_denied` audit row
naming every denied source, and leaves no output file or pending row.

| Path | Capability | Sources checked |
| --- | --- | --- |
| `janus retention export` | `export` | `source` of every as-of observation selected for the entity. |
| `janus share request` | `share` | the union of the distinct observation sources the store holds at `as_of` and every `source` / `sources` key found recursively in the JSON payload. |
| `janus archive export` | `export` | distinct `source` values in the as-of snapshot's observations. |

`retention export` and `archive export` refuse before creating their output
path; `share request` refuses before inserting the `share_request` row. A
refusal leaves nothing a later command could mistake for an approved export.

The share gate takes provenance from the data as well as the payload: a payload
that never mentions a source cannot hide a stored observation. If both the
store and the payload yield no source at all, the request is refused with
reason `unknown_provenance` and one audit row. An empty provenance set means
"Janus cannot say what this is", never a pass.

## Ingest refusals

`IngestionScheduler.run` resolves the posture before calling `fetch`. A
denied `storage` posture, or an unknown source, returns a `LicenseRefusal`
instead of raising, writes one `ingestion_run` row with `status = 'refused'`
and `counts = {"refused": 1, "code": "<code>"}`, and appends one
`license_refusal` audit row with `ref_id` set to the source. `replay` uses the
same gate. The adapter is not called and no `observation` row is written.

The audit chain is the existing append-only `audit_entry` table; migration v9
triggers reject `UPDATE` and `DELETE`, so a refusal cannot be revised after
the fact. Refusals are read with the same as-of prefix query as every other
audit entry, which keeps them point-in-time.

## Adding a new outbound path

Any new command or service that writes observations, payloads, archives, or
messages outside the local store must, before its first write:

1. Identify every source that contributes to the output. For structured
   payloads use `sources_in_payload`; for store views use the observation
   `source` values.
2. Call `guard_outbound(chain=..., sources=..., capability="export" or
   "share", path="<command>", settings=...)`.
3. Surface `LicenseExportDenied` as a non-zero exit with the code and the
   denied sources, and leave no partial output.

Do not add a new `if source == ...` exception. Add or change the posture row
instead, and cite the terms in the table above.

## Entitlement windows and SLA

A posture says *may* Janus move a source. A contract register says *whether the
licence is active right now*, *how many seats it covers*, and *what support the
vendor promised*. Point the config at a local JSON file:

```toml
[data]
entitlements = "/etc/janus/entitlements.json"
```

```json
{
  "contracts": [
    {
      "vendor": "Tiingo",
      "sources": ["tiingo"],
      "valid_from": "2026-01-01T00:00:00+00:00",
      "valid_to": "2027-01-01T00:00:00+00:00",
      "seats": 5,
      "sla_hours": 24,
      "support": "support@tiingo.example",
      "notes": "renewal quote pending"
    }
  ]
}
```

Windows are half-open `[valid_from, valid_to)` and must be timezone-aware.
Two contracts may cover one source only if their windows do not overlap; a
renewal that starts before the old contract ends is refused. `seats` and
`sla_hours` are optional positive integers. A source id with a suffix
(`tiingo:ACME`) resolves to its vendor row.

Once a register is configured, `guard_outbound` checks it **after** the legal
posture has allowed the write: a source with no active contract is refused with
`entitlement_inactive`, one audit row is appended, and no output file is
written. A contract can therefore only narrow an allowed export, never widen a
denied posture. With no register configured the gate behaves exactly as before.

`janus license entitlements --as-of T [--source S] [--seat S=N] [--json]`
reports every row as `active`, `expired`, `not_yet` or `uncontracted`, with the
window, seat cap, whether the supplied usage fits, the SLA hours and support
contact. `janus license entitlement <source> --as-of T` prints one row and exits
`1` unless it is active. Both accept `--file` to read a register without
changing config.

The register is local and read-only: no network lookup, no credential, and no
parsing of contract text. It proves what the operator recorded, not that the
vendor's terms say it.

## Non-goals

Janus does not parse licence text, map SPDX identifiers, discover licences,
or maintain an outbound inventory beyond the three paths above. It does not
change the `p0_sources` quality gate. Postures are a reading of vendor terms
at authoring time, not legal advice; the operator remains responsible for the
terms of the sources they configure.
