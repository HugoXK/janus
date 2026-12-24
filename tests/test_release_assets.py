"""Tests for the offline published-release asset checker (#987)."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.check_release_assets import check_release, expected_assets, main

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_release_assets.py"
TAG = "v0.3.0"
VERSION = "0.3.0"
ASSETS = [
    f"janus_market-{VERSION}-py3-none-any.whl",
    f"janus_market-{VERSION}.tar.gz",
    f"hugoxk-janus-dsh-{VERSION}.tgz",
    "MANIFEST.json",
    "MANIFEST.sig",
    "SBOM.json",
]


def _payload(names=ASSETS, *, tag=TAG, draft=False, published_at="2026-12-21T16:06:51Z"):
    return {
        "tag_name": tag,
        "draft": draft,
        "published_at": published_at,
        "assets": [{"name": name, "size": 1} for name in names],
    }


def _run(args=(), *, stdin=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )


def test_expected_assets_for_a_tag() -> None:
    assert set(expected_assets(TAG)) == set(ASSETS)
    assert set(expected_assets("v1.2.3")) == {
        "janus_market-1.2.3-py3-none-any.whl",
        "janus_market-1.2.3.tar.gz",
        "hugoxk-janus-dsh-1.2.3.tgz",
        "MANIFEST.json",
        "MANIFEST.sig",
        "SBOM.json",
    }


def test_complete_published_release_passes() -> None:
    result = check_release(_payload())
    assert result.exit_code == 0
    assert result.ok is True
    assert result.tag == TAG
    assert result.missing == ()
    assert result.unexpected == ()
    assert result.errors == ()


def test_empty_assets_like_the_v030_incident_fails_naming_all_six() -> None:
    result = check_release(_payload([]))
    assert result.exit_code == 1
    assert result.ok is False
    assert set(result.missing) == set(ASSETS)


def test_missing_and_unexpected_assets_are_both_reported() -> None:
    names = [name for name in ASSETS if name != "SBOM.json"] + ["surprise.txt"]
    result = check_release(_payload(names))
    assert result.exit_code == 1
    assert result.missing == ("SBOM.json",)
    assert result.unexpected == ("surprise.txt",)


@pytest.mark.parametrize(
    "payload",
    [
        _payload(draft=True),
        _payload(published_at=None),
        _payload(published_at=""),
    ],
)
def test_draft_or_unpublished_release_fails(payload) -> None:
    result = check_release(payload)
    assert result.exit_code == 1
    assert result.ok is False
    assert result.errors


def test_tag_argument_overrides_payload_tag() -> None:
    result = check_release(_payload(tag="v9.9.9"), tag=TAG)
    assert result.exit_code == 0
    assert result.tag == TAG


def test_invalid_tag_is_exit_2() -> None:
    result = check_release(_payload(), tag="0.3.0")
    assert result.exit_code == 2
    assert result.ok is False
    assert result.errors


@pytest.mark.parametrize("payload", [{"tag_name": TAG}, {"tag_name": TAG, "assets": {}}])
def test_missing_or_non_list_assets_is_exit_2(payload) -> None:
    result = check_release(payload)
    assert result.exit_code == 2
    assert result.ok is False
    assert result.errors


def test_non_object_payload_is_exit_2() -> None:
    result = check_release([])
    assert result.exit_code == 2
    assert result.ok is False


def test_cli_success_reads_stdin() -> None:
    done = _run(stdin=json.dumps(_payload()))
    assert done.returncode == 0, done.stderr
    assert "missing:" not in done.stdout
    assert "unexpected:" not in done.stdout


def test_cli_empty_assets_names_every_missing_asset() -> None:
    done = _run(stdin=json.dumps(_payload([])))
    assert done.returncode == 1
    for name in ASSETS:
        assert f"missing: {name}" in done.stdout


def test_cli_reports_unexpected_and_missing() -> None:
    names = [name for name in ASSETS if name != "SBOM.json"] + ["surprise.txt"]
    done = _run(stdin=json.dumps(_payload(names)))
    assert done.returncode == 1
    assert "missing: SBOM.json" in done.stdout
    assert "unexpected: surprise.txt" in done.stdout


@pytest.mark.parametrize(
    "payload",
    [_payload(draft=True), _payload(published_at=None)],
)
def test_cli_fails_draft_or_unpublished(payload) -> None:
    done = _run(stdin=json.dumps(payload))
    assert done.returncode == 1
    assert "error:" in done.stdout


def test_cli_json_emits_exact_keys_and_same_verdict() -> None:
    names = [name for name in ASSETS if name != "SBOM.json"] + ["surprise.txt"]
    done = _run(["--json"], stdin=json.dumps(_payload(names)))
    assert done.returncode == 1
    record = json.loads(done.stdout)
    assert set(record) == {"ok", "tag", "missing", "unexpected", "errors"}
    assert record["ok"] is False
    assert record["tag"] == TAG
    assert record["missing"] == ["SBOM.json"]
    assert record["unexpected"] == ["surprise.txt"]

    ok = _run(["--json"], stdin=json.dumps(_payload()))
    assert ok.returncode == 0
    assert json.loads(ok.stdout) == {
        "ok": True,
        "tag": TAG,
        "missing": [],
        "unexpected": [],
        "errors": [],
    }


def test_cli_file_and_tag_override(tmp_path: Path) -> None:
    path = tmp_path / "release.json"
    path.write_text(json.dumps(_payload(tag="v9.9.9")))
    done = _run(["--file", str(path), "--tag", TAG])
    assert done.returncode == 0


def test_cli_invalid_json_is_exit_2() -> None:
    done = _run(stdin="{not json")
    assert done.returncode == 2
    assert "error:" in done.stdout


def test_cli_invalid_json_with_json_flag_still_emits_json() -> None:
    done = _run(["--json"], stdin="{not json")
    assert done.returncode == 2
    record = json.loads(done.stdout)
    assert set(record) == {"ok", "tag", "missing", "unexpected", "errors"}
    assert record["ok"] is False
    assert record["errors"]


def test_cli_missing_assets_key_is_exit_2() -> None:
    done = _run(stdin=json.dumps({"tag_name": TAG, "draft": False, "published_at": "x"}))
    assert done.returncode == 2
    assert done.stdout


def test_cli_invalid_tag_is_exit_2() -> None:
    done = _run(["--tag", "0.3.0"], stdin=json.dumps(_payload()))
    assert done.returncode == 2
    assert done.stdout


def test_cli_unreadable_file_is_exit_2(tmp_path: Path) -> None:
    done = _run(["--file", str(tmp_path / "missing.json")])
    assert done.returncode == 2
    assert done.stdout


def test_main_returns_same_codes(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", json_module_stdin(json.dumps(_payload())))
    assert main([]) == 0
    assert "ok:" in capsys.readouterr().out


def json_module_stdin(text: str):
    import io

    return io.StringIO(text)


def test_script_is_stdlib_only_and_makes_no_network_calls() -> None:
    tree = ast.parse(SCRIPT.read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    forbidden = {"urllib", "http", "httpx", "requests", "socket", "subprocess"}
    assert not (imported & forbidden), imported & forbidden
    assert imported <= {
        "__future__",
        "argparse",
        "dataclasses",
        "hashlib",
        "json",
        "re",
        "sys",
        "pathlib",
        "typing",
    }





def _dist_with_digests(tmp_path: Path):
    dist = tmp_path / "dist"
    (dist / "python").mkdir(parents=True)
    digests = {}
    for name in ASSETS:
        target = dist / ("python" if name in ASSETS[:2] else "") / name
        target.write_bytes(f"bytes of {name}".encode())
        digests[name] = hashlib.sha256(target.read_bytes()).hexdigest()
    return dist, digests


def _full_payload(digests, **overrides):
    rows = "\n".join(f"| {name} | {digests[name]} |" for name in ASSETS)
    payload = {
        "tag_name": TAG,
        "draft": False,
        "published_at": "2026-12-21T16:06:51Z",
        "assets": [{"name": name} for name in ASSETS],
        "body": f"## Janus {TAG}\n\n| artifact | sha256 |\n| --- | --- |\n{rows}\n\n## [{VERSION}] - 2026-12-21\n",
    }
    return {**payload, **overrides}


def test_full_release_view_passes_and_cli_codes(tmp_path: Path) -> None:
    dist, digests = _dist_with_digests(tmp_path)
    payload = _full_payload(digests)
    assert check_release(payload, TAG, dist).exit_code == 0
    path = tmp_path / "release.json"
    path.write_text(json.dumps(payload))
    assert _run(["--file", str(path), "--tag", TAG, "--dist", str(dist)]).returncode == 0
    path.write_text(json.dumps(_full_payload(digests, draft=True)))
    assert _run(["--file", str(path), "--tag", TAG, "--dist", str(dist)]).returncode == 1


def test_full_release_view_reports_each_failure(tmp_path: Path) -> None:
    dist, digests = _dist_with_digests(tmp_path)
    good = _full_payload(digests)
    cases = [
        ({**good, "draft": True}, "draft"),
        ({**good, "published_at": ""}, "published_at"),
        ({**good, "assets": good["assets"][:-1]}, "SBOM.json"),
        ({**good, "assets": good["assets"] + [{"name": "extra.txt"}]}, "extra.txt"),
        ({**good, "body": good["body"].replace(f"| SBOM.json | {digests['SBOM.json']} |\n", "")}, "SBOM.json"),
        ({**good, "body": good["body"].replace(digests["SBOM.json"], "0" * 64)}, "SBOM.json"),
        ({**good, "body": good["body"].replace("\n\n## [", f"\n| stale.txt | {'a' * 64} |\n\n## [")}, "stale.txt"),
        ({**good, "body": good["body"].replace("## [0.3.0]", "see ## [0.3.0]")}, "0.3.0"),
    ]
    for payload, expected in cases:
        result = check_release(payload, TAG, dist)
        assert result.exit_code == 1, (expected, result)
        assert any(expected in error for error in result.errors + result.missing + result.unexpected), (expected, result)
    header_only = {**good, "body": f"## Janus {TAG}\n\n| artifact | sha256 |\n| --- | --- |\n\n## [{VERSION}]\n"}
    result = check_release(header_only, TAG, dist)
    assert result.exit_code == 1 and any("no digest rows" in e for e in result.errors)


def test_full_release_view_bad_inputs_are_exit_2(tmp_path: Path) -> None:
    dist, digests = _dist_with_digests(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert _run(["--file", str(bad), "--tag", TAG, "--dist", str(dist)]).returncode == 2
    assert check_release(_full_payload(digests), TAG, tmp_path / "nope").exit_code == 2
    (dist / "SBOM.json").unlink()
    assert check_release(_full_payload(digests), TAG, dist).exit_code == 2
