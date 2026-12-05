"""The release path must actually call the manifest, the signature and the check.

The card asks for one thing here: a later edit to ``Makefile`` or to the release
workflow must not silently drop the chain. These are text assertions on purpose —
no network, no actionlint, no GitHub API — so the test fails in the same second a
`release manifest` line disappears.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def test_makefile_release_builds_the_sbom_and_the_manifest() -> None:
    makefile = read("Makefile")
    release = makefile.split("\nrelease:\n", 1)[1].split("\n\n", 1)[0]

    assert "scripts/release.py" in release
    assert "generate_sbom.py" in release
    assert "release manifest" in release
    assert "--dist dist" in release
    assert "--out dist/MANIFEST.json" in release


JOB_HEADER = re.compile(r"^  ([A-Za-z0-9_-]+):$", re.MULTILINE)


def job_blocks(workflow: str) -> dict[str, str]:
    """Split the workflow into one text block per job, header excluded.

    The job names are the only two-space-indented keys under ``jobs:``; every
    line inside a job is indented by four or more (or is blank), so a simple
    header scan is enough and stays readable in a failure message.
    """

    body = workflow.split("\njobs:\n", 1)[1]
    headers = list(JOB_HEADER.finditer(body))
    return {
        match.group(1): body[match.end() : (headers[i + 1].start() if i + 1 < len(headers) else len(body))]
        for i, match in enumerate(headers)
    }


def test_release_workflow_signs_and_verifies_before_uploading() -> None:
    workflow = read(".github/workflows/release.yml")
    blocks = job_blocks(workflow)

    assert "generate_sbom.py" in blocks["release"]
    sign_command = (
        "python3 -I scripts/sign-manifest.py --dist dist --manifest dist/MANIFEST.json "
        '--sig dist/MANIFEST.sig --expect-tag "${GITHUB_REF_NAME#v}" --sign'
    )
    assert sign_command in blocks["sign"]
    assert "--sign" in blocks["sign"]
    # One signing step, after the signature exists and before anything publishes.
    assert workflow.index(sign_command) < workflow.index("action-gh-release")
    # The key exists only in the job that signs: `release` runs `npm ci` and
    # `uv build`, so a compromised dependency there must not be able to read it.
    key_lines = [line for line in workflow.splitlines() if "JANUS_RELEASE_KEY" in line]
    assert len(key_lines) == 1
    assert "JANUS_RELEASE_KEY" in blocks["sign"]
    assert "JANUS_RELEASE_KEY" not in blocks["release"]

    # Fail closed: the signing step gets the secret as an env var, so a repository
    # without the secret makes `JANUS_RELEASE_KEY is not set` exit 2 and stops the
    # upload instead of publishing an unsigned release.
    sign_step = blocks["sign"].index("sign and verify before publishing")
    env_block = blocks["sign"][sign_step : sign_step + 400]
    assert "JANUS_RELEASE_KEY:" in env_block


def test_the_manifest_is_built_after_the_distributions_are_staged_for_pypi() -> None:
    """#453: the signed manifest must declare the paths the sign job verifies.

    ``scripts/release.py --stage-pypi`` *moves* the wheel and the sdist into
    ``dist/python/``. A manifest built before that move declares them at their
    old paths, so the sign job reports two ``missing`` and two ``undeclared``
    rows and every tag release stops one job after the key is used. The test
    above only sees that a manifest step exists; this one pins the order.
    """

    blocks = job_blocks(read(".github/workflows/release.yml"))
    release = blocks["release"]

    staged = release.index("--stage-pypi dist/python")
    manifest = release.index("release manifest --dist dist --out dist/MANIFEST.json")
    assert staged < manifest, (
        "the manifest is built before the distributions move into dist/python/, "
        "so `sign` verifies paths that no longer exist"
    )


def test_the_signing_job_runs_no_package_manager_and_no_dependency_code() -> None:
    """#453 AC3: the key-holding job runs stdlib-only code and no installs."""

    blocks = job_blocks(read(".github/workflows/release.yml"))
    sign = blocks["sign"]

    for forbidden in ("npm ci", "npm install", "npm pack", "uv sync", "uv build",
                      "uv run", "pip install", "pip3 install", "docker run"):
        assert forbidden not in sign, f"sign job must not run {forbidden!r}"
    assert "scripts/sign-manifest.py" in sign
    assert "python3 -I " in sign
    # It takes dist/ as an artifact and uploads the signed result.
    assert "name: dist" in sign
    assert "name: signed-dist" in sign
    # The build job produces the unsigned artifact; the two publishers consume
    # the signed one, so nothing can publish bytes the signature does not cover.
    assert "name: dist" in blocks["release"]
    for consumer in ("publish-pypi", "publish-github"):
        assert "name: signed-dist" in blocks[consumer]


def test_only_publish_github_may_write_and_no_checkout_persists_a_token() -> None:
    """#453 AC1/AC2: the workflow token is read-only except where it must push."""

    workflow = read(".github/workflows/release.yml")
    blocks = job_blocks(workflow)

    # Workflow-level default is read; a job that writes asks for it explicitly.
    top = workflow.split("\njobs:\n", 1)[0]
    assert "permissions:\n  contents: read\n" in top
    assert "contents: write" not in top
    assert workflow.count("contents: write") == 1
    assert "contents: write" in blocks["publish-github"]
    for name in ("gate", "release", "sign", "publish-pypi", "publish-image"):
        assert "contents: write" not in blocks[name]

    # Every checkout on the untrusted side refuses to persist the token. The
    # two named by the card are required; the sign job's checkout is the third.
    for name in ("gate", "release", "sign"):
        assert "persist-credentials: false" in blocks[name]


def test_the_signing_job_declares_the_release_environment_and_verifies_the_bytes() -> None:
    """#453 AC3: a human-approved environment in front of the key, and the check
    still runs before anything publishes."""

    blocks = job_blocks(read(".github/workflows/release.yml"))
    sign = blocks["sign"]

    assert "environment: release" in sign
    assert "--sign" in sign
    # The script runs the install-side check over the same dist/ it signed, so a
    # changed artifact or an undeclared file stops the release before publishing.
    assert "--expect-tag" in sign
    assert "sign-manifest.py" in sign


def test_docs_name_the_hmac_limitation_and_the_install_side_check() -> None:
    docs = read("docs/RELEASE.md")

    assert "not a public-key signature" in docs
    assert "release verify" in docs
    assert "--sig" in docs
    assert "JANUS_RELEASE_KEY" in docs


def test_the_release_job_refuses_a_dispatch_on_a_non_tag_ref() -> None:
    workflow = read(".github/workflows/release.yml")

    # Cut at the next job header (`  <name>:` at exactly two spaces), not at any
    # indented line: the job's own keys are indented by four.
    release_job = re.split(r"\n  (?=\S)", workflow.split("\n  release:\n", 1)[1], maxsplit=1)[0]
    guard = "if: startsWith(github.ref, 'refs/tags/v')"

    assert guard in release_job
    # A guard after `steps:` would already have checked out and built.
    assert release_job.index(guard) < release_job.index("steps:")
