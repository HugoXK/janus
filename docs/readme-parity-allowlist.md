# README parity allowlist

`tests/test_readme_parity.py` treats `README.md` and `README.zh.md` as two
entry points that must not drift silently. Every structural difference is either
removed or listed here with a one-line reason. A row whose heading position no
longer carries that text, or whose command no longer differs, is **stale** and
fails the test — the list is a record of decisions, not a second README.

The Chinese page is allowed to be shorter; it is not allowed to differ without a
decided reason.

| kind | key | reason |
| --- | --- | --- |
| heading | `1: ## Table of contents` | The Chinese page is shorter and has no table of contents. |
| heading | `13: ## Command-line quickstart` | The Chinese page keeps the demo transcript instead of the full CLI walkthrough. |
| heading | `20: ## Releases` | Release history is maintained on the English page; the same downloads are linked from both. |
| command | `janus brief AAPL --json` | Part of the English-only CLI quickstart. |
| command | `janus snapshot AAPL --as-of 2026-01-02T00:00:00+00:00 --out snap.json` | Part of the English-only CLI quickstart. |
| command | `janus consensus import snapshot.json` | Part of the English-only CLI quickstart. |
| command | `janus consensus show ACME --as-of 2026-02-02T00:00:00+00:00 --metric eps --json` | Part of the English-only CLI quickstart. |
| command | `make release                                  # check + wheel/sdist + DSH tarball` | The release appendix is English-only. |
| command | `make release-image                            # local Docker image` | The release appendix is English-only. |
