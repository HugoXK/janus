# README parity allowlist

`README.md` and `README.zh.md` are compared by `tests/test_readme_parity.py` on
structure only. Titles and prose are translated, so they are not compared; what
must line up is the list of `##` headings and the set of `janus` / `uv` / `make`
command lines inside fenced blocks.

A difference is accepted by adding one row to the table below. A row has three
columns:

- `kind` — `heading` or `command`;
- `key` — for a heading, the 1-based position **and** the exact English text
  (`17: ## Live demo`); for a command, the exact command line;
- `reason` — one line saying why the difference is deliberate.

How a row is used: a heading row must match `README.md` at that position with
that text, and the heading is then dropped from the English list, whose
remainder must be exactly as long as the Chinese list. A command row must name a
command that is in `README.md` and not in `README.zh.md`; everything outside the
allowlist may not differ either way.

A row that no longer matches a live difference — a heading that moved or was
reworded, a command that was translated — fails the test with
`stale allowlist entry: <kind> <key>`, so this file cannot become a second,
rotting README. Fixing a difference and deleting its row is always preferred to
adding one.

The table is empty on purpose: the nine differences this gate was written for
(three headings, six commands) were fixed in `README.zh.md` rather than
excused.

| kind | key | reason |
| --- | --- | --- |
