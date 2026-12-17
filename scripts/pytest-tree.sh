#!/usr/bin/env bash
# Run pytest against another worktree's `core` tree (#844).
# Usage: scripts/pytest-tree.sh <tree> [pytest args...]
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "usage: scripts/pytest-tree.sh <tree> [pytest args...]" >&2
  exit 2
fi

tree=$1
shift

if [ ! -f "$tree/core/janus/__init__.py" ]; then
  echo "tree_not_janus: $tree" >&2
  exit 2
fi

tree_abs=$(cd "$tree" && pwd)

# Point the import at the tree under test and clear the repository's
# `pythonpath = ["core", "."]` override, which would otherwise insert this
# working tree ahead of PYTHONPATH (#844). The tree under test must stay
# untouched: no pytest cache and no __pycache__.
export PYTHONPATH="$tree_abs/core"
export PYTHONDONTWRITEBYTECODE=1

resolved=$(python -c 'import janus; print(janus.__file__)')
echo "resolved: $resolved"

exec python -m pytest -o pythonpath= -p no:cacheprovider "$@"
