"""The distribution path must be reachable from a tag without a partial release.

These are text assertions on `.github/workflows/release.yml` and
`docs/RELEASE.md`, the same style as `tests/test_release_wiring.py`: no YAML
dependency and no network, so a deleted step or an unpinned action fails here in
the same second the workflow changes. The CLI assertion runs the real command.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from scripts.release import stage_pypi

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
    # A push job needs the job before it in the chain; nothing may start from
    # `gate`. Since #453 the chain is gate -> release -> sign -> publish-*,
    # because the published artifact is the *signed* one.
    for publish in ("publish-pypi", "publish-image", "publish-github"):
        assert (
            "needs: release" in job(publish)
            or "needs: sign" in job(publish)
            or "needs: publish" in job(publish)
        )
    # `sign` must not open a second chain: it still consumes the release build.
    assert "needs: release" in job("sign")
    assert "needs: sign" in job("publish-pypi")
    assert "needs:" not in job("gate")


def test_a_mismatched_tag_is_refused_by_a_dry_run() -> None:
    gate = job("gate")

    assert "0.0.0-not-a-release" in gate
    assert "if python3 scripts/release.py --root . --expect-tag" in gate
    # The dry run must invert the result: a zero exit from release.py is failure.
    assert "exit 1" in gate


def test_a_pypi_failure_is_reported_without_holding_back_the_release() -> None:
    """#990: PyPI is a report, not a gate; the image and GitHub Release still run."""

    assert WORKFLOW.index("\n  publish-pypi:\n") < WORKFLOW.index("\n  publish-image:\n")
    assert "needs: sign" in job("publish-image")
    assert "needs: publish-pypi" not in job("publish-image")
    assert "needs: publish-image" in job("publish-github")
    assert "needs: publish-pypi" not in job("publish-github")
    report = job("report-pypi")
    assert "needs: publish-pypi" in report
    assert "if: always()" in report
    assert "needs.publish-pypi.result" in report
    assert "GITHUB_STEP_SUMMARY" in report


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
    script = (ROOT / "scripts" / "release_notes.py").read_text(encoding="utf-8")

    assert "scripts/release_notes.py" in github
    assert "--dist dist" in github
    assert "release-notes.md" in github
    assert "body_path: release-notes.md" in github
    # The digest table is rendered by the script over dist/ and dist/python/.
    assert "hashlib.sha256" in script
    assert 'dist / "python"' in script
    # The wheel and sdist live under dist/python/ once PyPI has its own
    # directory, so the notes and the release assets must name them explicitly
    # instead of relying on one flat `dist/*` glob.
    assert "dist/python/*.whl" in github
    assert "dist/python/*.tar.gz" in github
    for artifact in ("dist/*.tgz", "dist/SBOM.json", "dist/MANIFEST.json", "dist/MANIFEST.sig"):
        assert artifact in github


def test_the_release_notes_carry_the_changelog_section() -> None:
    gate = job("gate")
    github = job("publish-github")
    script = (ROOT / "scripts" / "release_notes.py").read_text(encoding="utf-8")

    # The tag gate refuses a tag whose CHANGELOG has no section for that
    # version, before anything is built or published.
    assert "--changelog-section" in gate
    # The release page appends the folded [X] section after the artifact table.
    assert "actions/checkout@" in github
    assert "persist-credentials: false" in github
    assert "scripts/release_notes.py" in github
    assert "--changelog CHANGELOG.md" in github
    assert "changelog_section_from_path" in script
    assert github.index("scripts/release_notes.py") < github.index("action-gh-release")


def test_pypi_receives_a_distributions_only_directory() -> None:
    """`twine check`/`twine upload` glob over every entry in packages-dir."""

    pypi = job("publish-pypi")
    release = job("release")

    packages_dir = re.search(r"packages-dir:\s*(\S+)", pypi)
    assert packages_dir is not None
    assert packages_dir.group(1) == "dist/python/"
    # publish-pypi has no checkout, so the staging must happen in `release`,
    # before the artifact that carries it is uploaded.
    assert "--stage-pypi dist/python" in release
    assert release.index("--stage-pypi dist/python") < release.index(
        "actions/upload-artifact@"
    )


def test_a_manifest_built_after_staging_verifies_that_tree(tmp_path: Path) -> None:
    """#453 regression: the sign job verifies ``dist/`` *after* the move.

    Staging happens before the artifact is uploaded and the signing job verifies
    the artifact it downloads, so the manifest has to be built on the same tree.
    Built after ``--stage-pypi``, it declares ``python/…`` and verifies clean;
    built before, the sign job's four ``missing``/``undeclared`` rows stop every
    tag release.
    """

    from janus.release import verify_dist, write_manifest

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "janus_market-0.2.0-py3-none-any.whl").write_bytes(b"PK\x03\x04wheel-bytes")
    (dist / "janus_market-0.2.0.tar.gz").write_bytes(b"\x1f\x8b sdist bytes")
    (dist / "janus-dsh-0.2.0.tgz").write_bytes(b"\x1f\x8b plugin bytes")
    (dist / "SBOM.json").write_text(
        '{"bomFormat": "CycloneDX", "specVersion": "1.5"}\n', encoding="utf-8"
    )

    stage_pypi(dist, dist / "python")
    write_manifest(dist, dist / "MANIFEST.json", root=ROOT)

    manifest = json.loads((dist / "MANIFEST.json").read_text(encoding="utf-8"))
    declared = [artifact["path"] for artifact in manifest["artifacts"]]
    assert "python/janus_market-0.2.0-py3-none-any.whl" in declared
    assert "python/janus_market-0.2.0.tar.gz" in declared
    assert "janus_market-0.2.0-py3-none-any.whl" not in declared

    report = verify_dist(dist, dist / "MANIFEST.json")

    assert report["ok"] is True, report


def test_staging_for_pypi_keeps_only_distributions(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in (
        "janus-0.1.0-py3-none-any.whl",
        "janus-0.1.0.tar.gz",
        "janus-dsh-0.1.0.tgz",
        "SBOM.json",
        "MANIFEST.json",
        "MANIFEST.sig",
    ):
        (dist / name).write_text("x", encoding="utf-8")

    staged = stage_pypi(dist, dist / "python")

    assert [path.name for path in staged] == [
        "janus-0.1.0-py3-none-any.whl",
        "janus-0.1.0.tar.gz",
    ]
    # The invariant the action requires: nothing but distributions in there.
    assert all(
        path.name.endswith((".whl", ".tar.gz"))
        for path in (dist / "python").iterdir()
    )
    # The rest stays in dist/ for the GitHub release.
    for name in ("janus-dsh-0.1.0.tgz", "SBOM.json", "MANIFEST.json", "MANIFEST.sig"):
        assert (dist / name).exists()


def test_staging_for_pypi_refuses_a_non_distribution(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    out = dist / "python"
    out.mkdir(parents=True)
    (dist / "janus-0.1.0.tar.gz").write_text("x", encoding="utf-8")
    (out / "MANIFEST.json").write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match="not distributions"):
        stage_pypi(dist, out)


def test_staging_for_pypi_requires_a_distribution(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "SBOM.json").write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match="no wheel or sdist"):
        stage_pypi(dist, dist / "python")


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
