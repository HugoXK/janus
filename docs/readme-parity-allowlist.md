# README parity allowlist

# `README.md` and `README.zh.md` are compared by
# `tests/test_readme_parity.py` on structure only: the number and position of
# `##` headings, the number of fenced blocks under each heading, and the set of
# `janus ` / `uv ` / `make ` command lines. Titles and prose are not compared,
# because they are translated.
#
# Each accepted difference is one non-comment line:
#
#   heading <n> — why the section shape differs
#   heading count — why the two heading totals differ
#   command <command line> — why the command exists in only one README
#
# An entry that no longer matches a live difference fails the test, so this file
# cannot accumulate stale excuses. Prefer fixing a gap to allowlisting it; the
# file currently has no entries.
