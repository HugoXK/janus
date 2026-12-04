"""The distribution path must be reachable from a tag without a partial release.

These are text assertions on `.github/workflows/release.yml` and
`docs/RELEASE.md`, the same style as `tests/test_release_wiring.py`: no YAML
dependency and no network, so a deleted step or an unpinned action fails here in
the same second the workflow changes. The CLI assertion runs the real command.
"""

from __future__ import annotations

import re
from pathlib import Path

from typer.testing import CliRunner

from janus.cli import app

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
DOCS = (ROOT / "docs" / "RELEASE.md").read_text(encoding="utf-8")


def job(name: str) -> str:
    """The text of one top-level job block in the workflow."""

    start = WORKFLOW.index(f"\n  {name}:\n")
    rest = WORKFLOW[start + 1 :]
    match = re.search(r"\n  [a-z][a-z0-9_-]*:\n", rest)
    return rest if match is None else rest[: match.start()]


def test_the_tag_gate_runs_before_anything_is_built_or_pushed() -> None:
    assert WORKFLOW.index("\n  gate:\n") < WORKFLOW.index("\n  release:\n")
    assert "uv build" in job("release")
    assert "uv build" not in job("gate")
    # A push job needs the publish job before it; nothing may start from `gate`.
    for publish in ("publish-pypi", "publish-image", "publish-github"):
        assert "needs: release" in job(publish) or "needs: publish" in job(publish)
    assert "needs:" not in job("gate")


def test_a_mismatched_tag_is_refused_by_a_dry_run() -> None:
    gate = job("gate")

    assert "0.0.0-not-a-release" in gate
    assert "if python3 scripts/release.py --root . --expect-tag" in gate
    # The dry run must invert the result: a zero exit from release.py is failure.
    assert "exit 1" in gate


def test_a_pypi_failure_cannot_leave_a_ghcr_tag() -> None:
    assert WORKFLOW.index("\n  publish-pypi:\n") < WORKFLOW.index("\n  publish-image:\n")
    assert "needs: publish-pypi" in job("publish-image")
    assert "needs: publish-image" in job("publish-github")


def test_the_image_is_pushed_to_ghcr_for_both_platforms() -> None:
    image = job("publish-image")

    assert "ghcr.io/hugoxk/janus" in WORKFLOW
    assert "tags: ${{ env.IMAGE }}:${{ github.ref_name }}" in image
    assert "platforms: linux/amd64,linux/arm64" in image
    assert "push: true" in image
    assert "docker/build-push-action@" in image
    # The assertion is on the registry manifest, not on the build input.
    assert "docker buildx imagetools inspect" in image
    assert 'grep -q "linux/amd64"' in image
    assert 'grep -q "linux/arm64"' in image


def test_the_published_image_runs_the_golden_demo() -> None:
    image = job("publish-image")

    assert 'docker run --rm "${IMAGE}:${GITHUB_REF_NAME}" demo' in image
    assert 'grep -qx "Janus demo"' in image


def test_pypi_uses_trusted_publishing_and_no_long_lived_token() -> None:
    pypi = job("publish-pypi")

    assert "pypa/gh-action-pypi-publish@" in pypi
    assert "id-token: write" in pypi
    assert "environment: pypi" in pypi
    assert "password:" not in pypi
    assert "PYPI_TOKEN" not in WORKFLOW
    assert "secrets.PYPI" not in WORKFLOW


def test_both_packages_install_in_clean_containers() -> None:
    release = job("release")

    assert "python:3.12-slim" in release
    assert "janus --version" in release
    assert "node:22-slim" in release
    assert "@hugoxk/janus-dsh/index.js" in release
    assert "/dist/*.whl" in release
    assert "/dist/*.tgz" in release


def test_the_release_notes_record_the_wheel_digest() -> None:
    github = job("publish-github")

    assert "sha256sum" in github
    assert "release-notes.md" in github
    assert "body_path: release-notes.md" in github
    assert "files: dist/*" in github


def test_every_action_is_pinned_to_a_commit() -> None:
    uses = re.findall(r"uses:\s*(\S+)", WORKFLOW)
    assert uses, "the release workflow uses no actions"
    for action in uses:
        assert "@" in action, action
        _, _, reference = action.partition("@")
        assert re.fullmatch(r"[0-9a-f]{40}", reference), (
            f"{action} must be pinned to a 40-hex commit, not a mutable tag"
        )


def test_the_docs_name_the_human_prerequisites() -> None:
    assert "ghcr.io/hugoxk/janus" in DOCS
    assert "trusted publishing" in DOCS.lower()
    assert "pending publisher" in DOCS.lower()
    assert "environment `pypi`" in DOCS
    assert "not published" in DOCS.lower() or "manual step" in DOCS.lower()


def test_a_bare_invocation_prints_help_and_exits_two() -> None:
    """A typo'd invocation must fail loudly, not report a clean rc 0."""

    runner = CliRunner()
    result = runner.invoke(app, [])

    assert result.exit_code == 2, result.output
    assert "Usage:" in result.output


def test_the_version_flag_matches_the_version_command() -> None:
    runner = CliRunner()
    flag = runner.invoke(app, ["--version"])
    command = runner.invoke(app, ["version"])

    assert flag.exit_code == 0, flag.output
    assert command.exit_code == 0, command.output
    assert flag.output.strip() == command.output.strip()
    assert flag.output.startswith("janus ")
