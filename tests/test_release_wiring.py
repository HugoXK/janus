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


def test_release_workflow_signs_and_verifies_before_uploading() -> None:
    workflow = read(".github/workflows/release.yml")

    assert "generate_sbom.py" in workflow
    assert '--sign' in workflow
    # Match the command lines, not any occurrence: a comment mentioning "--sign"
    # must not keep this green after the run line loses it.
    sign_command = (
        "uv run janus release manifest --dist dist --out dist/MANIFEST.json --sign"
    )
    verify_command = (
        "uv run janus release verify --dist dist --manifest dist/MANIFEST.json "
        '--sig dist/MANIFEST.sig --expect-tag "${GITHUB_REF_NAME#v}"'
    )
    assert sign_command in workflow
    assert verify_command in workflow
    assert workflow.count("release verify") == 1
    # The check must run after the signature exists and before anything uploads.
    assert workflow.index(sign_command) < workflow.index(verify_command)
    assert workflow.index(verify_command) < workflow.index("action-gh-release")
    assert "secrets.JANUS_RELEASE_KEY" in workflow

    # Fail closed: the signing step gets the secret as an env var, so a repository
    # without the secret makes `JANUS_RELEASE_KEY is not set` exit 2 and stops the
    # upload instead of publishing an unsigned release.
    sign_step = workflow.index("release manifest")
    env_block = workflow[sign_step : sign_step + 400]
    assert "JANUS_RELEASE_KEY:" in env_block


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
