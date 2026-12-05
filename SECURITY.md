# Security

## Reporting

If you find a security issue, please do not open a public issue with exploit
details. Email the maintainer at `hugo2001xk@gmail.com` with a description and a
minimal reproduction.

## Scope

Janus is local-first research software. It does not execute trades and does not
store broker credentials in V1.

## Secrets

- Never commit `.env` files or API keys.
- Prefer environment variables or a local secret store.
- The repository ignores `.env`, `*.pem`, and `*.key`.

## Data

- Respect each provider's terms of service.
- Do not redistribute licensed market data.
- Do not put credentials in a share payload. `janus share request` refuses
  credential-shaped fields by name and by known token shape, and refuses a value
  that matches a configured provider key, but the check is a floor, not a
  guarantee: paths are named, values are never echoed.
- Cache politely and identify your client with a descriptive `User-Agent`.

## Dependencies

- **Python** is floor-constrained in `pyproject.toml` (`>=2.2` and friends) and
  there is no lockfile, so no resolved Python version is recorded anywhere.
  The SBOM's Python entries are therefore declared constraints, not pinned
  builds, and the dependency allowlist is the `[project] dependencies` plus
  `optional-dependencies` (`dev`, `mcp`, `data`) set.
- **npm** development dependencies are pinned by
  `dsh-plugin/package-lock.json` (lockfileVersion 3), and the SBOM records
  those resolved versions.
- **GitHub Actions** are pinned by full 40-character commit SHA, with the tag
  it was resolved from in a trailing comment (`# v7`). `dependabot.yml` bumps
  the SHA and keeps that comment. The rule and its reason are stated in
  `.github/workflows/secret-canary.yml`; a moving major tag is not accepted.
- **Updates** are owned by dependabot (`.github/dependabot.yml`): pip at `/`,
  npm at `/dsh-plugin`, and GitHub Actions at `/`, weekly, with
  `open-pull-requests-limit: 5` per ecosystem. That is a ceiling, not the
  current number of open pull requests.
- **Scanning:** `gitleaks` and `pip-audit` are blocking jobs in
  `.github/workflows/security.yml`. The audit runs against the dependency set
  the project resolves (`uv export`) with a pinned scanner, so a finding
  fails the run; neither job is a required context yet, so neither blocks a
  merge (`#488` covers the audit's).
- **Static analysis:** `make sast` runs the pinned `ruff` `S` rule pack
  (flake8-bandit shapes) over `core/janus` and `scripts`, and the blocking
  `static-analysis` job in `.github/workflows/security.yml` runs the same
  command, so the two cannot drift. A new `S` finding is a red pull request;
  suppressing one takes `# noqa: S<code>  # <reason>` on the line, and the
  reason names why the input cannot be attacker-controlled
  (`tests/test_sast_gate.py` enforces that shape). The job is visible and
  red-on-failure, but it is not a required context in branch protection yet,
  so it does not by itself block a merge.
- **Inventory:** `scripts/generate_sbom.py` writes a deterministic CycloneDX
  1.5 subset (`uv run python scripts/generate_sbom.py --output sbom.json`);
  CI uploads it as the advisory `sbom-cyclonedx` artifact.

See `docs/SECURITY-THREAT-MODEL.md` for the threat model and the honest status
of each control.
