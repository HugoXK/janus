#!/usr/bin/env bash
set -euo pipefail

root="$(git rev-parse --show-toplevel)"
# `--git-path` resolves the hook directory a linked worktree actually uses;
# `$root/.git` is a file there, not a directory.
hook="$(git rev-parse --git-path hooks/pre-push)"
install -m 755 "$root/scripts/pre-push" "$hook"
echo "Installed pre-push hook."
