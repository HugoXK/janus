#!/usr/bin/env bash
# Planted-canary check for the secret-scan gate.
#
# The gate is only useful if a real secret turns it red. This script proves that
# on a throwaway repository, and proves the assertion is not vacuous by running
# the same path against a clean tree:
#
#   scripts/secret_canary.sh red     # a planted, dead canary must be detected
#   scripts/secret_canary.sh green   # a clean tree must stay green
#
# The canary value is generated at run time and is dead: it exists only inside a
# temporary directory that is deleted on exit. It is never committed to this
# repository.

set -euo pipefail

if [ "$#" -gt 1 ]; then
  echo "usage: $0 [red|green]" >&2
  exit 2
fi

mode="${1:-red}"
workdir="$(mktemp -d)"
trap 'rm -rf "${workdir}"' EXIT

git -C "${workdir}" init -q
git -C "${workdir}" config user.email "canary@example.invalid"
git -C "${workdir}" config user.name "secret canary"

case "${mode}" in
  red)
    # A GitHub-token shape, randomly generated so no live credential exists.
    canary="ghp_$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    printf 'token = "%s"\n' "${canary}" > "${workdir}/planted.txt"
    ;;
  green)
    printf 'token = "not-a-credential"\n' > "${workdir}/planted.txt"
    ;;
  *)
    echo "usage: $0 [red|green]" >&2
    exit 2
    ;;
esac

git -C "${workdir}" add -A
git -C "${workdir}" commit -qm "canary"

set +e
gitleaks detect --source "${workdir}" --no-banner --redact --exit-code 2 \
  > "${workdir}/gitleaks.log" 2>&1
rc=$?
set -e

if [ "${mode}" = "red" ] && [ "${rc}" -eq 0 ]; then
  echo "canary was NOT detected: the secret gate is blind (gitleaks rc=0)"
  sed 's/^/  /' "${workdir}/gitleaks.log"
  exit 1
fi

# Any non-zero would pass "found something", including a crash or a bad flag.
# The scan is invoked with --exit-code 2, so only 2 means "leaks found".
if [ "${mode}" = "red" ] && [ "${rc}" -ne 2 ]; then
  echo "canary failed for the wrong reason: gitleaks rc=${rc}, expected 2"
  sed 's/^/  /' "${workdir}/gitleaks.log"
  exit 1
fi

if [ "${mode}" = "green" ] && [ "${rc}" -ne 0 ]; then
  echo "a clean tree was flagged: the canary assertion is inverted (gitleaks rc=${rc})"
  sed 's/^/  /' "${workdir}/gitleaks.log"
  exit 1
fi

echo "secret canary ${mode}: ok (gitleaks rc=${rc})"
