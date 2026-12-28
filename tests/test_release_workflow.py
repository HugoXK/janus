"""A tag may not publish until `tests-ok` is green on the tag's commit (#689).

`ci.yml` runs on `main`, so the commit a tag points at usually already has a
`tests-ok` check run — but `release.yml` never read it: `gate` checked the tag
against the version files and handed off to `release`, so a red — or still
queued — suite could reach PyPI, GHCR and the GitHub release page. A commit
that never ran `ci.yml` on `main` is `missing`, not silently green.

The gate reads the check runs once, through the implementation
`merge_gate.py` already uses, and distinguishes the three ways `tests-ok`
is not green: missing, unfinished, and completed with a non-success
conclusion. These are text assertions plus fixture-driven calls on that one
function; no network and no GitHub API.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


merge_gate = _load("merge_gate")

HEAD = "abcdef1234567890abcdef1234567890abcdef12"


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


JOB_HEADER = re.compile(r"^  ([A-Za-z0-9_-]+):$", re.MULTILINE)


def job_blocks(workflow: str) -> dict[str, str]:
    body = workflow.split("\njobs:\n", 1)[1]
    headers = list(JOB_HEADER.finditer(body))
    return {
        match.group(1): body[
            match.end() : (headers[i + 1].start() if i + 1 < len(headers) else len(body))
        ]
        for i, match in enumerate(headers)
    }


def _runs(*runs: dict) -> dict:
    return {"check_runs": [{"name": "tests-ok", **run} for run in runs]}


def _state(monkeypatch, payload: dict) -> tuple[str, str]:
    calls: list[str] = []

    def fake_api(path: str):
        calls.append(path)
        return payload

    monkeypatch.setattr(merge_gate, "_api", fake_api)
    state, detail = merge_gate.tests_ok_state(HEAD)
    assert calls == [f"/commits/{HEAD}/check-runs?per_page=100"], calls
    return state, detail


def test_gate_reads_tests_ok_before_the_release_job_starts() -> None:
    workflow = read(".github/workflows/release.yml")
    gate = job_blocks(workflow)["gate"]

    assert "merge_gate.py --tests-ok" in gate
    assert '"$GITHUB_SHA"' in gate
    # The gate step runs before the job that builds anything: `needs: gate`
    # orders the jobs, and the step is inside `gate`.
    assert workflow.index("--tests-ok") < workflow.index("\n  release:\n")


def test_gate_refuses_a_tag_commit_not_reachable_from_main() -> None:
    """#997: a tag on a commit main does not contain must not release."""

    workflow = read(".github/workflows/release.yml")
    gate = job_blocks(workflow)["gate"]
    step = gate[gate.index("- name: the tag commit must be reachable from main") :]

    assert 'compare/${GITHUB_SHA}...main' in step
    assert "--jq .status" in step
    # Only `ahead` (main has moved on) and `identical` (same commit) pass.
    accepted = re.search(r'case "\$status" in\n\s+([^\n)]+)\)', step)
    assert accepted is not None
    assert accepted.group(1) == "ahead|identical"
    assert "is not reachable from main" in step
    assert "could not compare" in step
    assert "GH_TOKEN: ${{ github.token }}" in step
    # Same job, before anything builds; existing read-only scopes only.
    assert workflow.index("compare/${GITHUB_SHA}...main") < workflow.index("\n  release:\n")
    assert "contents: read" in gate
    assert "checks: read" in gate
    assert "if: startsWith(github.ref, 'refs/tags/v')" in gate
    assert "workflow_dispatch:" in workflow


def test_gate_prints_the_pypi_trusted_publisher_claims() -> None:
    workflow = read(".github/workflows/release.yml")
    gate = job_blocks(workflow)["gate"]

    assert "--pypi-claims" in gate
    assert '--tag "${GITHUB_REF_NAME}"' in gate
    # The claims print before the job that publishes anything, inside `gate`.
    assert workflow.index("--pypi-claims") < workflow.index("\n  release:\n")


def test_gate_does_not_run_the_suite_a_second_time() -> None:
    workflow = read(".github/workflows/release.yml")

    assert "pytest" not in workflow
    assert "|| true" not in workflow
    assert "continue-on-error" not in workflow


def test_the_job_graph_keeps_pypi_off_the_publish_path() -> None:
    """#990: a refused PyPI upload must not skip the image or the GitHub release."""

    blocks = job_blocks(read(".github/workflows/release.yml"))

    assert "needs: gate" in blocks["release"]
    assert "needs: release" in blocks["sign"]
    assert "needs: sign" in blocks["publish-pypi"]
    # Both publish halves depend on the signed build, not on `publish-pypi`.
    assert "needs: sign" in blocks["publish-image"]
    assert "needs: publish-pypi" not in blocks["publish-image"]
    assert "needs: publish-image" in blocks["publish-github"]
    assert "needs: publish-pypi" not in blocks["publish-github"]


def test_the_pypi_outcome_is_reported_on_failure_and_skipped() -> None:
    """#990 AC: report-pypi runs even when publish-pypi failed or was skipped."""

    blocks = job_blocks(read(".github/workflows/release.yml"))
    report = blocks["report-pypi"]

    assert "needs: publish-pypi" in report
    assert "if: always()" in report
    assert "startsWith(github.ref, 'refs/tags/v')" in report
    # The row names the result of the PyPI job: success, failure or skipped.
    assert "${{ needs.publish-pypi.result }}" in report
    assert "| publish-pypi | ${PYPI_RESULT} |" in report
    assert '"$GITHUB_STEP_SUMMARY"' in report
    # Reporting writes nothing: read-only and no publish action.
    assert "contents: read" in report
    assert "gh-action-pypi-publish" not in report
    assert "action-gh-release" not in report


def test_publish_github_re_reads_the_release_after_upload() -> None:
    from scripts.check_release_assets import expected_assets

    publish = job_blocks(read(".github/workflows/release.yml"))["publish-github"]
    reread = publish.index("- name: the published release has the expected assets and notes")
    download = publish.index("- name: the uploaded release assets match MANIFEST.json")
    assert publish.index("softprops/action-gh-release") < reread < download
    step = publish[reread:download]

    assert 'gh api "repos/${GITHUB_REPOSITORY}/releases/tags/${GITHUB_REF_NAME}"' in step
    assert "python3 scripts/check_release_assets.py" in step
    assert '--tag "${GITHUB_REF_NAME}"' in step
    assert "--dist dist" in step
    assert "GH_TOKEN: ${{ github.token }}" in step
    assert set(expected_assets("v0.3.0")) == {
        "janus_market-0.3.0-py3-none-any.whl",
        "janus_market-0.3.0.tar.gz",
        "hugoxk-janus-dsh-0.3.0.tgz",
        "MANIFEST.json",
        "MANIFEST.sig",
        "SBOM.json",
    }


def test_the_gate_asks_only_for_contents_and_checks_read() -> None:
    gate = job_blocks(read(".github/workflows/release.yml"))["gate"]

    assert "contents: read" in gate
    # Reading `/commits/{sha}/check-runs` needs the Checks scope; `contents:
    # read` alone is not enough. Nothing here writes.
    assert "checks: read" in gate
    assert "actions: write" not in gate
    assert "contents: write" not in gate


def test_a_missing_tests_ok_run_is_a_distinct_refusal(monkeypatch) -> None:
    state, detail = _state(monkeypatch, {"check_runs": []})

    assert state == "missing"
    assert "tests-ok" in detail and "missing" in detail
    assert "no check run" in detail


def test_an_unfinished_tests_ok_run_is_a_distinct_refusal(monkeypatch) -> None:
    queued, queued_detail = _state(
        monkeypatch,
        _runs({"status": "queued", "conclusion": None}),
    )
    running, running_detail = _state(
        monkeypatch,
        _runs({"status": "in_progress", "conclusion": None}),
    )

    assert queued == running == "pending"
    assert "tests-ok" in queued_detail and "pending" in queued_detail
    assert "queued" in queued_detail
    assert "in_progress" in running_detail


def test_a_red_tests_ok_run_is_a_distinct_refusal(monkeypatch) -> None:
    state, detail = _state(
        monkeypatch,
        _runs({"status": "completed", "conclusion": "failure"}),
    )

    assert state == "failure"
    assert "tests-ok" in detail and "failure" in detail


def test_a_queued_rerun_outranks_an_older_green_run(monkeypatch) -> None:
    """A re-run with no stamps yet must not be masked by the previous success."""

    payload = _runs(
        {
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-01-01T00:00:00Z",
            "completed_at": "2026-01-01T00:20:00Z",
        },
        {"status": "queued", "conclusion": None, "started_at": None, "completed_at": None},
    )
    state, detail = _state(monkeypatch, payload)

    assert state == "pending"
    assert "queued" in detail


def test_a_green_tests_ok_run_is_accepted(monkeypatch) -> None:
    state, detail = _state(
        monkeypatch,
        _runs({"status": "completed", "conclusion": "success"}),
    )

    assert state == "success"
    assert "success" in detail


def test_the_three_refusal_messages_are_distinct(monkeypatch) -> None:
    messages = [
        _state(monkeypatch, {"check_runs": []})[1],
        _state(monkeypatch, _runs({"status": "queued", "conclusion": None}))[1],
        _state(monkeypatch, _runs({"status": "completed", "conclusion": "timed_out"}))[1],
    ]

    assert len(set(messages)) == 3


@pytest.mark.parametrize(
    ("payload", "exit_code"),
    [
        ({"check_runs": []}, 1),
        (_runs({"status": "queued", "conclusion": None}), 1),
        (_runs({"status": "completed", "conclusion": "failure"}), 1),
        (_runs({"status": "completed", "conclusion": "success"}), 0),
    ],
)
def test_the_gate_cli_exit_code_follows_the_state(monkeypatch, capsys, payload, exit_code) -> None:
    monkeypatch.setattr(merge_gate, "_api", lambda path: payload)
    monkeypatch.setattr(sys, "argv", ["merge_gate.py", "--tests-ok", HEAD])

    with pytest.raises(SystemExit) as stopped:
        merge_gate.main()

    assert stopped.value.code == exit_code
    assert "tests-ok" in capsys.readouterr().out


def test_the_existing_tests_ok_helper_keeps_its_boolean_contract(monkeypatch) -> None:
    monkeypatch.setattr(
        merge_gate,
        "_api",
        lambda path: _runs({"status": "completed", "conclusion": "success"}),
    )
    assert merge_gate._tests_ok(HEAD) is True

    monkeypatch.setattr(
        merge_gate,
        "_api",
        lambda path: _runs({"status": "completed", "conclusion": "failure"}),
    )
    assert merge_gate._tests_ok(HEAD) is False


# --- #996: post-upload asset bytes against the signed manifest -----------------


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _release_upload_dirs(tmp_path: Path):
    """A signed ``dist/`` and the flat ``release-assets/`` downloaded from it."""

    version = "0.3.0"
    dist = tmp_path / "dist"
    (dist / "python").mkdir(parents=True)
    wheel = dist / "python" / f"janus_market-{version}-py3-none-any.whl"
    sdist = dist / "python" / f"janus_market-{version}.tar.gz"
    tarball = dist / f"hugoxk-janus-dsh-{version}.tgz"
    wheel.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes")
    tarball.write_bytes(b"tarball-bytes")
    sbom = dist / "SBOM.json"
    sbom.write_bytes(b'{"bomFormat": "CycloneDX"}\n')
    manifest = {
        "manifest_version": 1,
        "sbom": {"path": "SBOM.json", "sha256": _sha256(sbom.read_bytes())},
        "versions": {"tag": f"v{version}"},
        "artifacts": [
            {
                "path": path.relative_to(dist).as_posix(),
                "sha256": _sha256(path.read_bytes()),
                "bytes": path.stat().st_size,
            }
            for path in (wheel, sdist, tarball, sbom)
        ],
    }
    import json

    (dist / "MANIFEST.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (dist / "MANIFEST.sig").write_bytes(b'{"alg": "hmac-sha256"}\n')
    assets = tmp_path / "release-assets"
    assets.mkdir()
    for path in (wheel, sdist, tarball, sbom, dist / "MANIFEST.json", dist / "MANIFEST.sig"):
        (assets / path.name).write_bytes(path.read_bytes())
    return dist, assets


def test_publish_github_re_downloads_and_verifies_the_uploaded_assets() -> None:
    from scripts.verify_release_upload import verify_upload  # noqa: F401

    publish = job_blocks(read(".github/workflows/release.yml"))["publish-github"]
    upload = publish.index("softprops/action-gh-release")
    reread = publish.index("- name: the published release has the expected assets and notes")
    step_start = publish.index("- name: the uploaded release assets match MANIFEST.json")
    step = publish[step_start:]

    # After the upload and after #989's post-upload re-read, in the same job.
    assert upload < reread < step_start
    assert 'gh release download "${GITHUB_REF_NAME}"' in step
    assert "GH_TOKEN: ${{ github.token }}" in step
    assert "python3 scripts/verify_release_upload.py" in step
    assert "--dist dist" in step
    assert "--assets release-assets" in step
    # The verifier is the stdlib-only script that reads the manifest bytes.
    script = read("scripts/verify_release_upload.py")
    assert "MANIFEST.json" in script
    assert "json.loads" in script


def test_upload_verification_accepts_assets_that_match_the_manifest(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    check = verify_upload(assets, dist)

    assert check.ok is True
    assert check.exit_code == 0
    assert check.errors == ()
    assert "janus_market-0.3.0-py3-none-any.whl" in check.checked
    assert "MANIFEST.sig" in check.checked


def test_upload_verification_reports_a_sha256_mismatch(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    name = "janus_market-0.3.0-py3-none-any.whl"
    data = bytearray((assets / name).read_bytes())
    data[0] ^= 0x01  # same byte count, different digest
    (assets / name).write_bytes(bytes(data))

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 1
    assert any("sha256 mismatch" in error and name in error for error in check.errors), check.errors
    assert not any("bytes mismatch" in error for error in check.errors), check.errors


def test_upload_verification_reports_a_byte_count_mismatch(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    name = "janus_market-0.3.0.tar.gz"
    (assets / name).write_bytes((assets / name).read_bytes() + b"extra")

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 1
    assert any("bytes mismatch" in error and name in error for error in check.errors), check.errors


def test_upload_verification_reports_a_missing_asset(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    name = "hugoxk-janus-dsh-0.3.0.tgz"
    (assets / name).unlink()

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 1
    assert any("missing asset" in error and name in error for error in check.errors), check.errors


def test_upload_verification_reports_an_unexpected_extra_asset(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    (assets / "notes-extra.txt").write_bytes(b"not part of the release")

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 1
    assert any("unexpected asset" in error and "notes-extra.txt" in error for error in check.errors), check.errors


def test_upload_verification_checks_manifest_and_signature_bytes(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    (assets / "MANIFEST.sig").write_bytes(b'{"alg": "tampered"}\n')

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 1
    assert any("MANIFEST.sig" in error for error in check.errors), check.errors


def _rewrite_manifest_top_level(dist: Path, mutate) -> None:
    import json

    manifest_path = dist / "MANIFEST.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(payload)
    manifest_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def test_verify_upload_manifest_version_matches_release_sign() -> None:
    """#1016: the stdlib-only copy must match janus.release_sign.MANIFEST_VERSION."""

    from scripts import verify_release_upload
    from janus.release_sign import MANIFEST_VERSION

    assert verify_release_upload.MANIFEST_VERSION == MANIFEST_VERSION


@pytest.mark.parametrize(
    ("kind", "field"),
    [
        ("missing-version", "manifest_version"),
        ("unsupported-version", "manifest_version"),
        ("missing-sbom", "sbom"),
        ("bad-sbom-path", "sbom.path"),
        ("bad-sbom-digest", "sbom.sha256"),
        ("missing-versions", "versions"),
        ("bad-tag", "versions.tag"),
    ],
)
def test_upload_verification_rejects_malformed_manifest_top_level(
    tmp_path: Path, kind: str, field: str
) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)

    def mutate(payload: dict) -> None:
        if kind == "missing-version":
            payload.pop("manifest_version")
        elif kind == "unsupported-version":
            payload["manifest_version"] = 2
        elif kind == "missing-sbom":
            payload.pop("sbom")
        elif kind == "bad-sbom-path":
            payload["sbom"]["path"] = "OTHER.json"
        elif kind == "bad-sbom-digest":
            payload["sbom"]["sha256"] = "z" * 64
        elif kind == "missing-versions":
            payload.pop("versions")
        elif kind == "bad-tag":
            payload["versions"]["tag"] = "0.3.0"

    _rewrite_manifest_top_level(dist, mutate)

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 2
    assert any("invalid manifest" in error and field in error for error in check.errors), check.errors


def test_upload_verification_reports_a_top_level_sbom_mismatch(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)

    def mutate(payload: dict) -> None:
        payload["sbom"]["sha256"] = _sha256(b"different sbom bytes")

    _rewrite_manifest_top_level(dist, mutate)

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 1
    assert any("sbom mismatch" in error and "SBOM.json" in error for error in check.errors), check.errors


def test_upload_verification_exits_2_when_the_manifest_is_missing(tmp_path: Path) -> None:
    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    (dist / "MANIFEST.json").unlink()

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 2
    assert any("MANIFEST.json" in error for error in check.errors), check.errors


def test_upload_verification_cli_exit_codes(tmp_path: Path) -> None:
    import subprocess

    dist, assets = _release_upload_dirs(tmp_path)
    script = ROOT / "scripts" / "verify_release_upload.py"
    args = [sys.executable, str(script), "--dist", str(dist), "--assets", str(assets)]

    good = subprocess.run(args, capture_output=True, text=True, check=False)
    assert good.returncode == 0, good.stderr
    assert "6 release assets match" in good.stdout

    (assets / "janus_market-0.3.0-py3-none-any.whl").write_bytes(b"tampered-bytes")
    bad = subprocess.run(args, capture_output=True, text=True, check=False)
    assert bad.returncode == 1
    assert "janus_market-0.3.0-py3-none-any.whl" in bad.stderr


# --- #1006: execute the gate compare and publish-github download steps -------

BASH = shutil.which("bash")
REQUIRES_BASH = pytest.mark.skipif(
    BASH is None, reason="bash is unavailable; workflow shell steps cannot be executed"
)

GATE_GH = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
if [ "${FAKE_GH_EXIT:-0}" != "0" ]; then
  exit "$FAKE_GH_EXIT"
fi
if [ "${FAKE_GH_STATUS+set}" = "set" ]; then
  printf '%s\\n' "$FAKE_GH_STATUS"
fi
"""

DOWNLOAD_GH = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
if [ "${FAKE_GH_EXIT:-0}" != "0" ]; then
  exit "$FAKE_GH_EXIT"
fi
if [ "$1" != "release" ] || [ "$2" != "download" ]; then
  echo "unexpected gh call: $*" >&2
  exit 1
fi
shift 2
dir=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--dir" ]; then dir="$2"; shift 2; else shift; fi
done
mkdir -p "$dir"
cp "$FAKE_DOWNLOAD_FROM"/* "$dir"/
"""

PYTHON_SHIM = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_PY_LOG"
exec "$REAL_PYTHON" "$@"
"""


def _step_run_script(workflow: str, step_name: str) -> str:
    """Return the dedented ``run:`` block of ``step_name`` by indentation scan."""

    lines = workflow.splitlines()
    step = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {step_name}")
    step_indent = len(lines[step]) - len(lines[step].lstrip())
    end = next(
        (
            i
            for i in range(step + 1, len(lines))
            if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= step_indent
        ),
        len(lines),
    )
    run = next(i for i in range(step + 1, end) if lines[i].strip() == "run: |")
    run_indent = len(lines[run]) - len(lines[run].lstrip())
    body = []
    for line in lines[run + 1 : end]:
        if line.strip() and len(line) - len(line.lstrip()) <= run_indent:
            break
        body.append(line)
    while body and not body[-1].strip():
        body.pop()
    indent = min(len(line) - len(line.lstrip()) for line in body if line.strip())
    return "\n".join(line[indent:] if line.strip() else "" for line in body) + "\n"


def _shim(directory: Path, name: str, text: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _base_env(tmp_path: Path, bin_dir: Path) -> dict[str, str]:
    return {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "GH_TOKEN": "test-token",
    }


REACHABILITY_STEP = "the tag commit must be reachable from main"
MANIFEST_DOWNLOAD_STEP = "the uploaded release assets match MANIFEST.json"
PUBLISH_IMAGE_PLATFORM_STEP = "both platforms are under the tag"
PUBLISH_IMAGE_DEMO_STEP = "the published image runs the demo"
WHEEL_INSTALL_STEP = "install the wheel in a clean container"
DSH_INSTALL_STEP = "install the DSH plugin tarball in a clean container"
PUBLISH_GITHUB_RELEASE_STEP = "record the artifact digests in the release notes"
PUBLISH_GITHUB_READBACK_STEP = "the published release has the expected assets and notes"
REPORT_PYPI_STEP = "write the PyPI outcome to the run summary"
SIGN_VERIFY_STEP = "sign and verify before publishing"
RELEASE_EXPECT_TAG_STEP = "the release tag must match the version files"
RELEASE_UV_BUILD_STEP = "build the distribution with uv"
RELEASE_NPM_PACK_STEP = "build and pack the DSH plugin"
RELEASE_SBOM_STEP = "generate the SBOM for the built artifacts"
SHELL_STRICTNESS = "set -euo pipefail"
EXECUTED_STRICTNESS_STEPS = (
    REACHABILITY_STEP,
    MANIFEST_DOWNLOAD_STEP,
    PUBLISH_IMAGE_PLATFORM_STEP,
    PUBLISH_IMAGE_DEMO_STEP,
    WHEEL_INSTALL_STEP,
    DSH_INSTALL_STEP,
    PUBLISH_GITHUB_RELEASE_STEP,
    PUBLISH_GITHUB_READBACK_STEP,
    REPORT_PYPI_STEP,
    SIGN_VERIFY_STEP,
    RELEASE_EXPECT_TAG_STEP,
    RELEASE_UV_BUILD_STEP,
    RELEASE_NPM_PACK_STEP,
    RELEASE_SBOM_STEP,
)


def _shell_strictness_problems(script: str) -> list[str]:
    """A step script that does not open with ``set -euo pipefail`` is refused."""

    first = script.splitlines()[0] if script.splitlines() else ""
    if first == SHELL_STRICTNESS:
        return []
    return [f"first line must be {SHELL_STRICTNESS!r}, got {first!r}"]


def test_the_executed_step_scripts_start_with_shell_strictness() -> None:
    workflow = read(".github/workflows/release.yml")
    for step in EXECUTED_STRICTNESS_STEPS:
        script = _step_run_script(workflow, step)
        assert _shell_strictness_problems(script) == [], step


def test_each_shell_strictness_mutation_is_caught() -> None:
    """Removing the line or any of ``-e``/``-u``/``-o pipefail`` fails the check above."""

    replacements = {
        "line-removed": None,
        "-e-removed": "set -uo pipefail",
        "-u-removed": "set -eo pipefail",
        "-o-pipefail-removed": "set -eu",
    }
    workflow = read(".github/workflows/release.yml")
    for step in EXECUTED_STRICTNESS_STEPS:
        script = _step_run_script(workflow, step)
        assert script.startswith(SHELL_STRICTNESS + "\n"), step
        rest = script[len(SHELL_STRICTNESS) + 1 :]
        for label, replacement in replacements.items():
            mutated = rest if replacement is None else replacement + "\n" + rest
            assert _shell_strictness_problems(mutated) != [], (step, label)


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("status", "gh_exit", "accepted"),
    [
        ("ahead", 0, True),
        ("identical", 0, True),
        ("behind", 0, False),
        ("diverged", 0, False),
        ("", 0, False),
        ("null", 0, False),
        (None, 1, False),
    ],
)
def test_the_tag_reachability_step_executes_each_compare_outcome(
    tmp_path: Path, status: str | None, gh_exit: int, accepted: bool
) -> None:
    script = _step_run_script(
        read(".github/workflows/release.yml"), "the tag commit must be reachable from main"
    )
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "gh", GATE_GH)
    log = tmp_path / "gh.log"
    env = {
        **_base_env(tmp_path, bin_dir),
        "GITHUB_REPOSITORY": "HugoXK/janus",
        "GITHUB_SHA": HEAD,
        "FAKE_GH_LOG": str(log),
        "FAKE_GH_EXIT": str(gh_exit),
    }
    if status is not None:
        env["FAKE_GH_STATUS"] = status
    completed = subprocess.run(
        [BASH, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    output = completed.stdout + completed.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        f"api repos/HugoXK/janus/compare/{HEAD}...main --jq .status"
    ]
    if accepted:
        assert completed.returncode == 0, output
        assert "reachable from main" in output
    else:
        assert completed.returncode != 0, output
        assert ("could not compare" if gh_exit else "is not reachable from main") in output


def _run_reachability_script(
    tmp_path: Path, script: str, *, unset: tuple[str, ...] = ()
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "gh", GATE_GH)
    log = tmp_path / "gh.log"
    env = {
        **_base_env(tmp_path, bin_dir),
        "GITHUB_REPOSITORY": "HugoXK/janus",
        "GITHUB_SHA": HEAD,
        "FAKE_GH_LOG": str(log),
    }
    for name in unset:
        env.pop(name, None)
    completed = subprocess.run(
        [BASH, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    return completed, log


@REQUIRES_BASH
@pytest.mark.parametrize("missing", ["GITHUB_SHA", "GITHUB_REPOSITORY"])
def test_the_reachability_step_refuses_an_unset_required_variable(
    tmp_path: Path, missing: str
) -> None:
    script = _step_run_script(read(".github/workflows/release.yml"), REACHABILITY_STEP)
    completed, log = _run_reachability_script(tmp_path, script, unset=(missing,))
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert f"{missing}: unbound variable" in output
    assert not log.exists(), "gh compare must not run with an unset required variable"


def _run_manifest_step(
    tmp_path: Path, mutate=None, *, script: str | None = None, **env_overrides: str
):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    dist, assets = _release_upload_dirs(fixture)
    if mutate is not None:
        mutate(assets)
    cwd = tmp_path / "work"
    cwd.mkdir()
    shutil.copytree(dist, cwd / "dist")
    (cwd / "scripts").mkdir()
    shutil.copy2(
        ROOT / "scripts" / "verify_release_upload.py",
        cwd / "scripts" / "verify_release_upload.py",
    )
    if script is None:
        script = _step_run_script(read(".github/workflows/release.yml"), MANIFEST_DOWNLOAD_STEP)
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "gh", DOWNLOAD_GH)
    _shim(bin_dir, "python3", PYTHON_SHIM)
    gh_log, py_log = tmp_path / "gh.log", tmp_path / "py.log"
    env = {
        **_base_env(tmp_path, bin_dir),
        "GITHUB_REF_NAME": "v0.3.0",
        "FAKE_GH_LOG": str(gh_log),
        "FAKE_PY_LOG": str(py_log),
        "FAKE_DOWNLOAD_FROM": str(assets),
        "REAL_PYTHON": sys.executable,
        **env_overrides,
    }
    completed = subprocess.run(
        [BASH, "-c", script], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    return completed, gh_log, py_log


@REQUIRES_BASH
def test_the_manifest_download_step_verifies_a_good_download(tmp_path: Path) -> None:
    completed, gh_log, py_log = _run_manifest_step(tmp_path)

    assert completed.returncode == 0, completed.stderr
    gh_args = gh_log.read_text(encoding="utf-8").splitlines()
    assert len(gh_args) == 1 and gh_args[0].startswith("release download v0.3.0 ")
    py_args = py_log.read_text(encoding="utf-8").splitlines()
    assert len(py_args) == 1 and "verify_release_upload.py" in py_args[0]
    gh_tokens, py_tokens = gh_args[0].split(), py_args[0].split()
    download_dir = gh_tokens[gh_tokens.index("--dir") + 1]
    assets_dir = py_tokens[py_tokens.index("--assets") + 1]
    assert download_dir == assets_dir
    assert "6 release assets match" in completed.stdout


@REQUIRES_BASH
def test_the_manifest_download_step_fails_a_mismatched_asset(tmp_path: Path) -> None:
    name = "janus_market-0.3.0-py3-none-any.whl"

    def tamper(assets: Path) -> None:
        data = bytearray((assets / name).read_bytes())
        data[0] ^= 0x01
        (assets / name).write_bytes(bytes(data))

    completed, _, _ = _run_manifest_step(tmp_path, tamper)

    assert completed.returncode != 0
    assert name in completed.stdout + completed.stderr


@REQUIRES_BASH
def test_a_failed_download_stops_before_the_upload_verifier(tmp_path: Path) -> None:
    completed, gh_log, py_log = _run_manifest_step(tmp_path, FAKE_GH_EXIT="1")
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert gh_log.read_text(encoding="utf-8").splitlines() == [
        "release download v0.3.0 --dir release-assets"
    ]
    assert not py_log.exists(), "verify_release_upload.py must not run after a failed download"


def _rewrite_manifest_artifact(dist: Path, **changes: object) -> None:
    import json

    manifest_path = dist / "MANIFEST.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["artifacts"][0].update(changes)
    manifest_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    "digest",
    [
        "z" * 64,
        _sha256(b"wheel-bytes").upper(),
        "a" * 63,
        "a" * 65,
    ],
    ids=["non-hex", "uppercase-hex", "too-short", "too-long"],
)
def test_upload_verification_rejects_malformed_manifest_digests(
    tmp_path: Path, digest: str
) -> None:
    """#1007: a digest that is not lowercase 64-hex is invalid input (exit 2)."""

    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    artifact = "janus_market-0.3.0-py3-none-any.whl"
    _rewrite_manifest_artifact(dist, sha256=digest)

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 2
    assert any(
        "invalid manifest" in error and artifact in error for error in check.errors
    ), check.errors


@pytest.mark.parametrize(
    "path",
    [
        "../../etc/passwd",
        "/etc/passwd",
        "a/../b",
        "python/../x",
        "python\\evil.whl",
        "python\\evil.tgz",
        "nested/extra.tgz",
        "nested/x.whl",
        "janus_market-0.3.0-py3-none-any.whl",
        "python/SBOM.json",
        ".",
        "..",
    ],
    ids=[
        "parent-traversal",
        "absolute",
        "dot-dot",
        "python-dot-dot",
        "backslash",
        "backslash-tgz",
        "unexpected-nested",
        "nested-wheel",
        "wheel-at-root",
        "other-artifact-under-python",
        "bare-dot",
        "bare-dot-dot",
    ],
)
def test_upload_verification_rejects_unsafe_or_unexpected_manifest_paths(
    tmp_path: Path, path: str
) -> None:
    """#1007: malformed paths are invalid input (exit 2), never collapsed."""

    from scripts.verify_release_upload import verify_upload

    dist, assets = _release_upload_dirs(tmp_path)
    _rewrite_manifest_artifact(dist, path=path)

    check = verify_upload(assets, dist)

    assert check.ok is False
    assert check.exit_code == 2
    assert any(
        "invalid manifest" in error and path in error for error in check.errors
    ), check.errors
    assert not any("missing asset" in error for error in check.errors), check.errors


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"path": "../../etc/passwd"},
            "error: invalid manifest: ../../etc/passwd has an invalid artifact path",
        ),
        (
            {"sha256": "z" * 64},
            "error: invalid manifest: python/janus_market-0.3.0-py3-none-any.whl has an invalid sha256 digest",
        ),
    ],
    ids=["malformed-path", "malformed-digest"],
)
def test_upload_verification_cli_exits_2_for_a_malformed_manifest(
    tmp_path: Path, changes: dict, expected: str
) -> None:
    """#1007/#1019: the CLI maps malformed manifest input to exit 2 on stderr."""

    import subprocess

    dist, assets = _release_upload_dirs(tmp_path)
    _rewrite_manifest_artifact(dist, **changes)
    script = ROOT / "scripts" / "verify_release_upload.py"
    args = [sys.executable, str(script), "--dist", str(dist), "--assets", str(assets)]

    completed = subprocess.run(args, capture_output=True, text=True, check=False)

    assert completed.returncode == 2, completed.stderr
    assert completed.stderr.strip() == expected
    assert completed.stdout == ""


def test_verify_release_upload_script_is_executable() -> None:
    """#1019: mode 100755 is restored so ./scripts/verify_release_upload.py runs."""

    script = ROOT / "scripts" / "verify_release_upload.py"
    assert os.access(script, os.X_OK)
    assert script.stat().st_mode & 0o111


# --- #1013: execute the documented offline release-notes recovery chain ------

RECOVERY_ANCHOR = "To rebuild the notes for an already-published tag"
RECOVERY_GH = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
if [ "$1" = "release" ] && [ "$2" = "download" ]; then
  shift 2
  dir=""
  while [ $# -gt 0 ]; do
    if [ "$1" = "--dir" ]; then dir="$2"; shift 2; else shift; fi
  done
  mkdir -p "$dir"
  cp "$FAKE_DOWNLOAD_FROM"/* "$dir"/
elif [ "$1" = "release" ] && [ "$2" = "edit" ]; then
  shift 2
  notes=""
  while [ $# -gt 0 ]; do
    if [ "$1" = "--notes-file" ]; then notes="$2"; shift 2; else shift; fi
  done
  cp "$notes" "$FAKE_EDIT_CAPTURE"
else
  echo "unexpected gh call: $*" >&2
  exit 1
fi
"""


def _recovery_snippet() -> str:
    docs = read("docs/RELEASE.md")
    start = docs.index(RECOVERY_ANCHOR)
    fence = docs.index("```sh\n", start) + len("```sh\n")
    return docs[fence : docs.index("\n```", fence)]


def _run_recovery_chain(tmp_path: Path, mutate=None):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    dist, assets = _release_upload_dirs(fixture)
    if mutate is not None:
        mutate(assets)
    cwd = tmp_path / "work"
    (cwd / "scripts").mkdir(parents=True)
    for name in (
        "release_notes.py",
        "release.py",
        "check_release_assets.py",
        "verify_release_upload.py",
    ):
        shutil.copy2(ROOT / "scripts" / name, cwd / "scripts" / name)
    shutil.copy2(ROOT / "CHANGELOG.md", cwd / "CHANGELOG.md")
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "gh", RECOVERY_GH)
    _shim(bin_dir, "python3", PYTHON_SHIM)
    gh_log, py_log = tmp_path / "gh.log", tmp_path / "py.log"
    edited = tmp_path / "edited-notes.md"
    env = {
        **_base_env(tmp_path, bin_dir),
        "FAKE_GH_LOG": str(gh_log),
        "FAKE_PY_LOG": str(py_log),
        "FAKE_DOWNLOAD_FROM": str(assets),
        "FAKE_EDIT_CAPTURE": str(edited),
        "REAL_PYTHON": sys.executable,
    }
    script = "set -euo pipefail\n" + _recovery_snippet().replace("<tag>", "v0.3.0") + "\n"
    completed = subprocess.run(
        [BASH, "-c", script], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    return completed, gh_log, py_log, edited, dist, cwd


@REQUIRES_BASH
def test_the_documented_recovery_chain_verifies_renders_and_edits(tmp_path: Path) -> None:
    completed, gh_log, py_log, edited, dist, cwd = _run_recovery_chain(tmp_path)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert gh_log.read_text().splitlines() == [
        "release download v0.3.0 --dir downloaded-assets",
        "release edit v0.3.0 --notes-file release-notes.md",
    ]
    py_calls = py_log.read_text().splitlines()
    assert len(py_calls) == 2, py_calls
    assert "scripts/verify_release_upload.py" in py_calls[0]
    assert "--dist downloaded-assets --assets downloaded-assets" in py_calls[0]
    assert "scripts/release_notes.py" in py_calls[1]
    assert "--assets-dir downloaded-assets --tag v0.3.0" in py_calls[1]
    assert "ok: 6 release assets match MANIFEST.json" in completed.stdout
    rendered = (cwd / "release-notes.md").read_bytes()
    assert edited.read_bytes() == rendered
    dist_notes = cwd / "dist-notes.md"
    parity = subprocess.run(
        [
            sys.executable,
            "scripts/release_notes.py",
            "--dist",
            str(dist),
            "--tag",
            "v0.3.0",
            "--changelog",
            "CHANGELOG.md",
            "--out",
            str(dist_notes),
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert parity.returncode == 0, parity.stderr
    assert rendered == dist_notes.read_bytes()


def _truncate_wheel(assets: Path) -> None:
    wheel = assets / "janus_market-0.3.0-py3-none-any.whl"
    data = wheel.read_bytes()
    wheel.write_bytes(data[: len(data) // 2])


def _swap_wheel_byte(assets: Path) -> None:
    wheel = assets / "janus_market-0.3.0-py3-none-any.whl"
    data = wheel.read_bytes()
    wheel.write_bytes(bytes([data[0] ^ 1]) + data[1:])


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("mutate", "reason"),
    [(_truncate_wheel, "bytes mismatch"), (_swap_wheel_byte, "sha256 mismatch")],
    ids=["truncated-wheel", "swapped-wheel-byte"],
)
def test_a_tampered_downloaded_asset_is_refused_before_gh_release_edit(
    tmp_path: Path, mutate, reason: str
) -> None:
    completed, gh_log, py_log, edited, _dist, cwd = _run_recovery_chain(tmp_path, mutate)
    output = completed.stdout + completed.stderr
    asset = "janus_market-0.3.0-py3-none-any.whl"

    assert completed.returncode != 0, output
    assert asset in output and reason in output, output
    assert gh_log.read_text().splitlines() == [
        "release download v0.3.0 --dir downloaded-assets"
    ]
    assert not edited.exists()
    assert not (cwd / "release-notes.md").exists()
    assert len(py_log.read_text().splitlines()) == 1


# --- #1018: execute weekly-release.yml tag/first shell steps ----------------

WEEKLY_BEFORE = "1111111111111111111111111111111111111111"
WEEKLY_VERSION = "0.3.0"
WEEKLY_JOBS = ("tag", "first")
WEEKLY_GH = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
if [ "$1" = "api" ]; then
  case "$2" in
    */git/ref/tags/*)
      if [ "${FAKE_TAG_EXISTS:-0}" = "1" ]; then exit 0; fi
      exit 1
      ;;
    */actions/workflows/ci.yml/runs*)
      if [ "${FAKE_CI_EXIT:-0}" != "0" ]; then exit "$FAKE_CI_EXIT"; fi
      printf '%s\\n' "${FAKE_CI_STATE:-}"
      exit 0
      ;;
  esac
fi
if [ "$1" = "workflow" ] && [ "$2" = "run" ] && [ "$3" = "release.yml" ]; then
  exit "${FAKE_DISPATCH_EXIT:-0}"
fi
echo "unexpected gh call: $*" >&2
exit 1
"""

WEEKLY_GIT = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GIT_LOG"
case "$1" in
  diff)
    if [ "${FAKE_GIT_CHANGED_FILES:-0}" = "1" ]; then
      printf '%s\\n' "pyproject.toml"
    fi
    exit 0
    ;;
  config) exit 0 ;;
  tag|push) exit 0 ;;
  *)
    echo "unexpected git call: $*" >&2
    exit 1
    ;;
esac
"""

SLEEP_SHIM = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_SLEEP_LOG"
exit 0
"""


def _weekly_script(job: str) -> str:
    block = job_blocks(read(".github/workflows/weekly-release.yml"))[job]
    script = _step_run_script(block, "Tag")
    return (
        script.replace("${{ github.event.before }}", WEEKLY_BEFORE)
        .replace("${{ github.sha }}", HEAD)
        .replace("${{ needs.plan.outputs.version }}", WEEKLY_VERSION)
    )


def _run_weekly_job(
    tmp_path: Path,
    job: str = "tag",
    *,
    changed_version: bool = True,
    tag_exists: bool = False,
    ci_state: str = "completed success",
    ci_exit: int = 0,
    dispatch_exit: int = 0,
    init_version: str = WEEKLY_VERSION,
    package_version: str = WEEKLY_VERSION,
    lock_version: str = WEEKLY_VERSION,
    changelog_text: str | None = None,
):
    cwd = tmp_path / "work"
    cwd.mkdir()
    (cwd / "core" / "janus").mkdir(parents=True)
    (cwd / "dsh-plugin").mkdir()
    (cwd / "scripts").mkdir()
    (cwd / "pyproject.toml").write_text(
        f'[project]\nname = "janus-market"\nversion = "{WEEKLY_VERSION}"\n',
        encoding="utf-8",
    )
    (cwd / "core" / "janus" / "__init__.py").write_text(
        f'__version__ = "{init_version}"\n', encoding="utf-8"
    )
    (cwd / "dsh-plugin" / "package.json").write_text(
        f'{{"name": "@hugoxk/janus-dsh", "version": "{package_version}"}}\n',
        encoding="utf-8",
    )
    (cwd / "dsh-plugin" / "package-lock.json").write_text(
        f'{{"version": "{lock_version}", '
        f'"packages": {{"": {{"version": "{lock_version}"}}}}}}\n',
        encoding="utf-8",
    )
    (cwd / "CHANGELOG.md").write_text(
        changelog_text
        if changelog_text is not None
        else (
            "# Changelog\n\n## [Unreleased]\n\n"
            f"## [{WEEKLY_VERSION}]\n\n- Release v{WEEKLY_VERSION}.\n"
        ),
        encoding="utf-8",
    )
    shutil.copy(ROOT / "scripts" / "release.py", cwd / "scripts" / "release.py")
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "gh", WEEKLY_GH)
    _shim(bin_dir, "git", WEEKLY_GIT)
    _shim(bin_dir, "sleep", SLEEP_SHIM)
    _shim(bin_dir, "python3", PYTHON_SHIM)
    gh_log = tmp_path / "gh.log"
    git_log = tmp_path / "git.log"
    sleep_log = tmp_path / "sleep.log"
    py_log = tmp_path / "py.log"
    env = {
        **_base_env(tmp_path, bin_dir),
        "GITHUB_SHA": HEAD,
        "REPO": "HugoXK/janus",
        "FAKE_GH_LOG": str(gh_log),
        "FAKE_GIT_LOG": str(git_log),
        "FAKE_SLEEP_LOG": str(sleep_log),
        "FAKE_PY_LOG": str(py_log),
        "REAL_PYTHON": sys.executable,
        "FAKE_TAG_EXISTS": "1" if tag_exists else "0",
        "FAKE_CI_STATE": ci_state,
        "FAKE_CI_EXIT": str(ci_exit),
        "FAKE_DISPATCH_EXIT": str(dispatch_exit),
        "FAKE_GIT_CHANGED_FILES": "1" if changed_version else "0",
    }
    completed = subprocess.run(
        [BASH, "-c", _weekly_script(job)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed, gh_log, git_log, sleep_log, py_log


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_the_weekly_release_executed_tag_scripts_start_with_shell_strictness() -> None:
    for job in WEEKLY_JOBS:
        assert _shell_strictness_problems(_weekly_script(job)) == [], job


@REQUIRES_BASH
def test_weekly_release_tag_skips_a_push_that_changed_no_version_file(tmp_path: Path) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(
        tmp_path, "tag", changed_version=False
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert "did not change a version file" in output
    assert _lines(gh_log) == []
    assert _lines(git_log) == [
        f"diff --name-only {WEEKLY_BEFORE} {HEAD} -- pyproject.toml "
        "core/janus/__init__.py dsh-plugin/package.json dsh-plugin/package-lock.json"
    ]
    assert _lines(sleep_log) == []
    assert _lines(py_log) == []


@REQUIRES_BASH
@pytest.mark.parametrize("job", WEEKLY_JOBS)
def test_weekly_release_tags_pushes_and_dispatches_on_green_ci(
    tmp_path: Path, job: str
) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(
        tmp_path, job, changed_version=True, ci_state="completed success"
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    gh_calls = _lines(gh_log)
    assert gh_calls[0] == "api repos/HugoXK/janus/git/ref/tags/v0.3.0"
    assert len(gh_calls) == 3, gh_calls
    assert "api repos/HugoXK/janus/actions/workflows/ci.yml/runs?head_sha=" in gh_calls[1]
    assert gh_calls[2] == "workflow run release.yml --repo HugoXK/janus --ref v0.3.0"
    git_calls = _lines(git_log)
    assert git_calls.count("tag -a v0.3.0 -m release v0.3.0") == 1, git_calls
    assert git_calls.count("push origin refs/tags/v0.3.0") == 1, git_calls
    assert _lines(sleep_log) == []
    assert _lines(py_log) == [
        "scripts/release.py --root . --expect-tag v0.3.0",
        "scripts/release.py --root . --changelog-section 0.3.0",
    ]


@REQUIRES_BASH
@pytest.mark.parametrize("job", WEEKLY_JOBS)
def test_weekly_release_skips_an_existing_tag(tmp_path: Path, job: str) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(
        tmp_path, job, tag_exists=True
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert "already tagged; nothing to publish" in output
    assert _lines(gh_log) == ["api repos/HugoXK/janus/git/ref/tags/v0.3.0"]
    git_calls = _lines(git_log)
    assert not any(call.startswith("tag ") or call.startswith("push ") for call in git_calls)
    assert _lines(sleep_log) == []
    assert _lines(py_log) == []


@REQUIRES_BASH
@pytest.mark.parametrize("job", WEEKLY_JOBS)
@pytest.mark.parametrize(
    "conclusion",
    ["completed failure", "completed cancelled", "completed timed_out", "completed action_required"],
)
def test_weekly_release_refuses_red_ci_without_tagging(
    tmp_path: Path, job: str, conclusion: str
) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(
        tmp_path, job, ci_state=conclusion
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert f"CI on {HEAD} is {conclusion}" in output
    assert "refusing to tag a red commit" in output
    assert not any(call.startswith("workflow run ") for call in _lines(gh_log))
    git_calls = _lines(git_log)
    assert not any(call.startswith("tag ") or call.startswith("push ") for call in git_calls)
    assert _lines(sleep_log) == []


@REQUIRES_BASH
@pytest.mark.parametrize("job", WEEKLY_JOBS)
@pytest.mark.parametrize(
    "state", ["in_progress ", "completed pending"], ids=["unfinished", "completed-pending"]
)
def test_weekly_release_waits_out_pending_ci_then_refuses(
    tmp_path: Path, job: str, state: str
) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(tmp_path, job, ci_state=state)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert "did not finish green within 15 minutes" in output
    assert len(_lines(sleep_log)) == 60
    assert set(_lines(sleep_log)) == {"15"}
    assert not any(call.startswith("workflow run ") for call in _lines(gh_log))
    git_calls = _lines(git_log)
    assert not any(call.startswith("tag ") or call.startswith("push ") for call in git_calls)


@REQUIRES_BASH
@pytest.mark.parametrize("job", WEEKLY_JOBS)
def test_weekly_release_refuses_a_missing_ci_run(tmp_path: Path, job: str) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(
        tmp_path, job, ci_exit=1, ci_state=""
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert "did not finish green within 15 minutes (last: none)" in output
    assert len(_lines(sleep_log)) == 60
    assert not any(call.startswith("workflow run ") for call in _lines(gh_log))
    git_calls = _lines(git_log)
    assert not any(call.startswith("tag ") or call.startswith("push ") for call in git_calls)


# --- #1023: validate versions and changelog before weekly-release tags -------


def _error_annotations(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith("::error::")]


def _assert_refused_before_ci(
    completed,
    output: str,
    gh_log: Path,
    git_log: Path,
    sleep_log: Path,
) -> None:
    assert completed.returncode != 0, output
    assert _error_annotations(output), output
    # The only gh call is the existing-tag probe: no CI poll and no dispatch.
    assert _lines(gh_log) == ["api repos/HugoXK/janus/git/ref/tags/v0.3.0"]
    assert not any(call.startswith("workflow run ") for call in _lines(gh_log))
    git_calls = _lines(git_log)
    assert not any(call.startswith("tag ") or call.startswith("push ") for call in git_calls)
    assert _lines(sleep_log) == []


@REQUIRES_BASH
@pytest.mark.parametrize("job", WEEKLY_JOBS)
@pytest.mark.parametrize(
    ("version_field", "bad_version"),
    [
        ("init_version", "0.2.9"),
        ("package_version", "0.2.9"),
        ("lock_version", "0.2.9"),
    ],
    ids=["core-init", "package-json", "package-lock"],
)
def test_weekly_release_refuses_mismatched_version_files_before_tagging(
    tmp_path: Path, job: str, version_field: str, bad_version: str
) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(
        tmp_path, job, **{version_field: bad_version}
    )
    output = completed.stdout + completed.stderr

    _assert_refused_before_ci(completed, output, gh_log, git_log, sleep_log)
    annotations = _error_annotations(output)
    assert any(
        "version mismatch" in line and bad_version in line for line in annotations
    ), output
    assert _lines(py_log) == ["scripts/release.py --root . --expect-tag v0.3.0"]


@REQUIRES_BASH
@pytest.mark.parametrize("job", WEEKLY_JOBS)
@pytest.mark.parametrize(
    ("changelog_text", "defect"),
    [
        (
            "# Changelog\n\n## [Unreleased]\n\n- Unreleased.\n",
            "has no ## [0.3.0] section",
        ),
        (
            "# Changelog\n\n## [0.3.0]\n\n## [0.2.0]\n\n- Older.\n",
            "has an empty ## [0.3.0] section",
        ),
    ],
    ids=["missing-section", "heading-only-empty"],
)
def test_weekly_release_refuses_a_missing_or_empty_changelog_section_before_tagging(
    tmp_path: Path, job: str, changelog_text: str, defect: str
) -> None:
    completed, gh_log, git_log, sleep_log, py_log = _run_weekly_job(
        tmp_path, job, changelog_text=changelog_text
    )
    output = completed.stdout + completed.stderr

    _assert_refused_before_ci(completed, output, gh_log, git_log, sleep_log)
    annotations = _error_annotations(output)
    assert any(defect in line for line in annotations), output
    assert _lines(py_log) == [
        "scripts/release.py --root . --expect-tag v0.3.0",
        "scripts/release.py --root . --changelog-section 0.3.0",
    ]


# --- #1026: execute publish-image platform and demo shell steps -------------

FAKE_DOCKER = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
  buildx)
    if [ "$2" = "imagetools" ] && [ "$3" = "inspect" ] && [ $# -eq 4 ]; then
      if [ "${FAKE_INSPECT_EXIT:-0}" != "0" ]; then
        echo "inspect failed" >&2
        exit "$FAKE_INSPECT_EXIT"
      fi
      printf '%s' "${FAKE_MANIFEST:-}"
      exit 0
    fi
    ;;
  run)
    if [ "$2" = "--rm" ] && [ "$4" = "demo" ] && [ $# -eq 4 ]; then
      printf '%s' "${FAKE_DEMO_OUTPUT:-}"
      if [ "${FAKE_RUN_EXIT:-0}" != "0" ]; then
        echo "demo failed" >&2
        exit "$FAKE_RUN_EXIT"
      fi
      exit 0
    fi
    ;;
esac
echo "unexpected docker call: $*" >&2
exit 1
"""

PUBLISH_IMAGE = "ghcr.io/hugoxk/janus:v0.3.0"
GOOD_IMAGE_MANIFEST = """\
Name: ghcr.io/hugoxk/janus:v0.3.0
Manifests:
  Platform: linux/amd64
  Platform: linux/arm64
"""


def _publish_step_script(step: str, tmp_path: Path) -> tuple[str, Path]:
    """Extract a publish-image step, redirecting its hardcoded /tmp outputs."""

    scratch = tmp_path / "tmp"
    scratch.mkdir(exist_ok=True)
    assert scratch.is_relative_to(tmp_path)
    script = _step_run_script(read(".github/workflows/release.yml"), step)
    script = script.replace("/tmp/image-manifest.txt", str(scratch / "image-manifest.txt"))
    script = script.replace("/tmp/demo.txt", str(scratch / "demo.txt"))
    # tmp_path itself may live under /tmp, so only the redirected scratch prefix is
    # legitimate; any other /tmp/ path would write outside the test's tmp_path.
    outside_scratch = script.replace(str(scratch), "<scratch>")
    assert "/tmp/" not in outside_scratch, (
        f"{step} still writes to a hardcoded /tmp path:\n{script}"
    )
    return script, scratch


def _run_publish_step(
    tmp_path: Path,
    step: str,
    *,
    manifest: str = "",
    inspect_exit: int = 0,
    demo_output: str = "",
    run_exit: int = 0,
):
    script, scratch = _publish_step_script(step, tmp_path)
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "docker", FAKE_DOCKER)
    log = tmp_path / "docker.log"
    env = {
        **_base_env(tmp_path, bin_dir),
        "IMAGE": "ghcr.io/hugoxk/janus",
        "GITHUB_REF_NAME": "v0.3.0",
        "FAKE_DOCKER_LOG": str(log),
        "FAKE_MANIFEST": manifest,
        "FAKE_INSPECT_EXIT": str(inspect_exit),
        "FAKE_DEMO_OUTPUT": demo_output,
        "FAKE_RUN_EXIT": str(run_exit),
    }
    completed = subprocess.run(
        [BASH, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed, log, scratch


@REQUIRES_BASH
def test_the_publish_image_platform_step_accepts_both_platforms(tmp_path: Path) -> None:
    completed, log, scratch = _run_publish_step(
        tmp_path, PUBLISH_IMAGE_PLATFORM_STEP, manifest=GOOD_IMAGE_MANIFEST
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(log) == [f"buildx imagetools inspect {PUBLISH_IMAGE}"]
    assert (scratch / "image-manifest.txt").read_text(encoding="utf-8") == GOOD_IMAGE_MANIFEST
    assert "Platform: linux/amd64" in completed.stdout
    assert "Platform: linux/arm64" in completed.stdout


@REQUIRES_BASH
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            {"manifest": GOOD_IMAGE_MANIFEST.replace("linux/amd64", "linux/386")},
            id="missing-amd64",
        ),
        pytest.param(
            {"manifest": GOOD_IMAGE_MANIFEST.replace("linux/arm64", "linux/386")},
            id="missing-arm64",
        ),
        pytest.param(
            {"manifest": GOOD_IMAGE_MANIFEST, "inspect_exit": 1},
            id="inspect-failed",
        ),
    ],
)
def test_the_publish_image_platform_step_refuses_a_bad_image(
    tmp_path: Path, case: dict[str, object]
) -> None:
    completed, log, _scratch = _run_publish_step(
        tmp_path, PUBLISH_IMAGE_PLATFORM_STEP, **case
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert _lines(log) == [f"buildx imagetools inspect {PUBLISH_IMAGE}"]
    if case.get("inspect_exit"):
        assert "inspect failed" in output


@REQUIRES_BASH
def test_the_publish_image_demo_step_accepts_the_golden_header(tmp_path: Path) -> None:
    completed, log, scratch = _run_publish_step(
        tmp_path,
        PUBLISH_IMAGE_DEMO_STEP,
        demo_output="Janus demo\nsecond line\n",
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(log) == [f"run --rm {PUBLISH_IMAGE} demo"]
    assert (scratch / "demo.txt").read_text(encoding="utf-8") == "Janus demo\nsecond line\n"
    assert completed.stdout.startswith("Janus demo\n")


@REQUIRES_BASH
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            {"demo_output": "banner\nJanus demo\n"},
            id="header-not-first-line",
        ),
        pytest.param(
            {"demo_output": "Janus demo (beta)\n"},
            id="header-prefix-only",
        ),
        pytest.param({"demo_output": ""}, id="empty-output"),
        pytest.param(
            {"demo_output": "Janus demo\n", "run_exit": 1},
            id="docker-run-failed",
        ),
    ],
)
def test_the_publish_image_demo_step_refuses_a_bad_run(
    tmp_path: Path, case: dict[str, object]
) -> None:
    completed, log, _scratch = _run_publish_step(tmp_path, PUBLISH_IMAGE_DEMO_STEP, **case)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert _lines(log) == [f"run --rm {PUBLISH_IMAGE} demo"]
    if case.get("run_exit"):
        assert "demo failed" in output


@REQUIRES_BASH
def test_the_publish_image_demo_step_refuses_a_failed_run_that_printed_a_valid_header(
    tmp_path: Path,
) -> None:
    completed, log, scratch = _run_publish_step(
        tmp_path,
        PUBLISH_IMAGE_DEMO_STEP,
        demo_output="Janus demo\npartial output\n",
        run_exit=1,
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert "Janus demo" in completed.stdout, output
    assert "demo failed" in output
    assert _lines(log) == [f"run --rm {PUBLISH_IMAGE} demo"]
    assert (scratch / "demo.txt").read_text(encoding="utf-8") == "Janus demo\npartial output\n"


def test_the_publish_image_helper_redirects_every_tmp_path_under_tmp_path(
    tmp_path: Path,
) -> None:
    for step in (PUBLISH_IMAGE_PLATFORM_STEP, PUBLISH_IMAGE_DEMO_STEP):
        script, scratch = _publish_step_script(step, tmp_path)
        assert scratch == tmp_path / "tmp", step
        assert scratch.is_relative_to(tmp_path), step
        assert "/tmp/" not in script.replace(str(scratch), "<scratch>"), step


def test_the_publish_image_helper_refuses_an_unredirected_tmp_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = read

    def leaky_read(relative: str) -> str:
        text = real_read(relative)
        if relative.endswith("release.yml"):
            text = text.replace("tee /tmp/demo.txt", "tee /tmp/demo.txt /tmp/demo-copy.txt")
        return text

    monkeypatch.setattr(sys.modules[__name__], "read", leaky_read)
    with pytest.raises(AssertionError, match="/tmp/"):
        _publish_step_script(PUBLISH_IMAGE_DEMO_STEP, tmp_path)


# --- #1040: execute the clean-container install shell steps -----------------

FAKE_INSTALL_DOCKER = """\
#!/usr/bin/env bash
printf '%s\\0' "$@" > "$FAKE_DOCKER_ARGS"
if [ "${FAKE_DOCKER_EXIT:-0}" != "0" ]; then
  echo "docker failed" >&2
  exit "$FAKE_DOCKER_EXIT"
fi
"""

WHEEL_INSTALL_COMMAND = "pip install --no-cache-dir /dist/*.whl && janus --version"
DSH_INSTALL_COMMANDS = [
    "mkdir -p /app && cd /app && npm init -y > /dev/null 2>&1",
    "npm install --no-save --legacy-peer-deps /dist/*.tgz > /dev/null 2>&1",
    "test -f /app/node_modules/@hugoxk/janus-dsh/index.js",
]


def _run_clean_container_step(
    tmp_path: Path, step: str, *, docker_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    script = _step_run_script(read(".github/workflows/release.yml"), step)
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "janus_market-0.3.0-py3-none-any.whl").write_bytes(b"wheel")
    (dist / "hugoxk-janus-dsh-0.3.0.tgz").write_bytes(b"tarball")
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "docker", FAKE_INSTALL_DOCKER)
    args_log = tmp_path / "docker-args.bin"
    env = {
        **_base_env(tmp_path, bin_dir),
        "FAKE_DOCKER_ARGS": str(args_log),
        "FAKE_DOCKER_EXIT": str(docker_exit),
    }
    completed = subprocess.run(
        [BASH, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    args = (
        [part.decode("utf-8") for part in args_log.read_bytes().split(b"\0")[:-1]]
        if args_log.exists()
        else []
    )
    return completed, args


@REQUIRES_BASH
def test_the_wheel_clean_container_install_step_runs_the_pinned_image(tmp_path: Path) -> None:
    completed, args = _run_clean_container_step(tmp_path, WHEEL_INSTALL_STEP)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert args == [
        "run",
        "--rm",
        "-v",
        f"{tmp_path}/dist:/dist:ro",
        "python:3.12-slim",
        "sh",
        "-c",
        WHEEL_INSTALL_COMMAND,
    ]


@REQUIRES_BASH
def test_the_dsh_clean_container_install_step_runs_the_pinned_image(tmp_path: Path) -> None:
    completed, args = _run_clean_container_step(tmp_path, DSH_INSTALL_STEP)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert args[:7] == [
        "run",
        "--rm",
        "-v",
        f"{tmp_path}/dist:/dist:ro",
        "node:22-slim",
        "sh",
        "-c",
    ], args
    assert len(args) == 8, args
    assert [line.strip() for line in args[7].strip().splitlines()] == DSH_INSTALL_COMMANDS


@REQUIRES_BASH
@pytest.mark.parametrize("step", [WHEEL_INSTALL_STEP, DSH_INSTALL_STEP])
def test_a_failed_clean_container_install_fails_the_step(tmp_path: Path, step: str) -> None:
    completed, args = _run_clean_container_step(tmp_path, step, docker_exit=1)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert len(args) == 8, args
    assert "docker failed" in output


# --- #1029: execute report-pypi run-summary step ----------------------------

PYPI_WARNING = (
    "PyPI is a report, not a gate: the container image and the GitHub Release "
    "still publish when this row is not `success`."
)


def _report_pypi_script() -> str:
    return _step_run_script(read(".github/workflows/release.yml"), REPORT_PYPI_STEP)


def _run_report_pypi_step(
    tmp_path: Path,
    result: str = "success",
    *,
    summary: Path | None = None,
):
    env = {
        **_base_env(tmp_path, tmp_path / "bin"),
        "PYPI_RESULT": result,
        "LC_ALL": "C",
        "LANG": "C",
    }
    env.pop("GITHUB_STEP_SUMMARY", None)
    if summary is not None:
        env["GITHUB_STEP_SUMMARY"] = str(summary)
    completed = subprocess.run(
        [BASH, "-c", _report_pypi_script()],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed


@REQUIRES_BASH
@pytest.mark.parametrize("result", ["success", "failure", "skipped"])
def test_the_report_pypi_step_writes_the_row_and_conditional_warning(
    tmp_path: Path, result: str
) -> None:
    summary = tmp_path / "summary.md"
    completed = _run_report_pypi_step(tmp_path, result, summary=summary)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    text = summary.read_text(encoding="utf-8")
    assert "## PyPI publish outcome" in text
    assert "| job | outcome |" in text
    assert "| --- | --- |" in text
    rows = [line for line in text.splitlines() if line.startswith("| publish-pypi |")]
    assert rows == [f"| publish-pypi | {result} |"]
    if result == "success":
        assert "PyPI is a report, not a gate" not in text
    else:
        assert PYPI_WARNING in text


@REQUIRES_BASH
@pytest.mark.parametrize("fault", ["unset", "unwritable", "readonly"])
def test_the_report_pypi_step_refuses_missing_or_unwritable_summary(
    tmp_path: Path, fault: str
) -> None:
    if fault == "unset":
        summary = None
    elif fault == "readonly":
        summary = tmp_path / "summary.md"
        summary.write_text("existing\n", encoding="utf-8")
        summary.chmod(0o444)
    else:
        summary = tmp_path / "missing-dir" / "summary.md"
    completed = _run_report_pypi_step(tmp_path, "success", summary=summary)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    if fault == "unset":
        assert "GITHUB_STEP_SUMMARY: unbound variable" in output
    elif fault == "readonly":
        assert summary.read_text(encoding="utf-8") == "existing\n"
    else:
        assert not summary.exists()


# --- #1030: execute publish-github release read-back step with fake gh ------

READBACK_GH = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
if [ "$1" != "api" ] || [ "$2" != "repos/HugoXK/janus/releases/tags/v0.3.0" ]; then
  echo "unexpected gh call: $*" >&2
  exit 1
fi
if [ "${FAKE_GH_EXIT:-0}" != "0" ]; then
  echo "gh api failed" >&2
  exit "${FAKE_GH_EXIT}"
fi
cat "$FAKE_RELEASE_VIEW"
"""


def _release_view_payload(dist: Path) -> dict:
    from scripts.check_release_assets import expected_assets

    python = dist / "python"
    asset_paths = {
        "janus_market-0.3.0-py3-none-any.whl": python / "janus_market-0.3.0-py3-none-any.whl",
        "janus_market-0.3.0.tar.gz": python / "janus_market-0.3.0.tar.gz",
        "hugoxk-janus-dsh-0.3.0.tgz": dist / "hugoxk-janus-dsh-0.3.0.tgz",
        "MANIFEST.json": dist / "MANIFEST.json",
        "MANIFEST.sig": dist / "MANIFEST.sig",
        "SBOM.json": dist / "SBOM.json",
    }
    names = expected_assets("v0.3.0")
    assert set(names) == set(asset_paths), "fixture must cover expected_assets() exactly"
    digests = {name: _sha256(asset_paths[name].read_bytes()) for name in names}
    rows = "\n".join(f"| {name} | {digests[name]} |" for name in names)
    return {
        "tag_name": "v0.3.0",
        "draft": False,
        "published_at": "2026-12-21T16:06:51Z",
        "assets": [{"name": name} for name in names],
        "body": f"## [0.3.0]\n\n| artifact | sha256 |\n| --- | --- |\n{rows}\n\nnotes\n",
    }


def _run_publish_github_readback(tmp_path: Path, mutate=None, *, gh_exit: int = 0):
    cwd = tmp_path / "work"
    cwd.mkdir()
    dist, _assets = _release_upload_dirs(cwd)
    payload = _release_view_payload(dist)
    if mutate is not None:
        mutate(payload)
    view = tmp_path / "api-release.json"
    view.write_text(json.dumps(payload), encoding="utf-8")
    (cwd / "scripts").mkdir()
    shutil.copy2(
        ROOT / "scripts" / "check_release_assets.py",
        cwd / "scripts" / "check_release_assets.py",
    )
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "gh", READBACK_GH)
    _shim(bin_dir, "python3", PYTHON_SHIM)
    gh_log, py_log = tmp_path / "gh.log", tmp_path / "py.log"
    env = {
        **_base_env(tmp_path, bin_dir),
        "GITHUB_REPOSITORY": "HugoXK/janus",
        "GITHUB_REF_NAME": "v0.3.0",
        "FAKE_GH_LOG": str(gh_log),
        "FAKE_RELEASE_VIEW": str(view),
        "FAKE_GH_EXIT": str(gh_exit),
        "FAKE_PY_LOG": str(py_log),
        "REAL_PYTHON": sys.executable,
    }
    script = _step_run_script(
        read(".github/workflows/release.yml"), PUBLISH_GITHUB_READBACK_STEP
    )
    completed = subprocess.run(
        [BASH, "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed, gh_log, py_log


@REQUIRES_BASH
def test_the_publish_github_readback_step_accepts_a_good_release(tmp_path: Path) -> None:
    completed, gh_log, py_log = _run_publish_github_readback(tmp_path)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(gh_log) == ["api repos/HugoXK/janus/releases/tags/v0.3.0"]
    py_args = _lines(py_log)
    assert len(py_args) == 1 and "check_release_assets.py" in py_args[0]
    assert "--file release-view.json --tag v0.3.0 --dist dist" in py_args[0]
    assert "ok: release v0.3.0 matches the expected asset set" in completed.stdout


def _make_draft(payload: dict) -> None:
    payload["draft"] = True


def _drop_digest_header(payload: dict) -> None:
    payload["body"] = payload["body"].replace("| artifact | sha256 |\n", "")


def _drop_changelog_heading(payload: dict) -> None:
    payload["body"] = payload["body"].replace("## [0.3.0]", "Release notes")


def _drop_asset(name: str):
    def mutate(payload: dict) -> None:
        payload["assets"] = [a for a in payload["assets"] if a["name"] != name]

    return mutate


def _add_asset(name: str):
    def mutate(payload: dict) -> None:
        payload["assets"] = [*payload["assets"], {"name": name}]

    return mutate


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("mutate", "defect"),
    [
        pytest.param(_make_draft, "release is a draft", id="draft"),
        pytest.param(_drop_asset("SBOM.json"), "missing: SBOM.json", id="missing-asset"),
        pytest.param(_add_asset("extra.txt"), "unexpected: extra.txt", id="unexpected-asset"),
        pytest.param(_drop_digest_header, "| artifact | sha256 |", id="missing-digest-header"),
        pytest.param(_drop_changelog_heading, "## [0.3.0]", id="missing-changelog-heading"),
    ],
)
def test_the_publish_github_readback_step_refuses_a_bad_release(
    tmp_path: Path, mutate, defect: str
) -> None:
    completed, gh_log, py_log = _run_publish_github_readback(tmp_path, mutate)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert _lines(gh_log) == ["api repos/HugoXK/janus/releases/tags/v0.3.0"]
    assert len(_lines(py_log)) == 1, "checker must run to diagnose the release"
    annotations = [line for line in output.splitlines() if line.startswith("::error::")]
    assert any(defect in line for line in annotations), output


@REQUIRES_BASH
def test_the_publish_github_readback_step_stops_when_gh_api_fails(tmp_path: Path) -> None:
    completed, gh_log, py_log = _run_publish_github_readback(tmp_path, gh_exit=1)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert _lines(gh_log) == ["api repos/HugoXK/janus/releases/tags/v0.3.0"]
    assert not py_log.exists(), "checker must not run when gh api failed"
    assert "ok: release" not in output


# --- #1025: execute weekly-release.yml plan/open shell steps ---------------

WEEKLY_PLAN_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
case "$*" in *"/tags?per_page=100"*) cat "$FAKE_TAGS";; *"/releases?per_page=100"*) cat "$FAKE_RELEASES";; *"/git/ref/tags/"*) printf '{}\\n';; *"/git/tags/"*|*"/commits/"*) printf '%s\\n' "$FAKE_TAG_DATE";; *) echo "unexpected gh call: $*" >&2; exit 1;; esac
"""
WEEKLY_JQ = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_JQ_LOG"
case "$2" in .object.type) printf '%s\\n' "${FAKE_TAG_TYPE:-commit}";; .object.sha) printf '%s\\n' "${FAKE_TAG_SHA:-tag-sha}";; '.abandoned[]?.tag') "$REAL_PYTHON" -c 'import json,sys; rows=[x.get("tag","") for x in json.load(open(sys.argv[1])).get("abandoned",[])]; print("\\n".join(r for r in rows if r))' "$3";; *) echo "unexpected jq call: $*" >&2; exit 1;; esac
"""
WEEKLY_PY = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_PY_LOG"
if [ "$1" = "scripts/weekly_release.py" ]; then exec "$REAL_PYTHON" "$@" --now "$FAKE_NOW"; fi; exec "$REAL_PYTHON" "$@"
"""
WEEKLY_OPEN_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
case "$*" in "api repos/HugoXK/janus/branches/release/v0.3.0") exit "${FAKE_BRANCH_EXIT:-1}";; "pr create"*) if [ -n "${FAKE_PR_URL:-}" ]; then printf '%s\\n' "$FAKE_PR_URL"; fi; exit 0;; "pr list"*) printf '%s\\n' "${FAKE_PR_NUMBER:-456}"; exit 0;; *"/issues/"*"/labels --input -") cat > "$FAKE_LABEL_BODY"; exit 0;; *) echo "unexpected gh call: $*" >&2; exit 1;; esac
"""
WEEKLY_STEP_GIT = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_GIT_LOG"
case "$1" in config|switch|add|commit|push) exit 0;; diff) exit "${FAKE_GIT_DIFF_EXIT:-1}";; *) echo "unexpected git call: $*" >&2; exit 1;; esac
"""


def _weekly_step_script(job: str, step: str) -> str:
    return _step_run_script(job_blocks(read(".github/workflows/weekly-release.yml"))[job], step)


def _run_step(script: str, cwd: Path, env: dict[str, str]):
    return subprocess.run([BASH, "-c", script], cwd=cwd, env=env, capture_output=True, text=True, check=False)


def _write_weekly_tree(cwd: Path, version: str) -> None:
    scripts = cwd / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for name in ("weekly_release.py", "release.py"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    (cwd / "core" / "janus").mkdir(parents=True, exist_ok=True)
    (cwd / "core" / "janus" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (cwd / "pyproject.toml").write_text(f'[project]\nname = "janus-market"\nversion = "{version}"\n', encoding="utf-8")
    (cwd / "dsh-plugin").mkdir(exist_ok=True)
    payload = {"name": "janus-plugin", "version": version}
    (cwd / "dsh-plugin" / "package.json").write_text(json.dumps(payload), encoding="utf-8")
    (cwd / "dsh-plugin" / "package-lock.json").write_text(json.dumps({**payload, "packages": {"": {"version": version}}}), encoding="utf-8")
    (cwd / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n- note\n", encoding="utf-8")


def _run_weekly_plan(tmp_path: Path, *, current: str = "0.2.0", tags: tuple[str, ...] = ("v0.2.0",), tag_date: str = "2026-11-27T12:00:00Z", tag_type: str = "commit", releases: tuple[str, ...] = ("v0.2.0\tfalse\t2026-11-27T12:00:00Z",), abandoned: tuple[str, ...] = (), now: str = "2026-12-04T12:05:00Z"):
    cwd = tmp_path / "work"
    cwd.mkdir()
    _write_weekly_tree(cwd, current)
    (cwd / "docs" / "releases").mkdir(parents=True)
    (cwd / "docs" / "releases" / "abandoned.json").write_text(json.dumps({"abandoned": [{"tag": t} for t in abandoned]}), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    for name, text in (("gh", WEEKLY_PLAN_GH), ("jq", WEEKLY_JQ), ("python3", WEEKLY_PY), ("git", WEEKLY_STEP_GIT)):
        _shim(bin_dir, name, text)
    (tmp_path / "tags.txt").write_text("\n".join(tags) + "\n", encoding="utf-8")
    (tmp_path / "releases.tsv").write_text("\n".join(releases) + "\n", encoding="utf-8")
    logs = {name: tmp_path / f"{name}.log" for name in ("gh", "jq", "py")}
    output, summary = tmp_path / "output.txt", tmp_path / "summary.md"
    env = {**_base_env(tmp_path, bin_dir), "REPO": "HugoXK/janus", "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary),
           "FAKE_TAGS": str(tmp_path / "tags.txt"), "FAKE_RELEASES": str(tmp_path / "releases.tsv"), "FAKE_TAG_DATE": tag_date,
           "FAKE_TAG_TYPE": tag_type, "FAKE_TAG_SHA": "tag-sha", "FAKE_NOW": now, "FAKE_GH_LOG": str(logs["gh"]),
           "FAKE_JQ_LOG": str(logs["jq"]), "FAKE_PY_LOG": str(logs["py"]), "REAL_PYTHON": sys.executable}
    completed = _run_step(_weekly_step_script("plan", "Plan"), cwd, env)
    return completed, output, summary, logs["gh"], logs["jq"], cwd


def _run_weekly_open(tmp_path: Path, *, token: str = "open-secret", target: str = "0.3.0", current: str = "0.2.0", branch_exists: bool = False, pr_url: str = "https://github.com/HugoXK/janus/pull/456", no_changes: bool = False):
    cwd = tmp_path / "work"
    cwd.mkdir()
    _write_weekly_tree(cwd, current)
    bin_dir = tmp_path / "bin"
    for name, text in (("gh", WEEKLY_OPEN_GH), ("git", WEEKLY_STEP_GIT)):
        _shim(bin_dir, name, text)
    gh_log, git_log, label_body, output = (tmp_path / n for n in ("gh.log", "git.log", "label.json", "output.txt"))
    base = {**_base_env(tmp_path, bin_dir), "TOKEN": token, "GH_TOKEN": token, "REPO": "HugoXK/janus", "GITHUB_OUTPUT": str(output),
            "FAKE_GH_LOG": str(gh_log), "FAKE_GIT_LOG": str(git_log), "FAKE_LABEL_BODY": str(label_body)}
    credential = _run_step(_weekly_step_script("open", "Credential"), cwd, base)
    open_run = None
    if credential.returncode == 0 and output.exists() and "ready=true" in _lines(output):
        env = {**base, "VERSION": target, "REASON": "v0.2.0 shipped in an earlier UTC week, so 0.3.0 is the minor",
               "FAKE_BRANCH_EXIT": "0" if branch_exists else "1", "FAKE_PR_URL": pr_url, "FAKE_GIT_DIFF_EXIT": "0" if no_changes else "1"}
        open_run = _run_step(_weekly_step_script("open", "Open"), cwd, env)
    return credential, open_run, output, gh_log, git_log, label_body, cwd


WEEKLY_PREFLIGHT_STEP = "Preflight"
WEEKLY_PLAN_OPEN_STEPS = (
    ("plan", "Plan"),
    ("plan", WEEKLY_PREFLIGHT_STEP),
    ("open", "Credential"),
    ("open", "Open"),
)


def test_the_weekly_plan_and_open_scripts_start_with_shell_strictness() -> None:
    for job, step in WEEKLY_PLAN_OPEN_STEPS:
        assert _shell_strictness_problems(_weekly_step_script(job, step)) == [], (job, step)


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("case", "rc", "expected"),
    [
        pytest.param({"tag_type": "tag"}, 0, ["should=true", "bump=minor", "version=0.3.0", "reason=v0.2.0 shipped in an earlier UTC week, so 0.3.0 is the minor", "## Weekly release plan", "next version: `0.3.0`", "api repos/HugoXK/janus/git/ref/tags/v0.2.0", "api repos/HugoXK/janus/git/tags/tag-sha --jq .tagger.date"], id="due"),
        pytest.param({"tag_date": "2026-12-04T12:05:00Z", "now": "2026-12-04T13:00:00Z", "releases": ("v0.2.0\tfalse\t2026-12-04T12:05:00Z",)}, 0, ["should=false", "reason=slot-shipped"], id="slot-shipped"),
        pytest.param({"releases": ("v0.2.0\ttrue\t2026-11-27T12:00:00Z",)}, 1, ["::error::unreleased-tag", "should=false"], id="unreleased-tag"),
        pytest.param({"current": "0.3.0"}, 1, ["::error::version-files-mismatch"], id="version-files-mismatch"),
        pytest.param({"tags": ("v01.2.3",), "current": "1.2.3", "releases": ("v01.2.3\tfalse\t2026-11-27T12:00:00Z",)}, 1, ["::error::invalid-tag"], id="invalid-tag"),
        pytest.param({"tag_date": ""}, 1, ["::error::unknown-tag-date"], id="unknown-tag-date"),
        pytest.param({"current": "next"}, 1, ["::error::invalid-current"], id="invalid-current"),
        pytest.param({"current": "0.10.0", "tags": ("v0.9.0", "v0.10.0", "v0.10.0-alpha.1", "v0.2.0"), "releases": ("v0.9.0\tfalse\t2026-11-20T12:00:00Z", "v0.10.0\tfalse\t2026-11-27T12:00:00Z", "v0.10.0-alpha.1\tfalse\t2026-11-27T12:00:00Z", "v0.2.0\tfalse\t2026-11-13T12:00:00Z")}, 0, ["version=0.11.0", "bump=minor", "reason=v0.10.0 shipped in an earlier UTC week, so 0.11.0 is the minor", "api repos/HugoXK/janus/git/ref/tags/v0.10.0"], id="highest-numeric"),
        pytest.param({"current": "0.10.0-alpha.1", "tags": ("v0.10.0-alpha.1", "v0.9.0"), "releases": ("v0.10.0-alpha.1\tfalse\t2026-11-27T12:00:00Z", "v0.9.0\tfalse\t2026-11-20T12:00:00Z")}, 0, ["version=0.10.0", "bump=release", "reason=release v0.10.0-alpha.1 as 0.10.0"], id="pre-release-below-release"),
        pytest.param({"current": "0.3.0", "tags": ("v0.3.0", "v0.2.0"), "releases": ("v0.3.0\ttrue\t2026-11-27T12:00:00Z", "v0.2.0\tfalse\t2026-11-20T12:00:00Z"), "abandoned": ("v0.3.0",)}, 0, ["should=true", "version=0.4.0", "carries past v0.3.0", "docs/releases/abandoned.json"], id="release-feed-and-abandoned-ledger"),
    ],
)
def test_the_weekly_plan_step_executes_its_outcomes(tmp_path: Path, case: dict, rc: int, expected: list[str]) -> None:
    completed, output, summary, gh_log, jq_log, _cwd = _run_weekly_plan(tmp_path, **case)
    text = completed.stdout + completed.stderr
    assert completed.returncode == rc, text
    summary_text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    haystack = text + output.read_text(encoding="utf-8") + summary_text + "\n".join(_lines(gh_log) + _lines(jq_log))
    for needle in expected:
        assert needle in haystack, (needle, text)


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("case", "open_rc", "needles"),
    [
        pytest.param({"token": ""}, None, [], id="missing-token-skip"),
        pytest.param({"branch_exists": True}, 0, ["already exists; the release pull request is already open or awaiting merge"], id="existing-branch-noop"),
        pytest.param({"no_changes": True}, 1, ["the plan said v0.3.0 but the write changed nothing"], id="bump-changed-nothing"),
    ],
)
def test_the_weekly_open_job_skips_or_refuses(tmp_path: Path, case: dict, open_rc, needles: list[str]) -> None:
    credential, open_run, output, gh_log, git_log, _label, cwd = _run_weekly_open(tmp_path, **case)
    credential_text = credential.stdout + credential.stderr
    output_text = output.read_text(encoding="utf-8")
    assert credential.returncode == 0, credential_text
    if open_rc is None:
        assert "ready=false" in output_text and "::notice::RELEASE_OPEN_TOKEN is not configured" in credential_text
        assert open_run is None and not gh_log.exists() and not git_log.exists()
        assert 'version = "0.2.0"' in (cwd / "pyproject.toml").read_text(encoding="utf-8")
        return
    assert open_run is not None
    text = open_run.stdout + open_run.stderr
    assert "ready=true" in output_text and open_run.returncode == open_rc, text
    for needle in needles:
        assert needle in text, (needle, text)
    if open_rc == 0:
        assert _lines(gh_log) == ["api repos/HugoXK/janus/branches/release/v0.3.0"] and _lines(git_log) == []
    else:
        assert not any(call.startswith(("commit ", "push ")) for call in _lines(git_log))


@REQUIRES_BASH
@pytest.mark.parametrize("pr_url", ["https://github.com/HugoXK/janus/pull/456", ""], ids=["pr-url", "fallback-pr-list"])
def test_the_weekly_open_step_bumps_commits_pushes_opens_and_labels(tmp_path: Path, pr_url: str) -> None:
    credential, completed, output, gh_log, git_log, label_body, cwd = _run_weekly_open(tmp_path, pr_url=pr_url)
    text = completed.stdout + completed.stderr
    assert credential.returncode == 0 and "ready=true" in _lines(output), text
    assert completed.returncode == 0 and "opened #456" in completed.stdout, text
    for name, needle in (("pyproject.toml", 'version = "0.3.0"'), ("core/janus/__init__.py", '__version__ = "0.3.0"'), ("CHANGELOG.md", "## [0.3.0]"), ("CHANGELOG.md", "Release v0.3.0")):
        assert needle in (cwd / name).read_text(encoding="utf-8"), name
    package = json.loads((cwd / "dsh-plugin/package.json").read_text(encoding="utf-8"))
    lock = json.loads((cwd / "dsh-plugin/package-lock.json").read_text(encoding="utf-8"))
    assert package["version"] == lock["version"] == lock["packages"][""]["version"] == "0.3.0"
    git_calls = _lines(git_log)
    assert "switch -c release/v0.3.0" in git_calls and "push origin release/v0.3.0" in git_calls
    assert any(call.startswith("commit -m release: v0.3.0 -m ") for call in git_calls)
    gh_calls = _lines(gh_log)
    assert gh_calls[0] == "api repos/HugoXK/janus/branches/release/v0.3.0"
    assert any(call.startswith("pr create ") for call in gh_calls)
    if pr_url:
        assert not any(call.startswith("pr list") for call in gh_calls)
    else:
        assert any(call.startswith("pr list --repo HugoXK/janus --head release/v0.3.0") for call in gh_calls)
    assert "api -X POST repos/HugoXK/janus/issues/456/labels --input -" in gh_calls
    assert json.loads(label_body.read_text(encoding="utf-8")) == {"labels": ["area:ci", "needs-review"]}


# --- #1053: execute weekly-release.yml plan-job Preflight step ---------------
# The Preflight step runs before a weekly release is planned. Execute it as
# written under bash in a temp root with a fake `uv` shim that records cwd and
# argv and can fail at each position: a reordering, a dropped flag, a wrong
# test path or a swallowed failure fails here.

WEEKLY_PREFLIGHT_INVOCATIONS = (
    "uv sync --locked --extra dev",
    "uv run ruff check .",
    "uv run pytest -q",
    "uv run python tests/test_weekly_release.py",
)
WEEKLY_PREFLIGHT_UV_SHIM = """\
#!/usr/bin/env bash
printf '%s\\t%s\\n' "$PWD" "$*" >> "$FAKE_UV_LOG"
if [ -n "${FAKE_FAIL_INVOCATION-}" ] && [ "uv $*" = "$FAKE_FAIL_INVOCATION" ]; then
  echo "fake uv: failing uv $*" >&2
  exit "${FAKE_FAIL_EXIT:-1}"
fi
exit 0
"""


def _run_weekly_preflight(
    tmp_path: Path,
    *,
    fail_invocation: str | None = None,
    fail_exit: int = 9,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    script = _weekly_step_script("plan", WEEKLY_PREFLIGHT_STEP)
    root = tmp_path / "root"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    log = tmp_path / "uv.log"
    _shim(bin_dir, "uv", WEEKLY_PREFLIGHT_UV_SHIM)
    env = _base_env(tmp_path, bin_dir)
    env["FAKE_UV_LOG"] = str(log)
    if fail_invocation is not None:
        env["FAKE_FAIL_INVOCATION"] = fail_invocation
        env["FAKE_FAIL_EXIT"] = str(fail_exit)
    completed = subprocess.run(
        [BASH, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False
    )
    return completed, root, log


@REQUIRES_BASH
def test_the_weekly_preflight_step_runs_exact_argv_in_order_at_the_repo_root(
    tmp_path: Path,
) -> None:
    completed, root, log = _run_weekly_preflight(tmp_path)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    rows = [line.split("\t", 1) for line in _lines(log)]
    assert [f"uv {argv}" for _pwd, argv in rows] == list(WEEKLY_PREFLIGHT_INVOCATIONS)
    for pwd, argv in rows:
        assert Path(pwd).resolve() == root.resolve(), argv


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("failed_index", "failure_rc"),
    [(0, 3), (1, 4), (2, 5), (3, 6)],
    ids=["sync", "ruff", "pytest", "weekly-tests"],
)
def test_a_failed_weekly_preflight_command_stops_before_later_commands(
    tmp_path: Path, failed_index: int, failure_rc: int
) -> None:
    completed, _root, log = _run_weekly_preflight(
        tmp_path,
        fail_invocation=WEEKLY_PREFLIGHT_INVOCATIONS[failed_index],
        fail_exit=failure_rc,
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode == failure_rc, output
    rows = [line.split("\t", 1) for line in _lines(log)]
    assert [f"uv {argv}" for _pwd, argv in rows] == list(
        WEEKLY_PREFLIGHT_INVOCATIONS[: failed_index + 1]
    )


def test_each_weekly_preflight_strictness_mutation_is_caught() -> None:
    replacements = {
        "line-removed": None,
        "-e-removed": "set -uo pipefail",
        "-u-removed": "set -eo pipefail",
        "-o-pipefail-removed": "set -eu",
    }
    assert ("plan", WEEKLY_PREFLIGHT_STEP) in WEEKLY_PLAN_OPEN_STEPS
    script = _weekly_step_script("plan", WEEKLY_PREFLIGHT_STEP)
    assert script.startswith(SHELL_STRICTNESS + "\n")
    rest = script[len(SHELL_STRICTNESS) + 1 :]
    for label, replacement in replacements.items():
        mutated = rest if replacement is None else replacement + "\n" + rest
        assert _shell_strictness_problems(mutated) != [], label


# --- #1041: execute publish-release-notes step and pin upload globs ---------
# The publish-github job renders the notes with scripts/release_notes.py and
# hands softprops/action-gh-release a glob list. Execute the real step against
# a real fixture dist/ so argv or environment drift fails here, and expand the
# upload globs against the same expected asset set the offline checker uses, so
# the upload list cannot silently drift from expected_assets().

RELEASE_NOTES_TEXT = """# Changelog

## [Unreleased]

## [0.3.0] - 2026-12-21

### Fixed

- release: the notes step renders this section after the digest table.

## [0.2.0] - 2026-11-30

- old release notes.
"""

_RELEASE_NOTES_FILES = {
    "dist/SBOM.json": b'{"spdxVersion": "SPDX-2.3"}\n',
    "dist/hugoxk-janus-dsh-0.3.0.tgz": b"plugin tarball bytes",
    "dist/python/janus_market-0.3.0-py3-none-any.whl": b"wheel bytes",
    "dist/python/janus_market-0.3.0.tar.gz": b"sdist bytes",
}
_RELEASE_NOTES_SCRIPTS = (
    "release_notes.py",
    "release.py",
    "check_release_assets.py",
    "verify_release_upload.py",
)


def _release_notes_manifest() -> bytes:
    import hashlib

    artifacts = [
        {
            "bytes": len(data),
            "path": path.removeprefix("dist/"),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        for path, data in sorted(_RELEASE_NOTES_FILES.items())
    ]
    payload = {
        "manifest_version": 1,
        "sbom": {
            "path": "SBOM.json",
            "sha256": hashlib.sha256(_RELEASE_NOTES_FILES["dist/SBOM.json"]).hexdigest(),
        },
        "versions": {"npm": "0.3.0", "python": "0.3.0", "schema": "6", "tag": "v0.3.0"},
        "artifacts": artifacts,
    }
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()


def _write_release_notes_tree(
    root: Path, *, changelog: str = RELEASE_NOTES_TEXT, include_dist: bool = True
) -> None:
    if include_dist:
        for relative, data in _RELEASE_NOTES_FILES.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (root / "dist" / "MANIFEST.json").write_bytes(_release_notes_manifest())
        (root / "dist" / "MANIFEST.sig").write_bytes(
            b'{"algorithm": "hmac-sha256", "key_id": "default"}\n'
        )
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    scripts = root / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for name in _RELEASE_NOTES_SCRIPTS:
        shutil.copy2(ROOT / "scripts" / name, scripts / name)


def _run_release_notes_step(root: Path) -> subprocess.CompletedProcess[str]:
    script = _step_run_script(read(".github/workflows/release.yml"), PUBLISH_GITHUB_RELEASE_STEP)
    env = {**_base_env(root, root / "bin"), "GITHUB_REF_NAME": "v0.3.0"}
    return subprocess.run(
        [BASH, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False
    )


def _github_release_with(workflow: str) -> dict[str, object]:
    """Parse the ``with:`` inputs of the softprops/action-gh-release step."""

    lines = workflow.splitlines()
    step = next(
        i for i, line in enumerate(lines) if line.strip().startswith("- uses: softprops/action-gh-release@")
    )
    step_indent = len(lines[step]) - len(lines[step].lstrip())
    end = next(
        (
            i
            for i in range(step + 1, len(lines))
            if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= step_indent
        ),
        len(lines),
    )
    with_line = next(i for i in range(step + 1, end) if lines[i].strip() == "with:")
    with_indent = len(lines[with_line]) - len(lines[with_line].lstrip())
    inputs: dict[str, object] = {}
    i = with_line + 1
    while i < end:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= with_indent:
            break
        if line.strip() == "files: |":
            files: list[str] = []
            j = i + 1
            while j < end and (
                not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > indent
            ):
                if lines[j].strip():
                    files.append(lines[j].strip())
                j += 1
            inputs["files"] = files
            i = j
            continue
        key, _, value = line.strip().partition(":")
        inputs[key] = value.strip()
        i += 1
    return inputs


@REQUIRES_BASH
def test_the_publish_release_notes_step_writes_and_prints_the_notes(tmp_path: Path) -> None:
    import hashlib

    root = tmp_path / "root"
    root.mkdir()
    _write_release_notes_tree(root)
    completed = _run_release_notes_step(root)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    notes_path = root / "release-notes.md"
    assert notes_path.is_file(), output
    notes = notes_path.read_text(encoding="utf-8")
    assert completed.stdout == notes
    assert notes.startswith("## Janus v0.3.0\n")
    assert notes.count("| artifact | sha256 |") == 1
    for relative, data in sorted(_RELEASE_NOTES_FILES.items()):
        digest = hashlib.sha256(data).hexdigest()
        assert f"| {Path(relative).name} | {digest} |" in notes, relative
    for name in ("MANIFEST.json", "MANIFEST.sig"):
        digest = hashlib.sha256((root / "dist" / name).read_bytes()).hexdigest()
        assert f"| {name} | {digest} |" in notes, name
    assert "## [0.3.0] - 2026-12-21" in notes
    assert "- release: the notes step renders this section after the digest table." in notes
    assert "## [0.2.0]" not in notes


@REQUIRES_BASH
@pytest.mark.parametrize("case", ["missing-changelog-section", "missing-dist"])
def test_a_bad_publish_release_notes_input_fails_the_step(tmp_path: Path, case: str) -> None:
    root = tmp_path / case
    root.mkdir()
    if case == "missing-changelog-section":
        _write_release_notes_tree(
            root, changelog="# Changelog\n\n## [Unreleased]\n\n- not released yet\n"
        )
    else:
        _write_release_notes_tree(root, include_dist=False)
    completed = _run_release_notes_step(root)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert "release notes failed" in completed.stderr
    assert not (root / "release-notes.md").exists()


def test_the_github_release_upload_globs_cover_the_expected_assets_exactly() -> None:
    from fnmatch import fnmatchcase

    from scripts.check_release_assets import expected_assets

    inputs = _github_release_with(read(".github/workflows/release.yml"))
    assert inputs.get("body_path") == "release-notes.md"
    files = inputs.get("files")
    assert isinstance(files, list) and files
    dist_paths = sorted([*_RELEASE_NOTES_FILES, "dist/MANIFEST.json", "dist/MANIFEST.sig"])
    uploaded: list[str] = []
    for entry in files:
        assert entry.startswith("dist/"), entry
        matched = [path for path in dist_paths if fnmatchcase(path, entry)]
        assert matched, f"upload entry {entry!r} matches no expected artifact"
        uploaded.extend(Path(path).name for path in matched)
    assert sorted(uploaded) == sorted(expected_assets("v0.3.0"))


# --- #1045: execute the release.yml gate-job steps ---------------------------
# The `gate` job's five steps are the last stop before any build or publish.
# Execute each extracted step under bash in a temp root with fake `python3` and
# `gh` shims so a dropped flag, a leaked changelog stdout, an inverted refusal
# or a swallowed exit code fails here, and pin their `set -euo pipefail` lines.

GATE_TAG_STEP = "the tag must match the version files"
GATE_CHANGELOG_STEP = "the changelog must name this tag's version"
GATE_PYPI_CLAIMS_STEP = "print the PyPI trusted-publisher claims"
GATE_MISMATCH_STEP = "a mismatched tag is refused (dry run)"
GATE_TESTS_OK_STEP = "tests-ok must already be green on this commit"
GATE_STRICTNESS_STEPS = (
    GATE_TAG_STEP,
    GATE_CHANGELOG_STEP,
    GATE_PYPI_CLAIMS_STEP,
    GATE_MISMATCH_STEP,
    GATE_TESTS_OK_STEP,
)

GATE_PYTHON_SHIM = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_PY_LOG"
printf 'GH_REPO=%s\\n' "${GH_REPO-}" >> "$FAKE_PY_ENV_LOG"
printf 'GH_TOKEN=%s\\n' "${GH_TOKEN:+set}" >> "$FAKE_PY_ENV_LOG"
echo "fake-python: $*"
exit "${FAKE_PY_EXIT:-0}"
"""

_GITHUB_CONTEXT = {
    "github.repository": "HugoXK/janus",
    "github.token": "step-token",
}


def _step_env(workflow: str, step_name: str) -> dict[str, str]:
    """Return the ``env:`` mapping declared on ``step_name``."""

    lines = workflow.splitlines()
    step = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {step_name}")
    step_indent = len(lines[step]) - len(lines[step].lstrip())
    end = next(
        (
            i
            for i in range(step + 1, len(lines))
            if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= step_indent
        ),
        len(lines),
    )
    env_line = next((i for i in range(step + 1, end) if lines[i].strip() == "env:"), None)
    env: dict[str, str] = {}
    if env_line is None:
        return env
    env_indent = len(lines[env_line]) - len(lines[env_line].lstrip())
    for line in lines[env_line + 1 : end]:
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) <= env_indent:
            break
        key, _, value = line.strip().partition(":")
        env[key] = value.strip()
    return env


def _expand_step_env(env: dict[str, str]) -> dict[str, str]:
    """Substitute the small subset of ``${{ github.* }}`` the gate step uses."""

    expanded: dict[str, str] = {}
    for key, value in env.items():
        for expression, replacement in _GITHUB_CONTEXT.items():
            value = value.replace("${{ " + expression + " }}", replacement)
        expanded[key] = value
    return expanded


def _run_gate_step(
    tmp_path: Path,
    step_name: str,
    *,
    github_ref_name: str | None = "v0.3.0",
    fake_exit: int = 0,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    workflow = read(".github/workflows/release.yml")
    script = _step_run_script(workflow, step_name)
    root = tmp_path / "root"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "python3", GATE_PYTHON_SHIM)
    _shim(bin_dir, "gh", GATE_GH)
    py_log = tmp_path / "py.log"
    py_env_log = tmp_path / "py-env.log"
    gh_log = tmp_path / "gh.log"
    env = _base_env(tmp_path, bin_dir)
    env.pop("GH_REPO", None)
    env.pop("GH_TOKEN", None)
    env.update(_expand_step_env(_step_env(workflow, step_name)))
    env.update(
        {
            "GITHUB_SHA": HEAD,
            "FAKE_PY_LOG": str(py_log),
            "FAKE_PY_ENV_LOG": str(py_env_log),
            "FAKE_GH_LOG": str(gh_log),
            "FAKE_PY_EXIT": str(fake_exit),
        }
    )
    if github_ref_name is None:
        env.pop("GITHUB_REF_NAME", None)
    else:
        env["GITHUB_REF_NAME"] = github_ref_name
    completed = subprocess.run(
        [BASH, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False
    )
    return completed, py_log, py_env_log


def test_the_gate_step_scripts_start_with_shell_strictness() -> None:
    workflow = read(".github/workflows/release.yml")
    for step in GATE_STRICTNESS_STEPS:
        script = _step_run_script(workflow, step)
        assert _shell_strictness_problems(script) == [], step


def test_each_gate_shell_strictness_mutation_is_caught() -> None:
    replacements = {
        "line-removed": None,
        "-e-removed": "set -uo pipefail",
        "-u-removed": "set -eo pipefail",
        "-o-pipefail-removed": "set -eu",
    }
    workflow = read(".github/workflows/release.yml")
    for step in GATE_STRICTNESS_STEPS:
        script = _step_run_script(workflow, step)
        assert script.startswith(SHELL_STRICTNESS + "\n"), step
        rest = script[len(SHELL_STRICTNESS) + 1 :]
        for label, replacement in replacements.items():
            mutated = rest if replacement is None else replacement + "\n" + rest
            assert _shell_strictness_problems(mutated) != [], (step, label)


@REQUIRES_BASH
def test_the_tag_gate_step_passes_the_stripped_expect_tag(tmp_path: Path) -> None:
    completed, py_log, _ = _run_gate_step(tmp_path, GATE_TAG_STEP)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(py_log) == ["scripts/release.py --root . --expect-tag 0.3.0"]
    assert completed.stdout == "fake-python: scripts/release.py --root . --expect-tag 0.3.0\n"


@REQUIRES_BASH
def test_the_changelog_gate_step_suppresses_changelog_stdout(tmp_path: Path) -> None:
    completed, py_log, _ = _run_gate_step(tmp_path, GATE_CHANGELOG_STEP)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(py_log) == ["scripts/release.py --root . --changelog-section 0.3.0"]
    assert completed.stdout == "", "the changelog section must not reach the log"


@REQUIRES_BASH
def test_the_pypi_claims_gate_step_keeps_the_v_prefixed_tag(tmp_path: Path) -> None:
    completed, py_log, _ = _run_gate_step(tmp_path, GATE_PYPI_CLAIMS_STEP)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(py_log) == ["scripts/release.py --root . --pypi-claims --tag v0.3.0"]
    assert (
        completed.stdout
        == "fake-python: scripts/release.py --root . --pypi-claims --tag v0.3.0\n"
    )


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("fake_exit", "fake_accepts"),
    [(2, False), (0, True)],
    ids=["refused-passes", "accepted-fails"],
)
def test_the_mismatch_gate_step_passes_only_when_python_refuses(
    tmp_path: Path, fake_exit: int, fake_accepts: bool
) -> None:
    completed, py_log, _ = _run_gate_step(tmp_path, GATE_MISMATCH_STEP, fake_exit=fake_exit)
    output = completed.stdout + completed.stderr

    assert _lines(py_log) == ["scripts/release.py --root . --expect-tag 0.0.0-not-a-release"]
    if fake_accepts:
        assert completed.returncode != 0, output
        assert "::error::release.py accepted a mismatched tag" in output
    else:
        assert completed.returncode == 0, output
        assert "mismatched tag refused as expected" in output
        assert "::error::" not in output
# --- #1047: execute release.yml stage-pypi and manifest steps ----------------
# The release job moves the wheel and sdist into dist/python before building
# and signing the manifest. Both steps run as written under bash with fake
# `python3` and `uv` shims: a dropped flag, a wrong --dist parent directory, a
# reversed order or a swallowed failure fails here.

STAGE_PYPI_STEP = "give PyPI a distributions-only directory"
RELEASE_MANIFEST_STEP = "build the manifest to sign"
STAGE_PYPI_ARGV = "scripts/release.py --stage-pypi dist/python"
RELEASE_MANIFEST_ARGV = "janus release manifest --dist dist --out dist/MANIFEST.json"
EXECUTED_STRICTNESS_STEPS += (STAGE_PYPI_STEP, RELEASE_MANIFEST_STEP)

STAGE_MANIFEST_PYTHON_SHIM = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_RELEASE_STEP_LOG"
printf 'python3\\t%s\\t%s\\n' "$PWD" "$*" >> "$FAKE_RELEASE_STEP_TRACE"
if [ "${FAKE_STAGE_EXIT:-0}" != "0" ]; then
  exit "$FAKE_STAGE_EXIT"
fi
mkdir -p dist/python
"""

STAGE_MANIFEST_UV_SHIM = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_RELEASE_STEP_LOG"
printf 'uv\\t%s\\t%s\\n' "$PWD" "$*" >> "$FAKE_RELEASE_STEP_TRACE"
if [ "${FAKE_MANIFEST_EXIT:-0}" != "0" ]; then
  exit "$FAKE_MANIFEST_EXIT"
fi
"""


def _run_release_stage_manifest_steps(
    tmp_path: Path, *, stage_exit: int = 0, manifest_exit: int = 0
):
    workflow = read(".github/workflows/release.yml")
    release = job_blocks(workflow)["release"]
    assert release.index(f"- name: {STAGE_PYPI_STEP}") < release.index(
        f"- name: {RELEASE_MANIFEST_STEP}"
    ), "stage-pypi must run before the manifest step in the release job"
    stage_script = _step_run_script(workflow, STAGE_PYPI_STEP)
    manifest_script = _step_run_script(workflow, RELEASE_MANIFEST_STEP)
    cwd = tmp_path / "work"
    cwd.mkdir()
    (cwd / "dist").mkdir()
    bin_dir = tmp_path / "bin"
    _shim(bin_dir, "python3", STAGE_MANIFEST_PYTHON_SHIM)
    _shim(bin_dir, "uv", STAGE_MANIFEST_UV_SHIM)
    log = tmp_path / "release-steps.log"
    trace = tmp_path / "release-steps.trace"
    env = {
        **_base_env(tmp_path, bin_dir),
        "FAKE_RELEASE_STEP_LOG": str(log),
        "FAKE_RELEASE_STEP_TRACE": str(trace),
        "FAKE_STAGE_EXIT": str(stage_exit),
        "FAKE_MANIFEST_EXIT": str(manifest_exit),
    }
    # Each workflow step runs in its own shell; the runner stops the job at the
    # first non-zero step, so the manifest step only runs after staging passes.
    completed = subprocess.run(
        [BASH, "-c", stage_script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode == 0:
        completed = subprocess.run(
            [BASH, "-c", manifest_script],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    return completed, log, trace, cwd


@REQUIRES_BASH
def test_the_release_job_stages_pypi_before_building_the_manifest_in_order(
    tmp_path: Path,
) -> None:
    completed, log, trace, cwd = _run_release_stage_manifest_steps(tmp_path)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(log) == [STAGE_PYPI_ARGV, f"run {RELEASE_MANIFEST_ARGV}"]
    assert _lines(trace) == [
        f"python3\t{cwd.resolve()}\t{STAGE_PYPI_ARGV}",
        f"uv\t{cwd.resolve()}\trun {RELEASE_MANIFEST_ARGV}",
    ]
    manifest_tokens = _lines(log)[1].split()
    manifest_dist = manifest_tokens[manifest_tokens.index("--dist") + 1]
    assert manifest_dist == "dist"
    assert manifest_dist != "dist/python"
    assert manifest_tokens[manifest_tokens.index("--out") + 1] == "dist/MANIFEST.json"
    assert (cwd / "dist" / "python").is_dir(), "the distributions moved into dist/python"


@REQUIRES_BASH
def test_a_failed_staging_step_stops_the_job_before_the_manifest_step(tmp_path: Path) -> None:
    completed, log, _trace, cwd = _run_release_stage_manifest_steps(tmp_path, stage_exit=7)

    assert completed.returncode == 7, completed.stdout + completed.stderr
    assert _lines(log) == [STAGE_PYPI_ARGV]
    assert not (cwd / "dist" / "python").exists()
    assert not (cwd / "dist" / "MANIFEST.json").exists()


@REQUIRES_BASH
def test_a_failed_manifest_step_fails_the_job(tmp_path: Path) -> None:
    completed, log, _trace, cwd = _run_release_stage_manifest_steps(tmp_path, manifest_exit=9)

    assert completed.returncode == 9, completed.stdout + completed.stderr
    assert _lines(log) == [STAGE_PYPI_ARGV, f"run {RELEASE_MANIFEST_ARGV}"]
    assert (cwd / "dist" / "python").is_dir()


def test_both_release_stage_manifest_steps_are_in_the_strictness_registry() -> None:
    workflow = read(".github/workflows/release.yml")
    for step in (STAGE_PYPI_STEP, RELEASE_MANIFEST_STEP):
        assert step in EXECUTED_STRICTNESS_STEPS
        assert _shell_strictness_problems(_step_run_script(workflow, step)) == [], step


# --- #1042: execute release.yml sign step with a fake python3 shim ---------

SIGN_KEY = "unit-test-signing-key-5c1e9a7d3b6f2e8041c8a9d7e2f0b6a4"
SIGN_ARGV = (
    "-I scripts/sign-manifest.py --dist dist --manifest dist/MANIFEST.json "
    "--sig dist/MANIFEST.sig --expect-tag 0.3.0 --sign"
)


def _sign_tree(cwd: Path) -> None:
    for relative in ("scripts/sign-manifest.py", "core/janus/__init__.py", "core/janus/release_sign.py"):
        target = cwd / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)


def _run_sign_step(tmp_path: Path, *, key: str | None = SIGN_KEY, mutate=None):
    cwd = tmp_path / "work"
    cwd.mkdir()
    _sign_tree(cwd)
    _release_upload_dirs(cwd)
    (cwd / "dist" / "MANIFEST.sig").unlink()
    if mutate is not None:
        mutate(cwd)
    bin_dir = tmp_path / "bin"
    log = tmp_path / "py.log"
    _shim(bin_dir, "python3", PYTHON_SHIM)
    env = {
        **_base_env(tmp_path, bin_dir),
        "GITHUB_REF_NAME": "v0.3.0",
        "REAL_PYTHON": sys.executable,
        "FAKE_PY_LOG": str(log),
    }
    env.pop("JANUS_RELEASE_KEY", None)
    if key is not None:
        env["JANUS_RELEASE_KEY"] = key
    script = _step_run_script(read(".github/workflows/release.yml"), SIGN_VERIFY_STEP)
    completed = subprocess.run(
        [BASH, "-c", script], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    return completed, cwd, log


@REQUIRES_BASH
def test_the_sign_step_runs_the_isolated_interpreter_and_never_logs_the_key(
    tmp_path: Path,
) -> None:
    completed, cwd, log = _run_sign_step(tmp_path)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(log) == [SIGN_ARGV]
    signature = cwd / "dist" / "MANIFEST.sig"
    assert signature.is_file()
    envelope = json.loads(signature.read_text(encoding="utf-8"))
    assert envelope["algorithm"] == "hmac-sha256" and len(envelope["digest"]) == 64
    assert SIGN_KEY not in output and SIGN_KEY not in signature.read_text(encoding="utf-8")
    assert "ok: MANIFEST.sig signs MANIFEST.json" in completed.stdout


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("step", "expected_argv"),
    [
        (GATE_TAG_STEP, "scripts/release.py --root . --expect-tag 0.3.0"),
        (GATE_CHANGELOG_STEP, "scripts/release.py --root . --changelog-section 0.3.0"),
        (GATE_PYPI_CLAIMS_STEP, "scripts/release.py --root . --pypi-claims --tag v0.3.0"),
        (GATE_TESTS_OK_STEP, f".github/scripts/merge_gate.py --tests-ok {HEAD}"),
    ],
)
def test_each_gate_step_fails_when_its_command_exits_non_zero(
    tmp_path: Path, step: str, expected_argv: str
) -> None:
    completed, py_log, _ = _run_gate_step(tmp_path, step, fake_exit=7)
    output = completed.stdout + completed.stderr

    assert _lines(py_log) == [expected_argv]
    assert completed.returncode != 0, output


@REQUIRES_BASH
def test_the_tests_ok_gate_step_gets_the_repo_and_token_env(tmp_path: Path) -> None:
    workflow = read(".github/workflows/release.yml")
    step_env = _step_env(workflow, GATE_TESTS_OK_STEP)
    assert step_env.get("GH_REPO") == "${{ github.repository }}"
    assert step_env.get("GH_TOKEN") == "${{ github.token }}"

    completed, py_log, py_env_log = _run_gate_step(tmp_path, GATE_TESTS_OK_STEP)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(py_log) == [f".github/scripts/merge_gate.py --tests-ok {HEAD}"]
    assert _lines(py_env_log) == ["GH_REPO=HugoXK/janus", "GH_TOKEN=set"]


@REQUIRES_BASH
@pytest.mark.parametrize("step", [GATE_TAG_STEP, GATE_CHANGELOG_STEP, GATE_PYPI_CLAIMS_STEP])
def test_a_gate_tag_step_fails_without_github_ref_name(tmp_path: Path, step: str) -> None:
    completed, py_log, _ = _run_gate_step(tmp_path, step, github_ref_name=None)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert "GITHUB_REF_NAME: unbound variable" in output
    assert not py_log.exists(), "python3 must not run without GITHUB_REF_NAME"


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("fault", "needle"),
    [
        pytest.param("unset", "JANUS_RELEASE_KEY is not set", id="missing-key"),
        pytest.param(
            "tampered",
            "mismatch: python/janus_market-0.3.0-py3-none-any.whl",
            id="tampered-wheel",
        ),
    ],
)
def test_the_sign_step_fails_closed_on_a_missing_key_or_a_tampered_wheel(
    tmp_path: Path, fault: str, needle: str
) -> None:
    def tamper(cwd: Path) -> None:
        wheel = cwd / "dist" / "python" / "janus_market-0.3.0-py3-none-any.whl"
        wheel.write_bytes(wheel.read_bytes() + b"tampered")

    if fault == "unset":
        completed, cwd, _log = _run_sign_step(tmp_path, key=None)
    else:
        completed, cwd, _log = _run_sign_step(tmp_path, mutate=tamper)
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert needle in output
    assert SIGN_KEY not in output
    if fault == "unset":
        assert not (cwd / "dist" / "MANIFEST.sig").exists()


def test_the_sign_step_binds_the_key_secret_and_no_other_sign_step_does() -> None:
    workflow = read(".github/workflows/release.yml")
    job = job_blocks(workflow)["sign"]
    steps = re.split(r"(?m)^      - ", job)[1:]
    sign = [step for step in steps if step.startswith(f"name: {SIGN_VERIFY_STEP}\n")]
    assert len(sign) == 1, [step.splitlines()[0] for step in steps]
    assert "env:\n          JANUS_RELEASE_KEY: ${{ secrets.JANUS_RELEASE_KEY }}" in sign[0]
    assert all("JANUS_RELEASE_KEY" not in step for step in steps if step is not sign[0])
    assert job.count("secrets.JANUS_RELEASE_KEY") == 1

# --- #1046: execute release.yml release-job build steps ----------------------
# The four build steps are executed as written under bash in a temp root with
# fake `uv`, `npm` and `python3` shims. A dropped flag, a changed working
# directory, an unguarded `npm ci` failure or a swallowed exit code fails here,
# and all four carry a pinned `set -euo pipefail` line.

RELEASE_BUILD_STEPS = (
    RELEASE_EXPECT_TAG_STEP,
    RELEASE_UV_BUILD_STEP,
    RELEASE_NPM_PACK_STEP,
    RELEASE_SBOM_STEP,
)

RELEASE_BUILD_SHIM = """\
#!/usr/bin/env bash
printf '%s\\t%s\\t%s\\n' "$(basename "$0")" "$PWD" "$*" >> "$FAKE_BUILD_LOG"
if [ "$(basename "$0")" = "npm" ] && [ "${1-}" = "ci" ] && [ "${FAKE_NPM_CI_EXIT:-0}" != "0" ]; then
  exit "$FAKE_NPM_CI_EXIT"
fi
if [ "$(basename "$0")" = "npm" ] && [ "${1-}" = "pack" ]; then
  exit "${FAKE_NPM_PACK_EXIT:-0}"
fi
exit "${FAKE_BUILD_EXIT:-0}"
"""


def _step_working_directory(workflow: str, step_name: str) -> str | None:
    """Return the ``working-directory:`` declared on ``step_name``, if any."""

    lines = workflow.splitlines()
    step = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {step_name}")
    step_indent = len(lines[step]) - len(lines[step].lstrip())
    end = next(
        (
            i
            for i in range(step + 1, len(lines))
            if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= step_indent
        ),
        len(lines),
    )
    for line in lines[step + 1 : end]:
        if line.strip().startswith("working-directory:"):
            return line.split(":", 1)[1].strip()
    return None


def _run_release_build_step(
    tmp_path: Path,
    step_name: str,
    *,
    github_ref_name: str | None = "v0.3.0",
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    workflow = read(".github/workflows/release.yml")
    script = _step_run_script(workflow, step_name)
    root = tmp_path / "root"
    (root / "dsh-plugin").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "dist").mkdir()
    bin_dir = tmp_path / "bin"
    log = tmp_path / "build.log"
    for tool in ("python3", "uv", "npm"):
        _shim(bin_dir, tool, RELEASE_BUILD_SHIM)
    env = _base_env(tmp_path, bin_dir)
    env.pop("GITHUB_REF_NAME", None)
    if github_ref_name is not None:
        env["GITHUB_REF_NAME"] = github_ref_name
    env.update(_expand_step_env(_step_env(workflow, step_name)))
    env["FAKE_BUILD_LOG"] = str(log)
    if extra_env:
        env.update(extra_env)
    working_directory = _step_working_directory(workflow, step_name)
    cwd = root / working_directory if working_directory else root
    completed = subprocess.run(
        [BASH, "-c", script], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    return completed, root, log


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (
            RELEASE_EXPECT_TAG_STEP,
            ["python3\t{root}\tscripts/release.py --root . --expect-tag 0.3.0"],
        ),
        (RELEASE_UV_BUILD_STEP, ["uv\t{root}\tbuild"]),
        (
            RELEASE_NPM_PACK_STEP,
            [
                "npm\t{plugin}\tci",
                "npm\t{plugin}\tpack --pack-destination ../dist",
            ],
        ),
        (
            RELEASE_SBOM_STEP,
            [
                "uv\t{root}\trun python scripts/generate_sbom.py "
                "--python-lock uv.lock --output dist/SBOM.json"
            ],
        ),
    ],
    ids=[
        "expect-tag",
        "uv-build",
        "npm-ci-and-pack",
        "generate-sbom",
    ],
)
def test_the_release_build_steps_run_exact_argv_in_exact_cwd(
    tmp_path: Path, step: str, expected: list[str]
) -> None:
    completed, root, log = _run_release_build_step(tmp_path, step)
    output = completed.stdout + completed.stderr

    assert completed.returncode == 0, output
    assert _lines(log) == [
        line.format(root=root, plugin=root / "dsh-plugin") for line in expected
    ]


@REQUIRES_BASH
def test_a_failed_npm_ci_stops_before_npm_pack(tmp_path: Path) -> None:
    completed, root, log = _run_release_build_step(
        tmp_path, RELEASE_NPM_PACK_STEP, extra_env={"FAKE_NPM_CI_EXIT": "7"}
    )

    assert completed.returncode != 0, completed.stdout + completed.stderr
    assert _lines(log) == [f"npm\t{root / 'dsh-plugin'}\tci"]


@REQUIRES_BASH
@pytest.mark.parametrize(
    ("step", "extra_env"),
    [
        (RELEASE_EXPECT_TAG_STEP, {"FAKE_BUILD_EXIT": "7"}),
        (RELEASE_UV_BUILD_STEP, {"FAKE_BUILD_EXIT": "7"}),
        (RELEASE_NPM_PACK_STEP, {"FAKE_NPM_PACK_EXIT": "7"}),
        (RELEASE_SBOM_STEP, {"FAKE_BUILD_EXIT": "7"}),
    ],
    ids=["expect-tag", "uv-build", "npm-pack", "generate-sbom"],
)
def test_a_failed_release_build_step_propagates_non_zero(
    tmp_path: Path, step: str, extra_env: dict[str, str]
) -> None:
    completed, _root, _log = _run_release_build_step(tmp_path, step, extra_env=extra_env)

    assert completed.returncode != 0, completed.stdout + completed.stderr


@REQUIRES_BASH
def test_the_release_expect_tag_step_fails_without_github_ref_name(tmp_path: Path) -> None:
    completed, _root, log = _run_release_build_step(
        tmp_path, RELEASE_EXPECT_TAG_STEP, github_ref_name=None
    )
    output = completed.stdout + completed.stderr

    assert completed.returncode != 0, output
    assert "GITHUB_REF_NAME: unbound variable" in output
    assert _lines(log) == [], "python3 must not run without GITHUB_REF_NAME"


def test_the_release_build_steps_are_registered_for_shell_strictness() -> None:
    for step in RELEASE_BUILD_STEPS:
        assert step in EXECUTED_STRICTNESS_STEPS, step


# --- #1051: pin the publish-pypi trusted-publishing contract ----------------

PYPI_JOB = "publish-pypi"
PYPI_ACTION_REF = "pypa/gh-action-pypi-publish"
PYPI_ACTION_SHA = "7245906fb61fa33a13554f9d5fb856fe61758086"
PYPI_ACTION = f"{PYPI_ACTION_REF}@{PYPI_ACTION_SHA}"
PYPI_TAG_GUARD = "startsWith(github.ref, 'refs/tags/v')"
PYPI_ALLOWED_INPUTS = {"packages-dir": "dist/python/"}
DOWNLOAD_ACTION = re.compile(r"actions/download-artifact@[0-9a-f]{40}")


def _job_scalar(job: str, field: str) -> str | None:
    match = re.search(rf"(?m)^    {re.escape(field)}:[ \t]*(.*)$", job)
    if match is None:
        return None
    return match.group(1).split(" #", 1)[0].strip()


def _job_permissions(job: str) -> dict[str, str]:
    match = re.search(r"(?m)^    permissions:[ \t]*(.*)$", job)
    if match is None:
        return {}
    inline = match.group(1).split(" #", 1)[0].strip()
    if inline:
        return {"<inline>": inline}
    permissions: dict[str, str] = {}
    for line in job[match.end() :].splitlines()[1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith("      "):
            break
        key, separator, value = line.strip().partition(":")
        if separator:
            permissions[key.strip()] = value.split(" #", 1)[0].strip()
    return permissions


def _job_steps(job: str) -> list[str]:
    match = re.search(r"(?m)^    steps:[ \t]*$", job)
    assert match is not None, "job has no steps block"
    steps: list[str] = []
    for line in job[match.end() :].splitlines()[1:]:
        if line.startswith("      - "):
            steps.append(line[8:])
        elif steps:
            steps[-1] += "\n" + (line[8:] if line.startswith("        ") else line)
    return steps


def _step_uses(step: str) -> str | None:
    match = re.search(r"(?m)^uses:[ \t]*(.*)$", step)
    if match is None:
        return None
    return match.group(1).split(" #", 1)[0].strip()


def _step_mapping(step: str, key: str) -> dict[str, str]:
    match = re.search(rf"(?m)^{re.escape(key)}:[ \t]*$", step)
    if match is None:
        return {}
    mapping: dict[str, str] = {}
    for line in step[match.end() :].splitlines()[1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith("  "):
            break
        item, separator, value = line.strip().partition(":")
        if separator:
            mapping[item.strip()] = value.strip()
    return mapping


def _publish_pypi_contract_problems(workflow: str) -> list[str]:
    """Every way this workflow could break the trusted-publish contract."""

    blocks = job_blocks(workflow)
    pypi = blocks.get(PYPI_JOB)
    if pypi is None:
        return ["missing-publish-pypi"]
    problems: list[str] = []
    if _job_scalar(pypi, "needs") != "sign":
        problems.append("needs-sign")
    if _job_scalar(pypi, "if") != PYPI_TAG_GUARD:
        problems.append("tag-guard")
    if _job_scalar(pypi, "environment") != "pypi":
        problems.append("environment-pypi")

    permissions = _job_permissions(pypi)
    if permissions.get("id-token") != "write":
        problems.append("id-token-permission")
    if any(
        value in {"write", "write-all"}
        for key, value in permissions.items()
        if key != "id-token"
    ):
        problems.append("other-write-scope")

    token_writers = [
        name
        for name, block in blocks.items()
        if re.search(r"(?m)^\s+id-token:[ \t]*write\b", block)
    ]
    global_header = workflow.split("\njobs:\n", 1)[0]
    if token_writers != [PYPI_JOB] or re.search(
        r"(?m)^\s+id-token:[ \t]*write\b", global_header
    ):
        problems.append("sole-id-token-writer")

    secret_names = re.findall(r"\bsecrets\.([A-Za-z0-9_]+)", workflow)
    if any(
        re.search(r"PYPI|TWINE|API_?KEY|UPLOAD", name, re.I) for name in secret_names
    ):
        problems.append("pypi-secret")
    if re.search(r"\bsecrets\.", pypi):
        problems.append("pypi-secret")

    steps = _job_steps(pypi)
    if len(steps) != 2:
        problems.append("two-steps")
    first = steps[0] if steps else ""
    if DOWNLOAD_ACTION.fullmatch(_step_uses(first) or "") is None:
        problems.append("first-step-download")
    if _step_mapping(first, "with") != {"name": "signed-dist", "path": "dist"}:
        problems.append("download-signed-dist")

    uploads = [
        step
        for step in steps
        if (_step_uses(step) or "").startswith(PYPI_ACTION_REF + "@")
    ]
    if len(uploads) != 1:
        problems.append("upload-step")
    else:
        upload = uploads[0]
        if _step_uses(upload) != PYPI_ACTION:
            problems.append("upload-action-pinned")
        inputs = _step_mapping(upload, "with")
        if inputs.get("packages-dir") != PYPI_ALLOWED_INPUTS["packages-dir"]:
            problems.append("packages-dir")
        if set(inputs) - set(PYPI_ALLOWED_INPUTS):
            problems.append("no-extra-inputs")
        if re.search(r"(?m)^env:[ \t]*", upload) or re.search(r"\bsecrets\.", upload):
            problems.append("pypi-credential")
        credential_keys = {
            "password",
            "user",
            "username",
            "token",
            "api-key",
            "api_key",
        }
        if any(key.lower() in credential_keys for key in inputs) or any(
            "secrets." in value for value in inputs.values()
        ):
            problems.append("pypi-credential")

    if re.search(r"(?i)continue-on-error", pypi):
        problems.append("continue-on-error")
    if re.search(r"\|\|\s*true\b", pypi):
        problems.append("or-true")
    return problems


def test_publish_pypi_contract_holds_for_the_checked_in_workflow() -> None:
    assert _publish_pypi_contract_problems(read(".github/workflows/release.yml")) == []


def test_publish_pypi_requires_sign_and_the_version_tag_guard() -> None:
    pypi = job_blocks(read(".github/workflows/release.yml"))[PYPI_JOB]
    assert _job_scalar(pypi, "needs") == "sign"
    assert _job_scalar(pypi, "if") == PYPI_TAG_GUARD


def test_publish_pypi_has_only_the_oidc_write_permission() -> None:
    pypi = job_blocks(read(".github/workflows/release.yml"))[PYPI_JOB]
    assert _job_permissions(pypi) == {"id-token": "write"}
    assert _job_scalar(pypi, "environment") == "pypi"


def test_publish_pypi_is_the_only_oidc_job_and_uses_no_pypi_secret() -> None:
    workflow = read(".github/workflows/release.yml")
    blocks = job_blocks(workflow)
    writers = [name for name, block in blocks.items() if "id-token: write" in block]
    assert writers == [PYPI_JOB]
    secret_names = set(re.findall(r"\bsecrets\.([A-Za-z0-9_]+)", workflow))
    assert not {
        name
        for name in secret_names
        if re.search(r"PYPI|TWINE|API_?KEY|UPLOAD", name, re.I)
    }
    assert "secrets." not in blocks[PYPI_JOB]


def test_publish_pypi_downloads_signed_dist_then_uploads_pinned_action() -> None:
    pypi = job_blocks(read(".github/workflows/release.yml"))[PYPI_JOB]
    steps = _job_steps(pypi)
    assert len(steps) == 2
    assert DOWNLOAD_ACTION.fullmatch(_step_uses(steps[0]) or "") is not None
    assert _step_mapping(steps[0], "with") == {"name": "signed-dist", "path": "dist"}
    assert _step_uses(steps[1]) == PYPI_ACTION
    assert _step_mapping(steps[1], "with") == {"packages-dir": "dist/python/"}
    assert re.search(r"(?m)^env:[ \t]*", steps[1]) is None


def test_publish_pypi_has_no_continue_on_error_or_or_true() -> None:
    pypi = job_blocks(read(".github/workflows/release.yml"))[PYPI_JOB]
    assert "continue-on-error" not in pypi
    assert not re.search(r"\|\|\s*true\b", pypi)


def _replace_in_job(workflow: str, job: str, old: str, new: str) -> str:
    block = job_blocks(workflow)[job]
    assert old in block, (job, old)
    mutated = workflow.replace(block, block.replace(old, new, 1), 1)
    assert mutated != workflow
    return mutated


PYPI_CONTRACT_MUTATIONS = [
    pytest.param(
        lambda wf: _replace_in_job(wf, PYPI_JOB, "      id-token: write\n", ""),
        {"id-token-permission"},
        id="drop-id-token-write",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, PYPI_JOB, "    environment: pypi\n", ""),
        {"environment-pypi"},
        id="remove-environment-pypi",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            PYPI_JOB,
            "          packages-dir: dist/python/\n",
            "          packages-dir: dist/\n",
        ),
        {"packages-dir"},
        id="packages-dir-becomes-dist",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, PYPI_JOB, PYPI_ACTION, f"{PYPI_ACTION_REF}@release/v1"
        ),
        {"upload-action-pinned"},
        id="unpin-action-sha",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            PYPI_JOB,
            "          packages-dir: dist/python/\n",
            "          packages-dir: dist/python/\n"
            "          password: ${{ secrets.PYPI_API_TOKEN }}\n",
        ),
        {"no-extra-inputs", "pypi-credential", "pypi-secret"},
        id="add-password-input",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, PYPI_JOB, "    needs: sign\n", "    needs: release\n"
        ),
        {"needs-sign"},
        id="needs-release-instead-of-sign",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            PYPI_JOB,
            f"    if: {PYPI_TAG_GUARD}\n",
            "    if: github.ref == 'refs/heads/main'\n",
        ),
        {"tag-guard"},
        id="drop-version-tag-guard",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            PYPI_JOB,
            "      id-token: write\n",
            "      id-token: write\n      contents: write\n",
        ),
        {"other-write-scope"},
        id="add-other-write-scope",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "publish-image",
            "    permissions:\n",
            "    permissions:\n      id-token: write\n",
        ),
        {"sole-id-token-writer"},
        id="second-job-requests-id-token",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, PYPI_JOB, "          path: dist\n", "          path: build\n"
        ),
        {"download-signed-dist"},
        id="download-into-wrong-dir",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, PYPI_JOB, "          name: signed-dist\n", "          name: dist\n"
        ),
        {"download-signed-dist"},
        id="download-unsigned-dist",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            PYPI_JOB,
            "    timeout-minutes: 10\n",
            "    timeout-minutes: 10\n    continue-on-error: true\n",
        ),
        {"continue-on-error"},
        id="continue-on-error-true",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, PYPI_JOB, "    steps:\n", "    steps:\n      - run: echo ok || true\n"
        ),
        {"or-true"},
        id="or-true-step",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), PYPI_CONTRACT_MUTATIONS)
def test_each_publish_pypi_contract_mutation_is_caught(mutate, expected) -> None:
    workflow = read(".github/workflows/release.yml")
    problems = set(_publish_pypi_contract_problems(mutate(workflow)))
    assert expected <= problems, sorted(problems)


# --- #1057: pin the release workflow's top-level contract ---------------------

RELEASE_WORKFLOW = ".github/workflows/release.yml"
RELEASE_TAG_GUARD = "startsWith(github.ref, 'refs/tags/v')"
RELEASE_REPORT_GUARD = "always() && startsWith(github.ref, 'refs/tags/v')"
RELEASE_JOBS = (
    "gate",
    "release",
    "sign",
    "publish-pypi",
    "publish-image",
    "publish-github",
    "report-pypi",
)
RELEASE_NEEDS = {
    "gate": None,
    "release": "gate",
    "sign": "release",
    "publish-pypi": "sign",
    "publish-image": "sign",
    "publish-github": "publish-image",
    "report-pypi": "publish-pypi",
}
_RELEASE_TOP_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]+(.*))?$")


def _release_sections(workflow: str) -> tuple[dict[str, str], dict[str, str]]:
    """Top-level workflow keys split into inline value and body text."""

    inline: dict[str, str] = {}
    bodies: dict[str, list[str]] = {}
    current: str | None = None
    for line in workflow.splitlines():
        if line and not line[0].isspace() and not line.startswith("#"):
            match = _RELEASE_TOP_KEY.match(line)
            if match is not None:
                current = match.group(1)
                inline[current] = (match.group(2) or "").split(" #", 1)[0].strip()
                bodies.setdefault(current, [])
                continue
        if current is not None:
            bodies[current].append(line)
    return inline, {key: "\n".join(lines) for key, lines in bodies.items()}


def _release_mapping(body: str, indent: int) -> list[tuple[str, str, str]]:
    """(key, inline value, subbody) for each mapping key at ``indent``."""

    entries: list[tuple[str, str, str]] = []
    key: str | None = None
    value = ""
    sublines: list[str] = []

    def flush() -> None:
        if key is not None:
            entries.append((key, value, "\n".join(sublines)))

    for line in body.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        leading = len(line) - len(line.lstrip(" "))
        content = line[indent:]
        if (
            leading == indent
            and content
            and not content.startswith(" ")
            and ":" in content
        ):
            flush()
            head, rest = content.split(":", 1)
            key = head.strip()
            value = rest.split(" #", 1)[0].strip()
            sublines = []
        elif key is not None:
            sublines.append(line)
    flush()
    return entries


def _release_contract_problems(workflow: str) -> list[str]:
    """Every way the workflow could break the pinned top-level contract."""

    problems: list[str] = []
    inline, bodies = _release_sections(workflow)

    if inline.get("on", ""):
        problems.append("on-inline")
    triggers = _release_mapping(bodies.get("on", ""), 2)
    trigger_keys = [key for key, _, _ in triggers]
    if "push" not in trigger_keys:
        problems.append("on-push-missing")
    if "workflow_dispatch" not in trigger_keys:
        problems.append("on-workflow-dispatch-missing")
    if set(trigger_keys) - {"push", "workflow_dispatch"}:
        problems.append("on-extra-trigger")
    if len(trigger_keys) != len(set(trigger_keys)):
        problems.append("on-duplicate-trigger")
    for key, value, subbody in triggers:
        if key != "push":
            continue
        if value:
            problems.append("on-push-inline")
        push_entries = _release_mapping(subbody, 4)
        push_keys = [name for name, _, _ in push_entries]
        if [(name, val) for name, val, _ in push_entries if name == "tags"] != [
            ("tags", "['v*']")
        ]:
            problems.append("on-push-tags")
        if any(name != "tags" for name in push_keys):
            problems.append("on-push-extra-key")
        if len(push_keys) != len(set(push_keys)):
            problems.append("on-push-duplicate-key")

    permission_entries = _release_mapping(bodies.get("permissions", ""), 2)
    if inline.get("permissions", "") or [
        (name, val) for name, val, _ in permission_entries
    ] != [("contents", "read")]:
        problems.append("top-permissions")
    if any(subbody for _, _, subbody in permission_entries):
        problems.append("top-permissions")

    if "concurrency" not in bodies and "concurrency" not in inline:
        problems.append("concurrency-missing")
    elif inline.get("concurrency", ""):
        problems.append("concurrency-inline")
    else:
        concurrency = _release_mapping(bodies["concurrency"], 2)
        values = {name: val for name, val, _ in concurrency}
        names = [name for name, _, _ in concurrency]
        if set(names) - {"group", "cancel-in-progress"}:
            problems.append("concurrency-extra-key")
        if len(names) != len(set(names)):
            problems.append("concurrency-duplicate-key")
        if values.get("group") != "release-${{ github.ref }}":
            problems.append("concurrency-group")
        if values.get("cancel-in-progress") != "false":
            problems.append("concurrency-cancel-in-progress")

    env_entries = _release_mapping(bodies.get("env", ""), 2)
    if inline.get("env", "") or [
        (name, val) for name, val, _ in env_entries
    ] != [("IMAGE", "ghcr.io/hugoxk/janus")]:
        problems.append("env-image")

    if "\njobs:\n" not in workflow:
        problems.append("jobs-missing")
        return list(dict.fromkeys(problems))
    blocks = job_blocks(workflow)
    expected = set(RELEASE_JOBS)
    if expected - set(blocks):
        problems.append("jobs-missing")
    if set(blocks) - expected:
        problems.append("jobs-extra")
    for job in RELEASE_JOBS:
        block = blocks.get(job)
        if block is None:
            continue
        guard = _job_scalar(block, "if")
        if job == "report-pypi":
            if guard != RELEASE_REPORT_GUARD:
                problems.append("report-pypi-guard")
        elif guard != RELEASE_TAG_GUARD:
            problems.append("tag-guard")
        expected_need = RELEASE_NEEDS[job]
        actual_need = _job_scalar(block, "needs")
        if expected_need is None:
            if actual_need is not None:
                problems.append("needs")
        elif actual_need != expected_need:
            problems.append("needs")
    for job, block in blocks.items():
        if job == "report-pypi":
            continue
        need = _job_scalar(block, "needs") or ""
        if re.search(r"\bpublish-pypi\b", need):
            problems.append("needs-publish-pypi")
    return list(dict.fromkeys(problems))


def test_release_contract_holds_for_the_checked_in_workflow() -> None:
    assert _release_contract_problems(read(RELEASE_WORKFLOW)) == []


def test_release_workflow_triggers_are_exactly_tag_push_and_dispatch() -> None:
    inline, bodies = _release_sections(read(RELEASE_WORKFLOW))
    assert inline.get("on", "") == ""
    triggers = _release_mapping(bodies["on"], 2)
    assert [key for key, _, _ in triggers] == ["push", "workflow_dispatch"]
    push = triggers[0]
    assert push[1] == ""
    assert _release_mapping(push[2], 4) == [("tags", "['v*']", "")]
    for forbidden in ("pull_request", "schedule", "workflow_run", "branches"):
        assert forbidden not in bodies["on"]


def test_release_workflow_top_level_permissions_are_read_only() -> None:
    inline, bodies = _release_sections(read(RELEASE_WORKFLOW))
    assert inline.get("permissions", "") == ""
    assert _release_mapping(bodies["permissions"], 2) == [("contents", "read", "")]
    assert "write" not in bodies["permissions"]
    assert not re.search(r"(?m)^\s+\w[\w-]*:[ \t]*write\b", bodies["permissions"])


def test_release_workflow_concurrency_and_env_are_exact() -> None:
    inline, bodies = _release_sections(read(RELEASE_WORKFLOW))
    assert inline.get("concurrency", "") == ""
    assert _release_mapping(bodies["concurrency"], 2) == [
        ("group", "release-${{ github.ref }}", ""),
        ("cancel-in-progress", "false", ""),
    ]
    assert inline.get("env", "") == ""
    assert _release_mapping(bodies["env"], 2) == [
        ("IMAGE", "ghcr.io/hugoxk/janus", "")
    ]


def test_release_workflow_job_set_and_guards_are_exact() -> None:
    blocks = job_blocks(read(RELEASE_WORKFLOW))
    assert set(blocks) == set(RELEASE_JOBS)
    assert len(blocks) == len(RELEASE_JOBS)
    for job in RELEASE_JOBS:
        guard = _job_scalar(blocks[job], "if")
        if job == "report-pypi":
            assert guard == RELEASE_REPORT_GUARD, job
        else:
            assert guard == RELEASE_TAG_GUARD, job


def test_release_workflow_needs_edges_are_exact() -> None:
    blocks = job_blocks(read(RELEASE_WORKFLOW))
    actual = {job: _job_scalar(blocks[job], "needs") for job in RELEASE_JOBS}
    assert actual == RELEASE_NEEDS
    assert {
        job for job, need in actual.items() if need and "publish-pypi" in need
    } == {"report-pypi"}


RELEASE_CONTRACT_MUTATIONS = [
    pytest.param(
        lambda wf: wf.replace("  workflow_dispatch:\n", "", 1),
        {"on-workflow-dispatch-missing"},
        id="drop-workflow-dispatch",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  workflow_dispatch:\n", "  workflow_dispatch:\n  pull_request:\n", 1
        ),
        {"on-extra-trigger"},
        id="add-pull-request-trigger",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "    tags: ['v*']\n", "    tags: ['v*']\n    branches: [main]\n", 1
        ),
        {"on-push-extra-key"},
        id="add-branch-push",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  push:\n    tags: ['v*']\n", "  push:\n    branches: [main]\n", 1
        ),
        {"on-push-tags"},
        id="push-only-branches",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  cancel-in-progress: false\n", "  cancel-in-progress: true\n", 1
        ),
        {"concurrency-cancel-in-progress"},
        id="cancel-in-progress-true",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  group: release-${{ github.ref }}\n", "  group: release-main\n", 1
        ),
        {"concurrency-group"},
        id="change-concurrency-group",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  IMAGE: ghcr.io/hugoxk/janus\n", "  IMAGE: ghcr.io/hugoxk/other\n", 1
        ),
        {"env-image"},
        id="change-image-env",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "permissions:\n  contents: read\n", "permissions: write-all\n", 1
        ),
        {"top-permissions"},
        id="top-level-write-permission",
    ),
    pytest.param(
        lambda wf: wf
        + "\n  deploy:\n    if: startsWith(github.ref, 'refs/tags/v')\n    needs: gate\n",
        {"jobs-extra"},
        id="add-a-job",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "sign", "    if: startsWith(github.ref, 'refs/tags/v')\n", ""
        ),
        {"tag-guard"},
        id="drop-tag-guard",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "report-pypi",
            "    if: always() && startsWith(github.ref, 'refs/tags/v')\n",
            "    if: startsWith(github.ref, 'refs/tags/v')\n",
        ),
        {"report-pypi-guard"},
        id="drop-report-always",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "publish-github",
            "    needs: publish-image\n",
            "    needs: sign\n",
        ),
        {"needs"},
        id="change-needs-edge",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), RELEASE_CONTRACT_MUTATIONS)
def test_each_release_contract_mutation_is_caught(mutate, expected) -> None:
    workflow = read(RELEASE_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    problems = set(_release_contract_problems(mutated))
    assert expected <= problems, sorted(problems)


# --- #1058: pin weekly-release.yml's top-level contract ----------------------

WEEKLY_RELEASE_WORKFLOW = ".github/workflows/weekly-release.yml"
WEEKLY_RELEASE_CRONS = ("0 12 * * 5", "0 13 * * 5")
WEEKLY_RELEASE_PATHS = (
    "pyproject.toml",
    "core/janus/__init__.py",
    "dsh-plugin/package.json",
    "dsh-plugin/package-lock.json",
    "CHANGELOG.md",
    "scripts/release.py",
    "scripts/weekly_release.py",
    "tests/test_weekly_release.py",
    "docs/releases/abandoned.json",
)
WEEKLY_RELEASE_JOBS = ("plan", "open", "first", "tag")
WEEKLY_RELEASE_NEEDS = {
    "plan": None,
    "open": "plan",
    "first": "plan",
    "tag": None,
}
WEEKLY_RELEASE_GUARDS = {
    "plan": "github.event_name != 'push'",
    "open": "needs.plan.outputs.should == 'true' && needs.plan.outputs.bump != 'none'",
    "first": "needs.plan.outputs.should == 'true' && needs.plan.outputs.bump == 'none'",
    "tag": "github.event_name == 'push'",
}


def _release_list(value: str, subbody: str) -> list[str] | None:
    """A flow list ([a, b]) or block list (- a) as plain strings."""

    if value:
        value = value.strip()
        if not (value.startswith("[") and value.endswith("]")):
            return None
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [item.strip().strip("'\"") for item in inner.split(",")]
    items: list[str] = []
    for line in subbody.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not stripped.startswith("- "):
            return None
        items.append(stripped[2:].strip().strip("'\""))
    return items


def _weekly_schedule_crons(subbody: str) -> list[str] | None:
    crons: list[str] = []
    for line in subbody.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.fullmatch(r"-\s+cron:\s*(.+)", stripped)
        if match is None:
            return None
        raw = match.group(1).split(" #", 1)[0].strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1]
        crons.append(raw)
    return crons


def _weekly_release_contract_problems(workflow: str) -> list[str]:
    """Every way the workflow could break the pinned weekly-release contract."""

    problems: list[str] = []
    inline, bodies = _release_sections(workflow)

    if inline.get("on", ""):
        problems.append("on-inline")
    triggers = _release_mapping(bodies.get("on", ""), 2)
    trigger_keys = [key for key, _, _ in triggers]
    if len(trigger_keys) != len(set(trigger_keys)):
        problems.append("on-duplicate-trigger")
    for required in ("schedule", "workflow_dispatch", "push"):
        if required not in trigger_keys:
            problems.append("on-missing-trigger")
    if set(trigger_keys) - {"schedule", "workflow_dispatch", "push"}:
        problems.append("on-extra-trigger")
    for key, value, subbody in triggers:
        if key == "schedule":
            crons = _weekly_schedule_crons(subbody)
            if value or crons is None or sorted(crons) != sorted(WEEKLY_RELEASE_CRONS):
                problems.append("schedule-cron")
        elif key == "workflow_dispatch":
            filtered = any(
                line.strip() and not line.lstrip().startswith("#")
                for line in subbody.splitlines()
            )
            if value or filtered:
                problems.append("on-workflow-dispatch")
        elif key == "push":
            if value:
                problems.append("on-push-inline")
                continue
            push_entries = _release_mapping(subbody, 4)
            push_names = [name for name, _, _ in push_entries]
            if len(push_names) != len(set(push_names)):
                problems.append("on-push-duplicate-key")
            if set(push_names) - {"branches", "paths", "tags"}:
                problems.append("on-push-extra-key")
            if "branches" not in push_names:
                problems.append("push-branches")
            if "paths" not in push_names:
                problems.append("push-paths")
            for name, val, psub in push_entries:
                if name == "tags":
                    problems.append("push-tags")
                elif name == "branches":
                    if _release_list(val, psub) != ["main"]:
                        problems.append("push-branches")
                elif name == "paths":
                    paths = _release_list(val, psub)
                    if (
                        paths is None
                        or len(paths) != len(set(paths))
                        or sorted(paths) != sorted(WEEKLY_RELEASE_PATHS)
                    ):
                        problems.append("push-paths")

    permission_entries = _release_mapping(bodies.get("permissions", ""), 2)
    permissions = [(name, val) for name, val, _ in permission_entries]
    if inline.get("permissions", "") or permissions != [("contents", "read")]:
        problems.append("top-permissions")
    if any(subbody for _, _, subbody in permission_entries):
        problems.append("top-permissions")

    if "concurrency" not in bodies and "concurrency" not in inline:
        problems.append("concurrency-missing")
    elif inline.get("concurrency", ""):
        problems.append("concurrency-inline")
    else:
        concurrency = _release_mapping(bodies["concurrency"], 2)
        names = [name for name, _, _ in concurrency]
        values = {name: val for name, val, _ in concurrency}
        if set(names) - {"group", "cancel-in-progress"}:
            problems.append("concurrency-extra-key")
        if len(names) != len(set(names)):
            problems.append("concurrency-duplicate-key")
        if values.get("group") != "weekly-release":
            problems.append("concurrency-group")
        if values.get("cancel-in-progress") != "false":
            problems.append("concurrency-cancel-in-progress")

    if "\njobs:\n" not in workflow:
        problems.append("jobs-missing")
        return list(dict.fromkeys(problems))
    blocks = job_blocks(workflow)
    expected = set(WEEKLY_RELEASE_JOBS)
    if expected - set(blocks):
        problems.append("jobs-missing")
    if set(blocks) - expected:
        problems.append("jobs-extra")
    for job in WEEKLY_RELEASE_JOBS:
        block = blocks.get(job)
        if block is None:
            continue
        if _job_scalar(block, "if") != WEEKLY_RELEASE_GUARDS[job]:
            problems.append(f"{job}-guard")
        if _job_scalar(block, "needs") != WEEKLY_RELEASE_NEEDS[job]:
            problems.append("needs")
    return list(dict.fromkeys(problems))


def test_weekly_release_contract_holds_for_the_checked_in_workflow() -> None:
    assert _weekly_release_contract_problems(read(WEEKLY_RELEASE_WORKFLOW)) == []


def test_weekly_release_schedule_is_exactly_two_friday_crons() -> None:
    inline, bodies = _release_sections(read(WEEKLY_RELEASE_WORKFLOW))
    assert inline.get("on", "") == ""
    triggers = _release_mapping(bodies["on"], 2)
    schedule = next((value, subbody) for key, value, subbody in triggers if key == "schedule")
    assert schedule[0] == ""
    assert sorted(_weekly_schedule_crons(schedule[1]) or []) == [
        "0 12 * * 5", "0 13 * * 5"
    ]


def test_weekly_release_push_trigger_is_exactly_main_and_nine_paths() -> None:
    _, bodies = _release_sections(read(WEEKLY_RELEASE_WORKFLOW))
    triggers = _release_mapping(bodies["on"], 2)
    push = next((value, subbody) for key, value, subbody in triggers if key == "push")
    assert push[0] == ""
    entries = {name: (val, sub) for name, val, sub in _release_mapping(push[1], 4)}
    assert set(entries) == {"branches", "paths"}
    assert _release_list(entries["branches"][0], entries["branches"][1]) == ["main"]
    paths = _release_list(entries["paths"][0], entries["paths"][1])
    assert paths is not None
    assert sorted(paths) == sorted(WEEKLY_RELEASE_PATHS)
    assert len(paths) == 9


def test_weekly_release_triggers_are_exactly_schedule_dispatch_and_push() -> None:
    inline, bodies = _release_sections(read(WEEKLY_RELEASE_WORKFLOW))
    assert inline.get("on", "") == ""
    triggers = _release_mapping(bodies["on"], 2)
    assert [key for key, _, _ in triggers] == ["schedule", "workflow_dispatch", "push"]
    dispatch = next(
        (value, subbody) for key, value, subbody in triggers if key == "workflow_dispatch"
    )
    assert dispatch == ("", "")
    for forbidden in ("pull_request", "workflow_run", "workflow_call"):
        assert forbidden not in bodies["on"]


def test_weekly_release_permissions_and_concurrency_are_exact() -> None:
    inline, bodies = _release_sections(read(WEEKLY_RELEASE_WORKFLOW))
    assert inline.get("permissions", "") == ""
    assert _release_mapping(bodies["permissions"], 2) == [("contents", "read", "")]
    assert inline.get("concurrency", "") == ""
    assert _release_mapping(bodies["concurrency"], 2) == [
        ("group", "weekly-release", ""),
        ("cancel-in-progress", "false", ""),
    ]


def test_weekly_release_job_set_guards_and_needs_are_exact() -> None:
    blocks = job_blocks(read(WEEKLY_RELEASE_WORKFLOW))
    assert list(blocks) == list(WEEKLY_RELEASE_JOBS)
    guards = {job: _job_scalar(blocks[job], "if") for job in WEEKLY_RELEASE_JOBS}
    needs = {job: _job_scalar(blocks[job], "needs") for job in WEEKLY_RELEASE_JOBS}
    assert guards == WEEKLY_RELEASE_GUARDS
    assert needs == WEEKLY_RELEASE_NEEDS


def test_weekly_release_schedule_accepts_either_cron_order() -> None:
    workflow = read(WEEKLY_RELEASE_WORKFLOW)
    swapped = workflow.replace(
        "    - cron: '0 12 * * 5'\n    - cron: '0 13 * * 5'\n",
        "    - cron: '0 13 * * 5'\n    - cron: '0 12 * * 5'\n",
        1,
    )
    assert swapped != workflow
    assert _weekly_release_contract_problems(swapped) == []


WEEKLY_RELEASE_CONTRACT_MUTATIONS = [
    pytest.param(
        lambda wf: wf.replace(
            "    - cron: '0 12 * * 5'\n", "    - cron: '0 11 * * 5'\n", 1
        ),
        {"schedule-cron"},
        id="change-cron",
    ),
    pytest.param(
        lambda wf: wf.replace("    - cron: '0 13 * * 5'\n", "", 1),
        {"schedule-cron"},
        id="drop-cron",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "    - cron: '0 13 * * 5'\n",
            "    - cron: '0 13 * * 5'\n    - cron: '0 14 * * 5'\n",
            1,
        ),
        {"schedule-cron"},
        id="add-cron",
    ),
    pytest.param(
        lambda wf: wf.replace("      - scripts/release.py\n", "", 1),
        {"push-paths"},
        id="drop-path",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "      - docs/releases/abandoned.json\n",
            "      - docs/releases/abandoned.json\n      - docs/releases/README.md\n",
            1,
        ),
        {"push-paths"},
        id="add-path",
    ),
    pytest.param(
        lambda wf: wf.replace("    branches: [main]\n", "    branches: [master]\n", 1),
        {"push-branches"},
        id="change-branch-to-master",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  workflow_dispatch:\n", "  workflow_dispatch:\n  pull_request:\n", 1
        ),
        {"on-extra-trigger"},
        id="add-pull-request",
    ),
    pytest.param(
        lambda wf: wf.replace("  workflow_dispatch:\n", "", 1),
        {"on-missing-trigger"},
        id="drop-workflow-dispatch",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  workflow_dispatch:\n", "  workflow_dispatch:\n    ref: main\n", 1
        ),
        {"on-workflow-dispatch"},
        id="workflow-dispatch-ref-filter",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "    branches: [main]\n", "    branches: [main]\n    tags: ['v*']\n", 1
        ),
        {"push-tags"},
        id="add-push-tags",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  cancel-in-progress: false\n", "  cancel-in-progress: true\n", 1
        ),
        {"concurrency-cancel-in-progress"},
        id="flip-cancel-in-progress",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  group: weekly-release\n", "  group: weekly-release-other\n", 1
        ),
        {"concurrency-group"},
        id="change-concurrency-group",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "permissions:\n  contents: read\n", "permissions: write-all\n", 1
        ),
        {"top-permissions"},
        id="top-level-write-permission",
    ),
    pytest.param(
        lambda wf: wf + "\n  deploy:\n    if: github.event_name == 'push'\n",
        {"jobs-extra"},
        id="add-a-job",
    ),
    pytest.param(
        lambda wf: wf.replace("  tag:\n", "  tagged:\n", 1),
        {"jobs-missing", "jobs-extra"},
        id="rename-a-job",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "plan",
            "    if: github.event_name != 'push'\n",
            "    if: github.event_name == 'push'\n",
        ),
        {"plan-guard"},
        id="alter-plan-guard",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "open",
            "    if: needs.plan.outputs.should == 'true' && needs.plan.outputs.bump != 'none'\n",
            "    if: needs.plan.outputs.should == 'true'\n",
        ),
        {"open-guard"},
        id="alter-open-guard",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "first",
            "    if: needs.plan.outputs.should == 'true' && needs.plan.outputs.bump == 'none'\n",
            "    if: needs.plan.outputs.should == 'true'\n",
        ),
        {"first-guard"},
        id="alter-first-guard",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "tag",
            "    if: github.event_name == 'push'\n",
            "    if: github.event_name != 'push'\n",
        ),
        {"tag-guard"},
        id="alter-tag-guard",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, "open", "    needs: plan\n", ""),
        {"needs"},
        id="drop-open-needs",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), WEEKLY_RELEASE_CONTRACT_MUTATIONS)
def test_each_weekly_release_contract_mutation_is_caught(mutate, expected) -> None:
    workflow = read(WEEKLY_RELEASE_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    problems = set(_weekly_release_contract_problems(mutated))
    assert expected <= problems, sorted(problems)

# --- #1052: pin the publish-image registry, permissions and build contract ---

IMAGE_JOB = "publish-image"
IMAGE_LOGIN_ACTION = (
    "docker/login-action@8aa5831fb8d48d8f76594c7ddde61ae58019f550"
)
IMAGE_QEMU_ACTION = (
    "docker/setup-qemu-action@99012661954931238ded8c8b007157a8430204e1"
)
IMAGE_BUILDX_ACTION = (
    "docker/setup-buildx-action@f87e5991a6d7451dcb8d9637bfbc97413f497069"
)
IMAGE_BUILD_PUSH_ACTION = (
    "docker/build-push-action@c3c9e263c25d99ce0380d002d59b67737d91b0dc"
)
IMAGE_LOGIN_INPUTS = {
    "registry": "ghcr.io",
    "username": "${{ github.actor }}",
    "password": "${{ secrets.GITHUB_TOKEN }}",
}
IMAGE_BUILD_INPUTS = {
    "context": ".",
    "platforms": "linux/amd64,linux/arm64",
    "push": "true",
    "tags": "${{ env.IMAGE }}:${{ github.ref_name }}",
    "labels": "org.opencontainers.image.source=https://github.com/HugoXK/janus",
    "cache-from": "type=gha",
    "cache-to": "type=gha,mode=max",
}


def _image_steps_by_ref(image: str) -> dict[str, list[str]]:
    by_ref: dict[str, list[str]] = {}
    for step in _job_steps(image):
        uses = _step_uses(step) or ""
        by_ref.setdefault(uses.split("@", 1)[0], []).append(uses)
    return by_ref


def _publish_image_contract_problems(workflow: str) -> list[str]:
    """Every way the workflow could break the publish-image contract."""

    blocks = job_blocks(workflow)
    image = blocks.get(IMAGE_JOB)
    if image is None:
        return ["missing-publish-image"]
    problems: list[str] = []
    if _job_scalar(image, "needs") != "sign":
        problems.append("needs-sign")
    if _job_scalar(image, "if") != PYPI_TAG_GUARD:
        problems.append("tag-guard")

    permissions = _job_permissions(image)
    if permissions.get("contents") != "read":
        problems.append("contents-read")
    if re.search(r"(?m)^\s+contents:[ \t]*write\b", image):
        problems.append("contents-write")
    if permissions.get("packages") != "write":
        problems.append("packages-write")
    if set(permissions) - {"contents", "packages"}:
        problems.append("extra-permission")
    writers = [
        name
        for name, block in blocks.items()
        if _job_permissions(block).get("packages") == "write"
    ]
    if writers != [IMAGE_JOB]:
        problems.append("only-packages-writer")

    steps = _job_steps(image)
    by_ref = _image_steps_by_ref(image)
    for code, action in (
        ("login-action-pinned", IMAGE_LOGIN_ACTION),
        ("qemu-pinned", IMAGE_QEMU_ACTION),
        ("buildx-pinned", IMAGE_BUILDX_ACTION),
        ("build-push-pinned", IMAGE_BUILD_PUSH_ACTION),
    ):
        ref = action.split("@", 1)[0]
        if by_ref.get(ref) != [action]:
            problems.append(code)

    logins = [s for s in steps if (_step_uses(s) or "").startswith("docker/login-action@")]
    if len(logins) != 1:
        problems.append("login-step")
    elif _step_mapping(logins[0], "with") != IMAGE_LOGIN_INPUTS:
        problems.append("login-inputs")
    if set(re.findall(r"\bsecrets\.([A-Za-z0-9_]+)", image)) != {"GITHUB_TOKEN"}:
        problems.append("credential-secret")

    builds = [
        s
        for s in steps
        if (_step_uses(s) or "").startswith("docker/build-push-action@")
    ]
    if len(builds) != 1:
        problems.append("build-push-step")
    else:
        inputs = _step_mapping(builds[0], "with")
        for key, expected in IMAGE_BUILD_INPUTS.items():
            if inputs.get(key) != expected:
                problems.append(f"input-{key}")
        if set(inputs) - set(IMAGE_BUILD_INPUTS):
            problems.append("input-extra")

    if re.search(r"(?i)continue-on-error", image):
        problems.append("continue-on-error")
    if re.search(r"\|\|\s*true\b", image):
        problems.append("or-true")
    return problems


def test_publish_image_contract_holds_for_the_checked_in_workflow() -> None:
    assert _publish_image_contract_problems(read(RELEASE_WORKFLOW)) == []


def test_publish_image_is_the_only_job_with_packages_write() -> None:
    blocks = job_blocks(read(RELEASE_WORKFLOW))
    writers = [
        name
        for name, block in blocks.items()
        if _job_permissions(block).get("packages") == "write"
    ]
    assert writers == [IMAGE_JOB]


def test_publish_image_login_uses_the_workflow_token_only() -> None:
    image = job_blocks(read(RELEASE_WORKFLOW))[IMAGE_JOB]
    logins = [
        s
        for s in _job_steps(image)
        if (_step_uses(s) or "").startswith("docker/login-action@")
    ]
    assert len(logins) == 1
    assert _step_uses(logins[0]) == IMAGE_LOGIN_ACTION
    assert _step_mapping(logins[0], "with") == IMAGE_LOGIN_INPUTS
    assert set(re.findall(r"\bsecrets\.([A-Za-z0-9_]+)", image)) == {"GITHUB_TOKEN"}


def test_publish_image_build_pushes_both_platforms_with_pinned_inputs() -> None:
    image = job_blocks(read(RELEASE_WORKFLOW))[IMAGE_JOB]
    builds = [
        s
        for s in _job_steps(image)
        if (_step_uses(s) or "").startswith("docker/build-push-action@")
    ]
    assert len(builds) == 1
    assert _step_uses(builds[0]) == IMAGE_BUILD_PUSH_ACTION
    assert _step_mapping(builds[0], "with") == IMAGE_BUILD_INPUTS


PUBLISH_IMAGE_CONTRACT_MUTATIONS = [
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, "    needs: sign\n", "    needs: release\n"),
        {"needs-sign"},
        id="change-needs-to-release",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "    if: startsWith(github.ref, 'refs/tags/v')\n",
            "    if: github.ref == 'refs/heads/main'\n",
        ),
        {"tag-guard"},
        id="change-tag-guard",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "      contents: read\n",
            "      contents: read\n      contents: write\n",
        ),
        {"contents-write", "contents-read"},
        id="add-contents-write",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, "      packages: write\n", ""),
        {"packages-write", "only-packages-writer"},
        id="drop-packages-write",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, "      contents: read\n", "      contents: write\n"),
        {"contents-read", "contents-write"},
        id="contents-read-becomes-write",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "publish-github",
            "    permissions:\n      contents: write\n",
            "    permissions:\n      contents: write\n      packages: write\n",
        ),
        {"only-packages-writer"},
        id="second-job-gets-packages-write",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, IMAGE_LOGIN_ACTION, "docker/login-action@v4"),
        {"login-action-pinned"},
        id="unpin-login-action",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, "          registry: ghcr.io\n", "          registry: docker.io\n"),
        {"login-inputs"},
        id="change-login-registry",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "          username: ${{ github.actor }}\n",
            "          username: release-bot\n",
        ),
        {"login-inputs"},
        id="change-login-username",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "          password: ${{ secrets.GITHUB_TOKEN }}\n",
            "          password: ${{ secrets.GHCR_PAT }}\n",
        ),
        {"login-inputs", "credential-secret"},
        id="login-password-becomes-pat",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, IMAGE_QEMU_ACTION, "docker/setup-qemu-action@v4"),
        {"qemu-pinned"},
        id="unpin-qemu-action",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, IMAGE_BUILDX_ACTION, "docker/setup-buildx-action@v4"),
        {"buildx-pinned"},
        id="unpin-buildx-action",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, IMAGE_JOB, IMAGE_BUILD_PUSH_ACTION, "docker/build-push-action@v7"
        ),
        {"build-push-pinned"},
        id="unpin-build-push-action",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, "          context: .\n", "          context: dist\n"),
        {"input-context"},
        id="change-build-context",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "          platforms: linux/amd64,linux/arm64\n",
            "          platforms: linux/amd64\n",
        ),
        {"input-platforms"},
        id="drop-linux-arm64",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, IMAGE_JOB, "          push: true\n", "          push: false\n"),
        {"input-push"},
        id="push-becomes-false",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "          tags: ${{ env.IMAGE }}:${{ github.ref_name }}\n",
            "          tags: ${{ env.IMAGE }}:latest\n",
        ),
        {"input-tags"},
        id="change-image-tag",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "          labels: org.opencontainers.image.source=https://github.com/HugoXK/janus\n",
            "          labels: org.opencontainers.image.source=https://example.invalid/janus\n",
        ),
        {"input-labels"},
        id="change-oci-source-label",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, IMAGE_JOB, "          cache-from: type=gha\n", "          cache-from: type=registry\n"
        ),
        {"input-cache-from"},
        id="change-cache-from",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, IMAGE_JOB, "          cache-to: type=gha,mode=max\n", "          cache-to: type=gha\n"
        ),
        {"input-cache-to"},
        id="drop-cache-max-mode",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            "    timeout-minutes: 45\n",
            "    timeout-minutes: 45\n    continue-on-error: true\n",
        ),
        {"continue-on-error"},
        id="add-continue-on-error",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            IMAGE_JOB,
            '          grep -q "linux/arm64" /tmp/image-manifest.txt\n',
            '          grep -q "linux/arm64" /tmp/image-manifest.txt || true\n',
        ),
        {"or-true"},
        id="swallow-arm64-check",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), PUBLISH_IMAGE_CONTRACT_MUTATIONS)
def test_each_publish_image_contract_mutation_is_caught(mutate, expected) -> None:
    workflow = read(RELEASE_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    problems = set(_publish_image_contract_problems(mutated))
    assert expected <= problems, sorted(problems)


# --- #1065: pin release.yml per-job permissions, timeouts and checkout isolation ---

RELEASE_JOB_PERMISSIONS = {
    "gate": {"contents": "read", "checks": "read"},
    "release": {"contents": "read"},
    "sign": {"contents": "read"},
    "publish-pypi": {"id-token": "write"},
    "publish-image": {"contents": "read", "packages": "write"},
    "publish-github": {"contents": "write"},
    "report-pypi": {"contents": "read"},
}
RELEASE_JOB_TIMEOUTS = {
    "gate": "10",
    "release": "30",
    "sign": "10",
    "publish-pypi": "10",
    "publish-image": "45",
    "publish-github": "10",
    "report-pypi": "5",
}
RELEASE_WRITE_SCOPE_OWNERS = {
    "contents": "publish-github",
    "packages": "publish-image",
    "id-token": "publish-pypi",
}
RELEASE_CHECKOUT_JOBS = set(RELEASE_JOBS) - {"publish-pypi", "report-pypi"}


def _release_checkout_steps(workflow: str) -> list[tuple[str, str]]:
    return [
        (job, step)
        for job, block in job_blocks(workflow).items()
        for step in _job_steps(block)
        if (_step_uses(step) or "").startswith("actions/checkout@")
    ]


def _release_job_hygiene_problems(workflow: str) -> list[str]:
    """Every way the workflow could break per-job least privilege or isolation."""

    problems: list[str] = []
    blocks = job_blocks(workflow)
    for job in RELEASE_JOBS:
        block = blocks.get(job)
        if block is None:
            problems.append("jobs-missing")
            continue
        if _job_permissions(block) != RELEASE_JOB_PERMISSIONS[job]:
            problems.append("permissions")
        if _job_scalar(block, "timeout-minutes") != RELEASE_JOB_TIMEOUTS[job]:
            problems.append("timeout")
        if "continue-on-error" in block:
            problems.append("continue-on-error")
    for scope, owner in RELEASE_WRITE_SCOPE_OWNERS.items():
        writers = [
            job
            for job, block in blocks.items()
            if _job_permissions(block).get(scope) == "write"
        ]
        if writers != [owner]:
            problems.append("write-scope")
    checkouts = _release_checkout_steps(workflow)
    if {job for job, _ in checkouts} != RELEASE_CHECKOUT_JOBS:
        problems.append("checkouts-missing")
    for _, step in checkouts:
        if _step_mapping(step, "with").get("persist-credentials") != "false":
            problems.append("persist-credentials")
    return list(dict.fromkeys(problems))


def test_release_job_hygiene_contract_holds_for_the_checked_in_workflow() -> None:
    assert _release_job_hygiene_problems(read(RELEASE_WORKFLOW)) == []


def test_release_job_permissions_are_exactly_pinned() -> None:
    blocks = job_blocks(read(RELEASE_WORKFLOW))
    actual = {job: _job_permissions(blocks[job]) for job in RELEASE_JOBS}
    assert actual == RELEASE_JOB_PERMISSIONS
    for scope, owner in RELEASE_WRITE_SCOPE_OWNERS.items():
        writers = [
            job
            for job in RELEASE_JOBS
            if _job_permissions(blocks[job]).get(scope) == "write"
        ]
        assert writers == [owner], scope


def test_release_job_timeouts_are_exactly_pinned() -> None:
    blocks = job_blocks(read(RELEASE_WORKFLOW))
    actual = {
        job: _job_scalar(blocks[job], "timeout-minutes") for job in RELEASE_JOBS
    }
    assert actual == RELEASE_JOB_TIMEOUTS


def test_release_jobs_and_steps_never_set_continue_on_error() -> None:
    assert re.search(
        r"(?m)^\s*continue-on-error\s*:", read(RELEASE_WORKFLOW)
    ) is None


def test_every_release_checkout_disables_persisted_credentials() -> None:
    checkouts = _release_checkout_steps(read(RELEASE_WORKFLOW))
    assert {job for job, _ in checkouts} == RELEASE_CHECKOUT_JOBS
    for job, step in checkouts:
        assert _step_mapping(step, "with") == {"persist-credentials": "false"}, job


RELEASE_JOB_HYGIENE_MUTATIONS = [
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "sign",
            "      contents: read\n",
            "      contents: read\n      contents: write\n",
        ),
        {"permissions", "write-scope"},
        id="grant-contents-write-to-sign",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "gate",
            "      checks: read\n",
            "      checks: read\n      packages: write\n",
        ),
        {"permissions", "write-scope"},
        id="grant-packages-write-to-gate",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, "gate", "      checks: read\n", ""),
        {"permissions"},
        id="drop-checks-read",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, "gate", "    timeout-minutes: 10\n", ""),
        {"timeout"},
        id="drop-gate-timeout",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "release", "    timeout-minutes: 30\n", "    timeout-minutes: 20\n"
        ),
        {"timeout"},
        id="shorten-release-timeout",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, "publish-image", "    timeout-minutes: 45\n", ""),
        {"timeout"},
        id="drop-publish-image-timeout",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "release",
            "    timeout-minutes: 30\n",
            "    timeout-minutes: 30\n    continue-on-error: true\n",
        ),
        {"continue-on-error"},
        id="add-job-continue-on-error",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "gate",
            "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7\n"
            "        with:\n"
            "          persist-credentials: false\n",
            "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7\n"
            "        continue-on-error: true\n",
        ),
        {"continue-on-error", "persist-credentials"},
        id="add-step-continue-on-error-and-drop-credentials",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "publish-image",
            "        with:\n          persist-credentials: false\n",
            "        with:\n          persist-credentials: true\n",
        ),
        {"persist-credentials"},
        id="enable-persisted-credentials-in-publish-image",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "sign",
            "        with:\n          persist-credentials: false\n",
            "",
        ),
        {"persist-credentials"},
        id="drop-persist-credentials-in-sign",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), RELEASE_JOB_HYGIENE_MUTATIONS)
def test_each_release_job_hygiene_mutation_is_caught(mutate, expected) -> None:
    workflow = read(RELEASE_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    problems = set(_release_job_hygiene_problems(mutated))
    assert expected <= problems, sorted(problems)


# --- #1070: pin release.yml artifact handoff between release, sign and publish ---

RELEASE_ARTIFACT_UPLOAD = "actions/upload-artifact"
RELEASE_ARTIFACT_DOWNLOAD = "actions/download-artifact"
RELEASE_ARTIFACT_KEYS = ("name", "path", "if-no-files-found")
RELEASE_PUBLISH_JOBS = ("publish-pypi", "publish-github")
RELEASE_ARTIFACT_HANDOFFS: dict[str, list[tuple[str, dict[str, str]]]] = {
    "release": [
        ("upload", {"name": "dist", "path": "dist", "if-no-files-found": "error"}),
    ],
    "sign": [
        ("download", {"name": "dist", "path": "dist"}),
        (
            "upload",
            {"name": "signed-dist", "path": "dist", "if-no-files-found": "error"},
        ),
    ],
    "publish-pypi": [
        ("download", {"name": "signed-dist", "path": "dist"}),
    ],
    "publish-github": [
        ("download", {"name": "signed-dist", "path": "dist"}),
    ],
}


def _release_artifact_steps(block: str, verb: str) -> list[str]:
    action = (
        RELEASE_ARTIFACT_UPLOAD if verb == "upload" else RELEASE_ARTIFACT_DOWNLOAD
    )
    return [
        step
        for step in _job_steps(block)
        if (_step_uses(step) or "").startswith(action + "@")
    ]


def _release_artifact_handoff_problems(workflow: str) -> list[str]:
    """Every way an artifact handoff could lose bytes or feed a publish job wrong ones."""

    problems: list[str] = []
    blocks = job_blocks(workflow)
    for job, expected in RELEASE_ARTIFACT_HANDOFFS.items():
        block = blocks.get(job)
        if block is None:
            problems.append(f"{job}: job missing")
            continue
        for verb in ("upload", "download"):
            wanted = [mapping for kind, mapping in expected if kind == verb]
            actual = _release_artifact_steps(block, verb)
            if len(actual) != len(wanted):
                problems.append(
                    f"{job}: {verb} step count expected {len(wanted)}, got {len(actual)}"
                )
                continue
            for want, step in zip(wanted, actual):
                got = _step_mapping(step, "with")
                for key in RELEASE_ARTIFACT_KEYS:
                    if got.get(key) != want.get(key):
                        problems.append(
                            f"{job}: {verb} {key} expected {want.get(key)!r}, "
                            f"got {got.get(key)!r}"
                        )
    for job in RELEASE_PUBLISH_JOBS:
        for step in _release_artifact_steps(blocks[job], "download"):
            if _step_mapping(step, "with").get("name") == "dist":
                problems.append(
                    f"{job}: download name 'dist' is the unsigned artifact "
                    "(expected 'signed-dist')"
                )
    return problems


def test_release_artifact_handoff_contract_holds_for_the_checked_in_workflow() -> None:
    assert _release_artifact_handoff_problems(read(RELEASE_WORKFLOW)) == []


def test_release_artifact_handoff_pins_every_upload_and_download() -> None:
    blocks = job_blocks(read(RELEASE_WORKFLOW))
    for job, expected in RELEASE_ARTIFACT_HANDOFFS.items():
        for verb in ("upload", "download"):
            steps = _release_artifact_steps(blocks[job], verb)
            assert [
                _step_mapping(step, "with") for step in steps
            ] == [mapping for kind, mapping in expected if kind == verb], (job, verb)


def test_both_publish_jobs_download_only_the_signed_artifact() -> None:
    blocks = job_blocks(read(RELEASE_WORKFLOW))
    for job in RELEASE_PUBLISH_JOBS:
        steps = _release_artifact_steps(blocks[job], "download")
        assert steps, job
        assert [
            _step_mapping(step, "with").get("name") for step in steps
        ] == ["signed-dist"] * len(steps), job


RELEASE_ARTIFACT_HANDOFF_MUTATIONS = [
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "release", "          if-no-files-found: error\n", ""
        ),
        ("release", "if-no-files-found", "error"),
        id="release-upload-without-if-no-files-found",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "release", "          name: dist\n", "          name: signed-dist\n"
        ),
        ("release", "name", "signed-dist"),
        id="release-upload-wrong-name",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "sign", "          path: dist\n", "          path: build\n"
        ),
        ("sign", "path", "build"),
        id="sign-download-wrong-path",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "sign", "          name: signed-dist\n", "          name: dist\n"
        ),
        ("sign", "name", "dist"),
        id="sign-upload-unsigned-name",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "publish-github",
            "          name: signed-dist\n",
            "          name: dist\n",
        ),
        ("publish-github", "name", "dist"),
        id="publish-github-downloads-unsigned-dist",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "sign", "          if-no-files-found: error\n", ""
        ),
        ("sign", "if-no-files-found", "error"),
        id="sign-upload-without-if-no-files-found",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), RELEASE_ARTIFACT_HANDOFF_MUTATIONS)
def test_each_release_artifact_handoff_mutation_is_caught(
    mutate, expected: tuple[str, str, str]
) -> None:
    workflow = read(RELEASE_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    job, key, value = expected
    problems = _release_artifact_handoff_problems(mutated)
    assert any(
        job in problem and key in problem and value in problem
        for problem in problems
    ), (expected, problems)


# --- #1071: pin weekly-release.yml per-job permissions, timeouts and token scoping ---

WEEKLY_RELEASE_JOB_PERMISSIONS = {
    "plan": {"contents": "read"}, "open": {"contents": "write", "pull-requests": "write"},
    "first": {"contents": "write", "actions": "write"}, "tag": {"contents": "write", "actions": "write"},
}
WEEKLY_RELEASE_JOB_TIMEOUTS = {"plan": "30", "open": "20", "first": "30", "tag": "30"}
WEEKLY_RELEASE_OPEN_STEPS = ("Credential", "Open")
WEEKLY_RELEASE_SECRET = re.compile(r"secrets\.([A-Za-z0-9_]+)")
WEEKLY_RELEASE_STEP_NAME = re.compile(r"(?m)^name:[ \t]*(.*)$")


def _weekly_step_name(step: str) -> str:
    match = WEEKLY_RELEASE_STEP_NAME.search(step)
    return match.group(1).split(" #", 1)[0].strip() if match else ""


def _weekly_job_contract_problems(workflow: str) -> list[str]:
    """Every way the workflow could widen a permission, timeout or token scope."""

    problems: list[str] = []
    inline, bodies = _release_sections(workflow)
    top_inline = inline.get("permissions", "")
    top_entries = _release_mapping(bodies.get("permissions", ""), 2)
    top_map = [(key, value) for key, value, _ in top_entries]
    if top_inline or top_map != [("contents", "read")] or any(
        sub for _, _, sub in top_entries
    ):
        shown = top_inline or ", ".join(f"{key}: {value}" for key, value in top_map)
        problems.append(
            f"top-level permissions: {shown!r} (expected contents: read only)"
        )
    prefix = workflow.split("\njobs:\n", 1)[0]
    if "secrets.RELEASE_OPEN_TOKEN" in prefix:
        problems.append(
            "top-level: RELEASE_OPEN_TOKEN referenced (allowed only in open)"
        )
    blocks = job_blocks(workflow)
    for job in WEEKLY_RELEASE_JOB_PERMISSIONS:
        if job not in blocks:
            problems.append(f"{job}: job missing")
    for job in blocks:
        if job not in WEEKLY_RELEASE_JOB_PERMISSIONS:
            problems.append(f"{job}: unexpected job")
    for job, expected in WEEKLY_RELEASE_JOB_PERMISSIONS.items():
        block = blocks.get(job)
        if block is None:
            continue
        actual = _job_permissions(block)
        for key in sorted(set(actual) | set(expected)):
            if actual.get(key) != expected.get(key):
                problems.append(
                    f"{job}: permissions {key}: {actual.get(key, 'absent')}"
                    f" (expected {expected.get(key, 'absent')})"
                )
        actual_timeout = _job_scalar(block, "timeout-minutes")
        expected_timeout = WEEKLY_RELEASE_JOB_TIMEOUTS[job]
        if actual_timeout != expected_timeout:
            problems.append(
                f"{job}: timeout-minutes {actual_timeout!r}"
                f" (expected {expected_timeout!r})"
            )
        flag = re.search(r"(?m)^\s*continue-on-error\s*:\s*(.*)$", block)
        if flag is not None:
            value = flag.group(1).split(" #", 1)[0].strip()
            if value != "false":
                problems.append(f"{job}: continue-on-error: {value} (must not be set)")
        secrets_used = WEEKLY_RELEASE_SECRET.findall(block)
        if job == "open":
            steps = _job_steps(block)
            allowed = [
                step
                for step in steps
                if _weekly_step_name(step) in WEEKLY_RELEASE_OPEN_STEPS
            ]
            for name in WEEKLY_RELEASE_OPEN_STEPS:
                if not any(
                    _weekly_step_name(step) == name
                    and "secrets.RELEASE_OPEN_TOKEN" in step
                    for step in steps
                ):
                    problems.append(
                        f"{job}: step {name} must reference secrets.RELEASE_OPEN_TOKEN"
                    )
            in_allowed = sum(
                step.count("secrets.RELEASE_OPEN_TOKEN") for step in allowed
            )
            if block.count("secrets.RELEASE_OPEN_TOKEN") != in_allowed:
                problems.append(
                    f"{job}: RELEASE_OPEN_TOKEN referenced outside"
                    " Credential/Open steps"
                )
            for secret in sorted(
                set(secrets_used) - {"RELEASE_OPEN_TOKEN", "GITHUB_TOKEN"}
            ):
                problems.append(
                    f"{job}: secrets.{secret} referenced"
                    " (expected only RELEASE_OPEN_TOKEN)"
                )
        else:
            if "secrets.RELEASE_OPEN_TOKEN" in block:
                problems.append(
                    f"{job}: RELEASE_OPEN_TOKEN referenced (allowed only in open)"
                )
            for secret in sorted(set(secrets_used) - {"GITHUB_TOKEN"}):
                problems.append(
                    f"{job}: secrets.{secret} referenced"
                    " (expected secrets.GITHUB_TOKEN only)"
                )
            if "secrets.GITHUB_TOKEN" not in block:
                problems.append(f"{job}: missing secrets.GITHUB_TOKEN reference")
    return list(dict.fromkeys(problems))


def test_weekly_release_job_contract_holds_for_the_checked_in_workflow() -> None:
    assert _weekly_job_contract_problems(read(WEEKLY_RELEASE_WORKFLOW)) == []


def test_weekly_release_job_permissions_and_timeouts_are_exactly_pinned() -> None:
    blocks = job_blocks(read(WEEKLY_RELEASE_WORKFLOW))
    assert list(blocks) == ["plan", "open", "first", "tag"]
    actual = {job: _job_permissions(block) for job, block in blocks.items()}
    assert actual == WEEKLY_RELEASE_JOB_PERMISSIONS
    assert [_job_scalar(block, "timeout-minutes") for block in blocks.values()] == [
        "30", "20", "30", "30"
    ]


WEEKLY_RELEASE_JOB_CONTRACT_MUTATIONS = [
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "plan",
            "      contents: read\n",
            "      contents: read\n      contents: write\n",
        ),
        {"plan: permissions contents: write (expected read)"},
        id="add-contents-write-to-plan",
    ),
    pytest.param(
        lambda wf: _replace_in_job(wf, "open", "    timeout-minutes: 20\n", ""),
        {"open: timeout-minutes None (expected '20')"},
        id="drop-open-timeout",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "first",
            "      actions: write\n",
            "      actions: write\n      id-token: write\n",
        ),
        {"first: permissions id-token: write (expected absent)"},
        id="add-id-token-write",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "plan",
            "          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n",
            "          GH_TOKEN: ${{ secrets.RELEASE_OPEN_TOKEN }}\n",
        ),
        {
            "plan: RELEASE_OPEN_TOKEN referenced (allowed only in open)",
            "plan: missing secrets.GITHUB_TOKEN reference",
        },
        id="move-release-open-token-into-plan",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "tag",
            "    timeout-minutes: 30\n",
            "    timeout-minutes: 30\n    continue-on-error: true\n",
        ),
        {"tag: continue-on-error: true (must not be set)"},
        id="add-job-continue-on-error",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf, "open",
            "    timeout-minutes: 20\n",
            "    timeout-minutes: 30\n",
        ),
        {"open: timeout-minutes '30' (expected '20')"},
        id="change-open-timeout",
    ),
    pytest.param(
        lambda wf: wf.replace("permissions:\n  contents: read\n", "permissions: write-all\n", 1),
        {"top-level permissions: 'write-all' (expected contents: read only)"},
        id="top-level-write-all",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), WEEKLY_RELEASE_JOB_CONTRACT_MUTATIONS)
def test_each_weekly_release_job_contract_mutation_is_caught(mutate, expected) -> None:
    workflow = read(WEEKLY_RELEASE_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    problems = set(_weekly_job_contract_problems(mutated))
    assert expected <= problems, sorted(problems)


# --- #1076: pin nightly.yml schedule, job graph, timeouts and permissions ---

NIGHTLY_WORKFLOW = ".github/workflows/nightly.yml"
NIGHTLY_TRIGGERS = ("schedule", "workflow_dispatch")
NIGHTLY_CRON = "17 19 * * *"
NIGHTLY_JOBS = ("demo", "benchmark", "fuzz")
NIGHTLY_JOB_NAMES = {
    "demo": "nightly demo and tests",
    "benchmark": "nightly as-of budgets",
    "fuzz": "nightly property sweep (500 examples)",
}
NIGHTLY_TIMEOUTS = {"demo": "20", "benchmark": "30", "fuzz": "20"}


def _nightly_runs(block: str) -> list[str]:
    runs: list[str] = []
    for step in _job_steps(block):
        match = re.search(r"(?m)^run:[ \t]*(.*)$", step)
        if match is not None:
            runs.append(match.group(1).split(" #", 1)[0].strip())
    return runs


def _nightly_contract_problems(workflow: str) -> list[str]:
    """Every way nightly.yml could lose its safety-net schedule or job graph."""

    problems: list[str] = []
    inline, bodies = _release_sections(workflow)
    if inline.get("on", ""):
        problems.append(f"trigger: expected block mapping, got {inline['on']!r}")
    triggers = _release_mapping(bodies.get("on", ""), 2)
    trigger_keys = [key for key, _, _ in triggers]
    for key in NIGHTLY_TRIGGERS:
        if key not in trigger_keys:
            problems.append(f"trigger: {key} missing; expected exactly {list(NIGHTLY_TRIGGERS)}")
    for key in trigger_keys:
        if key not in NIGHTLY_TRIGGERS:
            problems.append(f"trigger: {key} unexpected; allowed {list(NIGHTLY_TRIGGERS)}")
    if len(trigger_keys) != len(set(trigger_keys)):
        problems.append(f"trigger: duplicate trigger keys in {trigger_keys}")
    for key, value, subbody in triggers:
        if key == "schedule":
            crons = _weekly_schedule_crons(subbody)
            if value or crons != [NIGHTLY_CRON]:
                problems.append(f"trigger schedule: cron expected {NIGHTLY_CRON!r}, got {crons!r}")
        elif key == "workflow_dispatch":
            filtered = [
                line.strip() for line in subbody.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            if value or filtered:
                problems.append(
                    f"trigger workflow_dispatch: expected empty, got {value or filtered!r}"
                )

    permission_entries = _release_mapping(bodies.get("permissions", ""), 2)
    permissions = [(name, val) for name, val, _ in permission_entries]
    if inline.get("permissions", "") or permissions != [("contents", "read")] or any(
        subbody for _, _, subbody in permission_entries
    ):
        got = inline.get("permissions") or permissions
        problems.append(f"permissions: expected contents: read, got {got!r}")

    if "\njobs:\n" not in workflow:
        problems.append("jobs: missing jobs block")
        return list(dict.fromkeys(problems))
    blocks = job_blocks(workflow)
    got_jobs = list(blocks)
    if got_jobs != list(NIGHTLY_JOBS):
        problems.append(f"jobs: expected order {list(NIGHTLY_JOBS)}, got {got_jobs}")
    for job in NIGHTLY_JOBS:
        block = blocks.get(job)
        if block is None:
            problems.append(f"{job}: job missing")
            continue
        name = _job_scalar(block, "name")
        if name != NIGHTLY_JOB_NAMES[job]:
            problems.append(f"{job}: name expected {NIGHTLY_JOB_NAMES[job]!r}, got {name!r}")
        runs_on = _job_scalar(block, "runs-on")
        if runs_on != "ubuntu-latest":
            problems.append(f"{job}: runs-on expected 'ubuntu-latest', got {runs_on!r}")
        timeout = _job_scalar(block, "timeout-minutes")
        if timeout != NIGHTLY_TIMEOUTS[job]:
            problems.append(f"{job}: timeout-minutes expected {NIGHTLY_TIMEOUTS[job]}, got {timeout!r}")
        job_permissions = _job_permissions(block)
        if job_permissions:
            problems.append(f"{job}: permissions expected none, got {job_permissions!r}")
        for match in re.finditer(r"(?m)^[ \t]*continue-on-error:[ \t]*(.*)$", block):
            val = match.group(1).split(" #", 1)[0].strip().strip("'\"")
            if val.lower() in {"true", "yes", "on", "1"}:
                problems.append(f"{job}: continue-on-error expected none, got {val!r}")
        runs = _nightly_runs(block)
        if job == "benchmark" and not any(
            re.search(r"(?:^|\s)-m\s+benchmark(?:\s|$)", run) for run in runs
        ):
            problems.append(f"benchmark: run expected '-m benchmark', got {runs!r}")
        if job == "fuzz" and "make fuzz" not in runs:
            problems.append(f"fuzz: run expected 'make fuzz', got {runs!r}")
    for job in blocks:
        if job not in NIGHTLY_JOBS:
            problems.append(f"{job}: unexpected job")
    return list(dict.fromkeys(problems))


def test_nightly_contract_holds_for_the_checked_in_workflow() -> None:
    assert _nightly_contract_problems(read(NIGHTLY_WORKFLOW)) == []


def test_nightly_permissions_and_job_graph_are_exact() -> None:
    inline, bodies = _release_sections(read(NIGHTLY_WORKFLOW))
    assert inline.get("permissions", "") == ""
    assert _release_mapping(bodies["permissions"], 2) == [("contents", "read", "")]
    blocks = job_blocks(read(NIGHTLY_WORKFLOW))
    assert list(blocks) == list(NIGHTLY_JOBS)
    for job in NIGHTLY_JOBS:
        assert _job_scalar(blocks[job], "name") == NIGHTLY_JOB_NAMES[job], job
        assert _job_scalar(blocks[job], "runs-on") == "ubuntu-latest", job
        assert _job_scalar(blocks[job], "timeout-minutes") == NIGHTLY_TIMEOUTS[job], job
        assert _job_permissions(blocks[job]) == {}, job
        assert not re.search(r"(?m)^[ \t]*continue-on-error:[ \t]*true\b", blocks[job]), job


NIGHTLY_CONTRACT_MUTATIONS = [
    pytest.param(
        lambda wf: wf.replace("'17 19 * * *'", "'17 20 * * *'"),
        ("schedule", "cron", "17 20 * * *"),
        id="cron-changed",
    ),
    pytest.param(
        lambda wf: wf.replace("  workflow_dispatch:\n", "", 1),
        ("workflow_dispatch", "trigger", "missing"),
        id="workflow-dispatch-dropped",
    ),
    pytest.param(
        lambda wf: wf.replace("  workflow_dispatch:\n", "  workflow_dispatch:\n  push:\n", 1),
        ("push", "trigger", "unexpected"),
        id="push-trigger-added",
    ),
    pytest.param(
        lambda wf: wf.split("\n  fuzz:\n", 1)[0] + "\n",
        ("fuzz", "job", "missing"),
        id="fuzz-job-removed",
    ),
    pytest.param(
        lambda wf: wf.replace("  fuzz:\n", "  fuzz2:\n", 1),
        ("fuzz2", "unexpected", "job"),
        id="job-renamed",
    ),
    pytest.param(
        lambda wf: wf + "\n  extra:\n    name: extra\n    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 5\n    steps:\n      - run: echo hi\n",
        ("extra", "unexpected", "job"),
        id="job-added",
    ),
    pytest.param(
        lambda wf: wf.replace("    timeout-minutes: 30\n", "    timeout-minutes: 20\n", 1),
        ("benchmark", "timeout-minutes", "20"),
        id="benchmark-timeout-changed",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "  demo:\n", "  demo:\n    permissions:\n      contents: write\n", 1
        ),
        ("demo", "permissions", "write"),
        id="job-gains-contents-write",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "      - run: uv run pytest -q\n",
            "      - run: uv run pytest -q\n        continue-on-error: true\n",
            1,
        ),
        ("demo", "continue-on-error", "true"),
        id="continue-on-error-added",
    ),
    pytest.param(
        lambda wf: wf.replace("-m benchmark", "-m smoke", 1),
        ("benchmark", "run", "-m smoke"),
        id="benchmark-marker-replaced",
    ),
]


@pytest.mark.parametrize(("mutate", "expected"), NIGHTLY_CONTRACT_MUTATIONS)
def test_each_nightly_contract_mutation_is_caught(
    mutate, expected: tuple[str, str, str]
) -> None:
    workflow = read(NIGHTLY_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    job, key, value = expected
    problems = _nightly_contract_problems(mutated)
    assert any(
        job in problem and key in problem and value in problem
        for problem in problems
    ), (expected, problems)


# --- #1077: pin secret-canary.yml schedule, permissions and gitleaks download ---

SECRET_CANARY_WORKFLOW = ".github/workflows/secret-canary.yml"
SECRET_CANARY_CRON = "23 18 * * 1"
SECRET_CANARY_VERSION = "8.28.0"
SECRET_CANARY_SHA256 = (
    "a65b5253807a68ac0cafa4414031fd740aeb55f54fb7e55f386acb52e6a840eb"
)
SECRET_CANARY_MODES = ("red", "green")
SECRET_CANARY_RED_STEP = (
    "      - name: A planted canary must turn the scanner red\n"
    "        run: bash scripts/secret_canary.sh red\n"
)
SECRET_CANARY_GREEN_STEP = (
    "      - name: A clean tree must stay green\n"
    "        run: bash scripts/secret_canary.sh green\n"
)


def _secret_canary_run(step: str) -> str:
    """The command body of a step: inline ``run:`` value or block scalar body."""

    match = re.search(r"(?m)^run:[ \t]*(.*)$", step)
    if match is None:
        return ""
    inline = match.group(1).split(" #", 1)[0].strip()
    if inline and inline not in ("|", ">", "|-", ">-"):
        return inline
    return step[match.end() :]


def _secret_canary_contract_problems(workflow: str) -> list[str]:
    """Every way secret-canary.yml could stop verifying or scanning."""

    problems: list[str] = []
    inline, bodies = _release_sections(workflow)

    if inline.get("on", ""):
        problems.append(f"trigger: expected block mapping, got {inline['on']!r}")
    triggers = _release_mapping(bodies.get("on", ""), 2)
    trigger_keys = [key for key, _, _ in triggers]
    if len(trigger_keys) != len(set(trigger_keys)):
        problems.append(f"trigger: duplicate trigger keys in {trigger_keys}")
    for required in ("schedule", "workflow_dispatch"):
        if required not in trigger_keys:
            problems.append(
                f"trigger: {required} missing; expected exactly"
                " ['schedule', 'workflow_dispatch']"
            )
    for key in trigger_keys:
        if key not in ("schedule", "workflow_dispatch"):
            problems.append(
                f"trigger: {key} unexpected; allowed ['schedule', 'workflow_dispatch']"
            )
    for key, value, subbody in triggers:
        if key == "schedule":
            crons = _weekly_schedule_crons(subbody)
            if value or crons != [SECRET_CANARY_CRON]:
                problems.append(
                    f"trigger schedule: cron expected {SECRET_CANARY_CRON!r},"
                    f" got {crons!r}"
                )
        elif key == "workflow_dispatch":
            filtered = [
                line.strip()
                for line in subbody.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            if value or filtered:
                problems.append(
                    f"trigger workflow_dispatch: expected empty,"
                    f" got {value or filtered!r}"
                )

    permission_entries = _release_mapping(bodies.get("permissions", ""), 2)
    permissions = [(name, val) for name, val, _ in permission_entries]
    if inline.get("permissions", "") or permissions != [("contents", "read")] or any(
        subbody for _, _, subbody in permission_entries
    ):
        got = inline.get("permissions") or permissions
        problems.append(f"permissions: expected contents: read, got {got!r}")

    if "\njobs:\n" not in workflow:
        problems.append("jobs: missing jobs block")
        return list(dict.fromkeys(problems))
    blocks = job_blocks(workflow)
    for job in blocks:
        if job != "canary":
            problems.append(f"{job}: unexpected job")
    block = blocks.get("canary")
    if block is None:
        problems.append("canary: job missing")
        return list(dict.fromkeys(problems))

    runs_on = _job_scalar(block, "runs-on")
    if runs_on != "ubuntu-latest":
        problems.append(f"canary: runs-on expected 'ubuntu-latest', got {runs_on!r}")
    timeout = _job_scalar(block, "timeout-minutes")
    if timeout != "10":
        problems.append(f"canary: timeout-minutes expected '10', got {timeout!r}")
    job_permissions = _job_permissions(block)
    if job_permissions:
        problems.append(f"canary: permissions expected none, got {job_permissions!r}")
    elif any(
        line.strip().startswith("permissions:")
        and not line.lstrip().startswith("#")
        for line in block.splitlines()
    ):
        problems.append("canary: permissions expected none, got step-level permissions")
    for match in re.finditer(r"(?m)^[ \t]*continue-on-error:[ \t]*(.*)$", block):
        value = match.group(1).split(" #", 1)[0].strip().strip("'\"")
        if value.lower() != "false":
            problems.append(f"canary: continue-on-error: {value} (must not be set)")

    steps = _job_steps(block)
    mode_steps: dict[str, list[int]] = {"red": [], "green": []}
    install: list[tuple[int, str]] = []
    for index, step in enumerate(steps):
        run = _secret_canary_run(step)
        for mode in SECRET_CANARY_MODES:
            if re.search(rf"\bbash\s+scripts/secret_canary\.sh\s+{mode}\b", run):
                mode_steps[mode].append(index)
        if (
            re.search(r"(?m)^\s*(?:version|sha256)=", run)
            or "gitleaks_${version}_linux_x64.tar.gz" in run
        ):
            install.append((index, step))

    if len(install) != 1:
        problems.append(
            f"install: expected exactly one gitleaks install step, got {len(install)}"
        )
    else:
        index, step = install[0]
        label = _weekly_step_name(step) or f"step[{index}]"
        run = _secret_canary_run(step)
        version_match = re.search(r"(?m)^\s*version=([^\s#]+)", run)
        version = version_match.group(1) if version_match is not None else None
        if version != SECRET_CANARY_VERSION:
            problems.append(
                f"{label}: version expected {SECRET_CANARY_VERSION!r}, got {version!r}"
            )
        sha_match = re.search(r"(?m)^\s*sha256=([0-9a-fA-F]+)", run)
        sha = sha_match.group(1) if sha_match is not None else None
        if sha != SECRET_CANARY_SHA256:
            problems.append(
                f"{label}: sha256 expected {SECRET_CANARY_SHA256!r}, got {sha!r}"
            )
        verify = re.search(r"sha256sum\s+-c\s+-", run)
        extract = re.search(r"(?m)^\s*tar\s+-x", run)
        if verify is None:
            problems.append(f"{label}: sha256sum -c - verification missing")
        if extract is None:
            problems.append(f"{label}: tar extraction missing")
        if verify is not None and extract is not None and verify.start() > extract.start():
            problems.append(f"{label}: sha256sum -c - must run before tar extraction")

    for mode in SECRET_CANARY_MODES:
        hits = mode_steps[mode]
        if not hits:
            problems.append(
                f"canary: {mode} canary step missing"
                f" (expected bash scripts/secret_canary.sh {mode})"
            )
        elif len(hits) > 1:
            problems.append(f"canary: {mode} canary step repeated ({len(hits)} times)")
    if (
        mode_steps["red"]
        and mode_steps["green"]
        and mode_steps["red"][0] > mode_steps["green"][0]
    ):
        problems.append("canary: red canary step must run before green")
    return list(dict.fromkeys(problems))


def test_secret_canary_contract_holds_for_the_checked_in_workflow() -> None:
    assert _secret_canary_contract_problems(read(SECRET_CANARY_WORKFLOW)) == []


def test_secret_canary_triggers_are_exactly_schedule_cron_and_dispatch() -> None:
    inline, bodies = _release_sections(read(SECRET_CANARY_WORKFLOW))
    assert inline.get("on", "") == ""
    triggers = _release_mapping(bodies["on"], 2)
    assert [(key, value) for key, value, _ in triggers] == [
        ("schedule", ""),
        ("workflow_dispatch", ""),
    ]
    subbodies = {key: subbody for key, _, subbody in triggers}
    assert _weekly_schedule_crons(subbodies["schedule"]) == [SECRET_CANARY_CRON]
    assert not [
        line
        for line in subbodies["workflow_dispatch"].splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_secret_canary_permissions_job_and_modes_are_exact() -> None:
    workflow = read(SECRET_CANARY_WORKFLOW)
    inline, bodies = _release_sections(workflow)
    assert inline.get("permissions", "") == ""
    assert _release_mapping(bodies["permissions"], 2) == [("contents", "read", "")]
    blocks = job_blocks(workflow)
    assert list(blocks) == ["canary"]
    block = blocks["canary"]
    assert _job_scalar(block, "runs-on") == "ubuntu-latest"
    assert _job_scalar(block, "timeout-minutes") == "10"
    assert _job_permissions(block) == {}
    assert not re.search(r"(?m)^[ \t]*continue-on-error:[ \t]*(?!false\b)", block)
    runs = [_secret_canary_run(step) for step in _job_steps(block)]
    red = next(
        i for i, run in enumerate(runs) if "bash scripts/secret_canary.sh red" in run
    )
    green = next(
        i for i, run in enumerate(runs) if "bash scripts/secret_canary.sh green" in run
    )
    assert red < green


SECRET_CANARY_CONTRACT_MUTATIONS = [
    pytest.param(
        lambda wf: wf.replace("version=8.28.0", "version=8.28.1", 1),
        {"Install gitleaks: version expected '8.28.0', got '8.28.1'"},
        id="version-changed-alone",
    ),
    pytest.param(
        lambda wf: wf.replace(
            f"sha256={SECRET_CANARY_SHA256}", f"sha256={'0' * 64}", 1
        ),
        {f"Install gitleaks: sha256 expected '{SECRET_CANARY_SHA256}', got '{'0' * 64}'"},
        id="sha256-changed-alone",
    ),
    pytest.param(
        lambda wf: wf.replace(
            '          echo "${sha256}  ${RUNNER_TEMP}/gitleaks.tar.gz"'
            " | sha256sum -c -\n",
            "",
            1,
        ),
        {"Install gitleaks: sha256sum -c - verification missing"},
        id="sha256sum-verification-removed",
    ),
    pytest.param(
        lambda wf: _replace_in_job(
            wf,
            "canary",
            '          echo "${sha256}  ${RUNNER_TEMP}/gitleaks.tar.gz"'
            " | sha256sum -c -\n"
            '          mkdir -p "${RUNNER_TEMP}/bin"\n'
            '          tar -xzf "${RUNNER_TEMP}/gitleaks.tar.gz"'
            ' -C "${RUNNER_TEMP}/bin" gitleaks\n',
            '          mkdir -p "${RUNNER_TEMP}/bin"\n'
            '          tar -xzf "${RUNNER_TEMP}/gitleaks.tar.gz"'
            ' -C "${RUNNER_TEMP}/bin" gitleaks\n'
            '          echo "${sha256}  ${RUNNER_TEMP}/gitleaks.tar.gz"'
            " | sha256sum -c -\n",
        ),
        {"Install gitleaks: sha256sum -c - must run before tar extraction"},
        id="sha256sum-verification-after-extract",
    ),
    pytest.param(
        lambda wf: wf.replace(SECRET_CANARY_RED_STEP, "", 1),
        {
            "canary: red canary step missing"
            " (expected bash scripts/secret_canary.sh red)"
        },
        id="red-step-deleted",
    ),
    pytest.param(
        lambda wf: wf.replace(SECRET_CANARY_GREEN_STEP, "", 1),
        {
            "canary: green canary step missing"
            " (expected bash scripts/secret_canary.sh green)"
        },
        id="green-step-deleted",
    ),
    pytest.param(
        lambda wf: wf.replace(
            SECRET_CANARY_RED_STEP + "\n" + SECRET_CANARY_GREEN_STEP,
            SECRET_CANARY_GREEN_STEP + "\n" + SECRET_CANARY_RED_STEP,
            1,
        ),
        {"canary: red canary step must run before green"},
        id="red-green-order-swapped",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "    runs-on: ubuntu-latest\n",
            "    permissions:\n      contents: write\n    runs-on: ubuntu-latest\n",
            1,
        ),
        {"canary: permissions expected none, got {'contents': 'write'}"},
        id="job-contents-write-added",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "permissions:\n  contents: read\n",
            "permissions:\n  contents: write\n",
            1,
        ),
        {"permissions: expected contents: read, got [('contents', 'write')]"},
        id="top-level-contents-write-added",
    ),
    pytest.param(
        lambda wf: wf.replace("    timeout-minutes: 10\n", "", 1),
        {"canary: timeout-minutes expected '10', got None"},
        id="timeout-dropped",
    ),
    pytest.param(
        lambda wf: wf.replace("    timeout-minutes: 10\n", "    timeout-minutes: 20\n", 1),
        {"canary: timeout-minutes expected '10', got '20'"},
        id="timeout-changed",
    ),
    pytest.param(
        lambda wf: wf.replace("'23 18 * * 1'", "'23 19 * * 1'", 1),
        {"trigger schedule: cron expected '23 18 * * 1', got ['23 19 * * 1']"},
        id="cron-changed",
    ),
    pytest.param(
        lambda wf: wf.replace("  workflow_dispatch:\n", "", 1),
        {
            "trigger: workflow_dispatch missing; expected exactly"
            " ['schedule', 'workflow_dispatch']"
        },
        id="workflow-dispatch-dropped",
    ),
    pytest.param(
        lambda wf: wf.replace(
            "        run: bash scripts/secret_canary.sh green\n",
            "        run: bash scripts/secret_canary.sh green\n"
            "        continue-on-error: true\n",
            1,
        ),
        {"canary: continue-on-error: true (must not be set)"},
        id="continue-on-error-added",
    ),
]


@pytest.mark.parametrize(
    ("mutate", "expected"), SECRET_CANARY_CONTRACT_MUTATIONS
)
def test_each_secret_canary_contract_mutation_is_caught(mutate, expected) -> None:
    workflow = read(SECRET_CANARY_WORKFLOW)
    mutated = mutate(workflow)
    assert mutated != workflow
    problems = set(_secret_canary_contract_problems(mutated))
    assert expected <= problems, sorted(problems)
