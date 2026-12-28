from __future__ import annotations

import json
from pathlib import Path

import pytest

import scripts.release as release
from scripts.release import bump_version, check_versions, main, read_versions


def _root(tmp_path):
    (tmp_path / "core/janus").mkdir(parents=True)
    (tmp_path / "dsh-plugin").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n')
    (tmp_path / "core/janus/__init__.py").write_text('__version__ = "0.1.0"\n')
    (tmp_path / "dsh-plugin/package.json").write_text(
        json.dumps({"name": "@hugoxk/janus-dsh", "version": "0.1.0"}, indent=2) + "\n"
    )
    (tmp_path / "dsh-plugin/package-lock.json").write_text(
        json.dumps(
            {
                "name": "@hugoxk/janus-dsh",
                "version": "0.1.0",
                "lockfileVersion": 3,
                "packages": {"": {"name": "@hugoxk/janus-dsh", "version": "0.1.0"}},
            },
            indent=2,
        )
        + "\n"
    )
    return tmp_path


def test_versions_are_in_sync(tmp_path) -> None:
    root = _root(tmp_path)
    assert check_versions(root) == []
    assert {hit.value for hit in read_versions(root)} == {"0.1.0"}


def test_mismatch_is_reported(tmp_path) -> None:
    root = _root(tmp_path)
    package = root / "dsh-plugin/package.json"
    payload = json.loads(package.read_text())
    payload["version"] = "0.2.0"
    package.write_text(json.dumps(payload))
    errors = check_versions(root)
    assert len(errors) == 1
    assert "version mismatch" in errors[0]


def test_bump_writes_every_file_and_changelog(tmp_path) -> None:
    root = _root(tmp_path)
    changes = bump_version(root, "1.2.3", write=True, changelog_message="Big release")

    assert check_versions(root) == []
    assert all("-> 1.2.3" in value for value in changes.values())
    assert "1.2.3" in (root / "CHANGELOG.md").read_text()
    assert "Big release" in (root / "CHANGELOG.md").read_text()
    lock = json.loads((root / "dsh-plugin/package-lock.json").read_text())
    assert lock["version"] == "1.2.3"
    assert lock["packages"][""]["version"] == "1.2.3"


def test_dry_run_does_not_write(tmp_path) -> None:
    root = _root(tmp_path)
    bump_version(root, "2.0.0", write=False)
    assert {hit.value for hit in read_versions(root)} == {"0.1.0"}
    assert not (root / "CHANGELOG.md").exists()


def test_invalid_version_is_rejected(tmp_path) -> None:
    with pytest.raises(ValueError, match="semantic version"):
        bump_version(_root(tmp_path), "v2", write=True)


def _write_all_versions(root: Path, version: str) -> None:
    (root / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    (root / "core/janus/__init__.py").write_text(f'__version__ = "{version}"\n')
    for name in ("package.json", "package-lock.json"):
        package = json.loads((root / "dsh-plugin" / name).read_text())
        package["version"] = version
        if name == "package-lock.json":
            package["packages"][""]["version"] = version
        (root / "dsh-plugin" / name).write_text(json.dumps(package, indent=2) + "\n")


def test_check_versions_rejects_a_trailing_newline(tmp_path) -> None:
    root = _root(tmp_path)
    _write_all_versions(root, "0.1.0\n")
    assert check_versions(root) == ["invalid semantic version: 0.1.0\n"]


def test_bump_rejects_a_trailing_newline_target(tmp_path) -> None:
    with pytest.raises(ValueError, match="semantic version"):
        bump_version(_root(tmp_path), "0.2.0\n", write=True)


@pytest.mark.parametrize("target", ["0.1.0", "0.0.9", "0.1.0+build.5", "0.1.0-alpha.1"])
@pytest.mark.parametrize("write", [False, True])
def test_bump_refuses_non_increasing_target(tmp_path, target, write) -> None:
    root = _root(tmp_path)
    before = _snapshot(root)
    with pytest.raises(ValueError, match="not greater than current version"):
        bump_version(root, target, write=write)
    assert _snapshot(root) == before


def test_bump_allows_pre_release_to_its_core_version(tmp_path) -> None:
    root = _root(tmp_path)
    bump_version(root, "0.2.0-alpha.1", write=True)
    with pytest.raises(ValueError, match="not greater than current version 0.2.0-alpha.1"):
        bump_version(root, "0.2.0-alpha.1", write=True)
    bump_version(root, "0.2.0-alpha.2", write=True)
    bump_version(root, "0.2.0-beta.1", write=True)
    bump_version(root, "0.2.0", write=True)
    assert check_versions(root) == []
    assert {hit.value for hit in read_versions(root)} == {"0.2.0"}


def test_bump_refuses_mismatched_current_tree(tmp_path) -> None:
    root = _root(tmp_path)
    package = root / "dsh-plugin/package.json"
    package.write_text(
        json.dumps({"name": "@hugoxk/janus-dsh", "version": "0.2.0"}, indent=2) + "\n"
    )
    before = _snapshot(root)
    with pytest.raises(ValueError, match="version mismatch: .*package.json=0.2.0"):
        bump_version(root, "0.3.0", write=True)
    assert _snapshot(root) == before


def test_bump_refuses_uv_lock_without_root_version(tmp_path) -> None:
    root = _root(tmp_path)
    (root / "uv.lock").write_text(
        '[[package]]\nname = "janus-market"\nsource = { editable = "." }\n'
    )
    (root / "CHANGELOG.md").write_text(_changelog_with_unreleased(), encoding="utf-8")
    before = _snapshot(root)
    with pytest.raises(ValueError, match="could not find root package version"):
        bump_version(root, "1.2.3", write=True)
    assert _snapshot(root) == before


MALFORMED_LOCKFILES = [
    ("top-level-version-only", {"name": "@hugoxk/janus-dsh", "version": "0.1.0"}, "packages must be an object"),
    ("packages-not-object", {"name": "@hugoxk/janus-dsh", "version": "0.1.0", "packages": []}, "packages must be an object"),
    ("missing-root-package", {"name": "@hugoxk/janus-dsh", "version": "0.1.0", "packages": {}}, 'packages[""] must be an object'),
    ("root-package-not-object", {"name": "@hugoxk/janus-dsh", "version": "0.1.0", "packages": {"": []}}, 'packages[""] must be an object'),
    ("missing-root-version", {"name": "@hugoxk/janus-dsh", "version": "0.1.0", "packages": {"": {}}}, 'packages[""].version must be a string'),
    ("root-version-not-string", {"name": "@hugoxk/janus-dsh", "version": "0.1.0", "packages": {"": {"version": 1}}}, 'packages[""].version must be a string'),
]


def _write_lockfile(root, lock) -> None:
    (root / "dsh-plugin/package-lock.json").write_text(
        json.dumps(lock, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("lock", "message"),
    [(lock, message) for _, lock, message in MALFORMED_LOCKFILES],
    ids=[name for name, _, _ in MALFORMED_LOCKFILES],
)
def test_malformed_lockfile_fails_version_preflight(tmp_path, lock, message) -> None:
    root = _root(tmp_path)
    _write_lockfile(root, lock)

    for read in (read_versions, check_versions):
        with pytest.raises(ValueError) as exc_info:
            read(root)
        assert message in str(exc_info.value)


@pytest.mark.parametrize(
    ("lock", "message"),
    [(lock, message) for _, lock, message in MALFORMED_LOCKFILES],
    ids=[name for name, _, _ in MALFORMED_LOCKFILES],
)
def test_bump_refuses_malformed_lockfile_before_any_write(
    tmp_path, lock, message
) -> None:
    root = _root(tmp_path)
    (root / "uv.lock").write_text(_uv_lock(), encoding="utf-8")
    (root / "CHANGELOG.md").write_text(_changelog_with_unreleased(), encoding="utf-8")
    _write_lockfile(root, lock)
    before = _snapshot(root)
    assert {
        "CHANGELOG.md",
        "core/janus/__init__.py",
        "dsh-plugin/package-lock.json",
        "dsh-plugin/package.json",
        "pyproject.toml",
        "uv.lock",
    } <= set(before)

    with pytest.raises(ValueError) as exc_info:
        bump_version(root, "0.2.0", write=True, changelog_message="Release v0.2.0")

    assert message in str(exc_info.value)
    assert _snapshot(root) == before


@pytest.mark.parametrize(
    ("lock", "message"),
    [(lock, message) for _, lock, message in MALFORMED_LOCKFILES],
    ids=[name for name, _, _ in MALFORMED_LOCKFILES],
)
def test_cli_refuses_malformed_lockfile_for_expect_tag_and_write(
    tmp_path, capsys, lock, message
) -> None:
    root = _root(tmp_path)
    _write_lockfile(root, lock)
    before = _snapshot(root)

    for argv in (
        ["--root", str(root), "--expect-tag", "v0.1.0"],
        ["--root", str(root), "--bump", "0.2.0", "--write"],
    ):
        assert main(argv) == 1
        err = capsys.readouterr().err
        assert "release check failed" in err
        assert message in err
        assert _snapshot(root) == before


def test_bump_cli_refuses_non_increasing_target(tmp_path, capsys) -> None:
    root = _root(tmp_path)
    before = _snapshot(root)
    assert main(["--root", str(root), "--bump", "0.1.0", "--write"]) == 1
    assert "not greater than current version 0.1.0" in capsys.readouterr().err
    assert _snapshot(root) == before


def test_expect_tag_match_and_mismatch(tmp_path, capsys):
    root = _root(tmp_path)
    assert main(["--root", str(root), "--expect-tag", "v0.1.0"]) == 0
    assert main(["--root", str(root), "--expect-tag", "v9.9.9"]) == 1
    err = capsys.readouterr().err
    # The message must quote the supplied tag in the tag slot and the package
    # version in the version slot; asserting the full line catches a swap.
    assert "tag v9.9.9 does not match version 0.1.0" in err
    assert "tag v0.1.0" not in err


def _uv_lock() -> str:
    return (
        'version = 1\n'
        'requires-python = ">=3.12"\n'
        '\n'
        '[[package]]\n'
        'name = "janus-market"\n'
        'version = "0.1.0"\n'
        'source = { editable = "." }\n'
        '\n'
        '[[package]]\n'
        'name = "janus-market"\n'
        'version = "9.9.9"\n'
        'source = { registry = "https://example.invalid/simple" }\n'
    )


def test_bump_updates_only_the_uv_lock_root_package(tmp_path) -> None:
    root = _root(tmp_path)
    (root / "uv.lock").write_text(_uv_lock())

    bump_version(root, "1.2.3", write=True, changelog_message="Big release")

    text = (root / "uv.lock").read_text()
    assert 'name = "janus-market"\nversion = "1.2.3"\nsource = { editable = "." }' in text
    assert 'name = "janus-market"\nversion = "9.9.9"' in text


def test_dry_run_does_not_update_uv_lock(tmp_path) -> None:
    root = _root(tmp_path)
    (root / "uv.lock").write_text(_uv_lock())

    bump_version(root, "2.0.0", write=False)

    assert (root / "uv.lock").read_text() == _uv_lock()


def test_bump_without_uv_lock_still_works(tmp_path) -> None:
    root = _root(tmp_path)

    bump_version(root, "1.2.3", write=True)

    assert not (root / "uv.lock").exists()


BUMP_WRITE_TARGETS = (
    "pyproject.toml",
    "core/janus/__init__.py",
    "dsh-plugin/package.json",
    "dsh-plugin/package-lock.json",
    "uv.lock",
    "CHANGELOG.md",
)


def _bump_ready_root(tmp_path):
    root = _root(tmp_path)
    (root / "uv.lock").write_text(_uv_lock(), encoding="utf-8")
    (root / "CHANGELOG.md").write_text(_changelog_with_unreleased(), encoding="utf-8")
    return root


@pytest.mark.parametrize("target", BUMP_WRITE_TARGETS)
def test_bump_write_failure_restores_tree_and_cli_exits_nonzero(
    tmp_path, capsys, monkeypatch, target: str
) -> None:
    root = _bump_ready_root(tmp_path)
    before = _snapshot(root)
    blocked = (root / target).resolve()
    real_write_text = Path.write_text

    def fail_target(self, data, *args, **kwargs):
        if self.resolve() == blocked:
            raise OSError(f"injected write failure: {target}")
        return real_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_target)

    assert main(["--root", str(root), "--bump", "0.2.0", "--write"]) == 1
    err = capsys.readouterr().err
    assert "release check failed" in err
    assert f"injected write failure: {target}" in err
    assert _snapshot(root) == before


def test_bump_post_write_check_failure_restores_tree_and_cli_exits_nonzero(
    tmp_path, capsys, monkeypatch
) -> None:
    root = _bump_ready_root(tmp_path)
    before = _snapshot(root)
    real_check_versions = release.check_versions
    checks = []

    def check_after_write(path):
        checks.append(path)
        if len(checks) == 1:
            return real_check_versions(path)
        return ["injected post-write version mismatch"]

    monkeypatch.setattr(release, "check_versions", check_after_write)

    assert main(["--root", str(root), "--bump", "0.2.0", "--write"]) == 1
    err = capsys.readouterr().err
    assert "release check failed" in err
    assert "injected post-write version mismatch" in err
    assert _snapshot(root) == before


def test_bump_failure_removes_changelog_created_during_failed_write(
    tmp_path, monkeypatch
) -> None:
    root = _root(tmp_path)
    (root / "uv.lock").write_text(_uv_lock(), encoding="utf-8")
    before = _snapshot(root)
    real_check_versions = release.check_versions
    checks = []

    def check_after_write(path):
        checks.append(path)
        if len(checks) == 1:
            return real_check_versions(path)
        return ["injected post-write version mismatch"]

    monkeypatch.setattr(release, "check_versions", check_after_write)

    assert main(["--root", str(root), "--bump", "0.2.0", "--write"]) == 1
    assert not (root / "CHANGELOG.md").exists()
    assert _snapshot(root) == before


def _changelog_with_unreleased() -> str:
    return (
        "# Changelog\n"
        "\n"
        "## [Unreleased]\n"
        "\n"
        "### Added\n"
        "\n"
        "- A new feature (#101)\n"
        "\n"
        "### Fixed\n"
        "\n"
        "- A fixed bug (#102)\n"
        "\n"
        "## [0.1.0]\n"
        "\n"
        "Release v0.1.0\n"
    )


def test_bump_folds_unreleased_into_the_new_version(tmp_path) -> None:
    root = _root(tmp_path)
    (root / "CHANGELOG.md").write_text(_changelog_with_unreleased(), encoding="utf-8")

    bump_version(root, "0.2.0", write=True, changelog_message="Release v0.2.0")

    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert (
        "## [Unreleased]\n\n## [0.2.0]\n\nRelease v0.2.0\n\n"
        "### Added\n\n- A new feature (#101)\n\n"
        "### Fixed\n\n- A fixed bug (#102)\n\n"
        "## [0.1.0]\n"
    ) in text
    assert text.count("A new feature (#101)") == 1
    assert text.count("A fixed bug (#102)") == 1
    assert (
        text.index("## [Unreleased]")
        < text.index("## [0.2.0]")
        < text.index("## [0.1.0]")
    )


def test_bump_leaves_empty_unreleased_as_a_two_line_section(tmp_path) -> None:
    root = _root(tmp_path)
    (root / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [0.1.0]\n\nRelease v0.1.0\n",
        encoding="utf-8",
    )

    bump_version(root, "0.2.0", write=True, changelog_message="Release v0.2.0")

    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]\n\n## [0.2.0]\n\nRelease v0.2.0\n\n## [0.1.0]\n" in text


def test_changelog_section_selects_the_release_section(tmp_path, capsys) -> None:
    root = _root(tmp_path)
    (root / "CHANGELOG.md").write_text(_changelog_with_unreleased(), encoding="utf-8")

    assert main(["--root", str(root), "--changelog-section", "0.1.0"]) == 0
    out = capsys.readouterr().out
    assert "## [0.1.0]" in out
    assert "Release v0.1.0" in out
    assert "## [Unreleased]" not in out

    assert main(["--root", str(root), "--changelog-section", "9.9.9"]) == 2
    assert "has no ## [9.9.9] section" in capsys.readouterr().err


def test_changelog_section_without_a_changelog_file_fails(tmp_path, capsys) -> None:
    root = _root(tmp_path)

    assert main(["--root", str(root), "--changelog-section", "0.1.0"]) == 2
    assert "CHANGELOG.md" in capsys.readouterr().err



def _snapshot(root):
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


DEFAULT_CLAIMS = [
    "repository: HugoXK/janus",
    "workflow_ref: HugoXK/janus/.github/workflows/release.yml@refs/tags/v0.3.0",
    "environment: pypi",
    "sub: repo:HugoXK@87640074/janus@1469610901:environment:pypi",
]


def test_pypi_claims_default_for_v030(tmp_path, capsys) -> None:
    root = _root(tmp_path)
    before = _snapshot(root)

    assert main(["--root", str(root), "--pypi-claims", "v0.3.0"]) == 0

    assert capsys.readouterr().out.splitlines() == DEFAULT_CLAIMS
    assert _snapshot(root) == before


def test_pypi_claims_with_no_other_flag_uses_the_current_version(tmp_path, capsys) -> None:
    root = _root(tmp_path)

    assert main(["--root", str(root), "--pypi-claims"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        line.replace("v0.3.0", "v0.1.0") for line in DEFAULT_CLAIMS
    ]


def test_pypi_claims_accepts_tag_option_and_a_custom_repository(tmp_path, capsys) -> None:
    root = _root(tmp_path)
    custom = ["--pypi-claims", "--tag", "v1.2.3", "--owner", "acme", "--repo", "widget"]

    # Without IDs the exact numeric-ID sub claim cannot be derived.
    assert main(["--root", str(root), *custom]) == 2
    assert "--owner-id" in capsys.readouterr().err

    ids = [*custom, "--owner-id", "111", "--repo-id", "222"]
    assert main(["--root", str(root), *ids]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "repository: acme/widget",
        "workflow_ref: acme/widget/.github/workflows/release.yml@refs/tags/v1.2.3",
        "environment: pypi",
        "sub: repo:acme@111/widget@222:environment:pypi",
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["--pypi-claims", ""],
        ["--pypi-claims", "--tag", ""],
        ["--pypi-claims", "not-a-tag"],
        ["--pypi-claims", "0.3.0"],
        ["--pypi-claims", "v0.3.0", "--tag", "v0.4.0"],
        ["--pypi-claims", "v0.3.0\n"],
        ["--pypi-claims", "v0.3.0 "],
        ["--pypi-claims", "vv0.3.0"],
    ],
)
def test_pypi_claims_rejects_an_empty_or_invalid_tag(tmp_path, capsys, argv) -> None:
    root = _root(tmp_path)
    before = _snapshot(root)

    assert main(["--root", str(root), *argv]) == 2

    captured = capsys.readouterr()
    assert captured.err and captured.out == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize(
    "argv",
    [
        ["--pypi-claims", "v0.3.0", "--write"],
        ["--pypi-claims", "v0.3.0", "--bump", "9.9.9"],
        ["--pypi-claims", "v0.3.0", "--bump", "9.9.9", "--write"],
    ],
)
def test_pypi_claims_refuses_write_and_bump_without_touching_files(
    tmp_path, capsys, argv
) -> None:
    root = _root(tmp_path)
    before = _snapshot(root)

    assert main(["--root", str(root), *argv]) == 2

    assert "cannot be combined" in capsys.readouterr().err
    assert _snapshot(root) == before


@pytest.mark.parametrize(
    ("changelog", "expected"),
    [
        ("# Changelog\n\n## [0.3.0]\n", "empty ## [0.3.0] section"),
        ("# Changelog\n\n## [0.3.0]\n\n   \n\t\n", "empty ## [0.3.0] section"),
        (
            "# Changelog\n\n## [0.3.0]\n\n## [0.2.0]\n\n- old.\n",
            "empty ## [0.3.0] section",
        ),
    ],
    ids=["heading-only", "whitespace-only", "next-heading"],
)
def test_changelog_section_refuses_an_empty_release_section(
    tmp_path, capsys, changelog: str, expected: str
) -> None:
    root = _root(tmp_path)
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")

    assert main(["--root", str(root), "--changelog-section", "0.3.0"]) == 2
    err = capsys.readouterr().err
    assert "changelog section failed" in err
    assert expected in err


@pytest.mark.parametrize(
    "tag", ["", "v", " ", "vv0.4.0", "0.1.0\n", "v0.1.0\n", "v0.1.0 "]
)
def test_expect_tag_refuses_empty_and_malformed_tags(tmp_path, capsys, tag) -> None:
    root = _root(tmp_path)
    before = _snapshot(root)
    assert main(["--root", str(root), "--expect-tag", tag]) == 2
    captured = capsys.readouterr()
    assert "--expect-tag" in captured.err and captured.out == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_changelog_section_refuses_empty_or_whitespace_value_before_reading_files(
    tmp_path, capsys, monkeypatch, value: str
) -> None:
    root = _root(tmp_path)

    def _must_not_read(*args, **kwargs):
        raise AssertionError("the flag validation must run before any file is read")

    monkeypatch.setattr(release, "changelog_section", _must_not_read)
    monkeypatch.setattr(release, "check_versions", _must_not_read)
    monkeypatch.setattr(release, "read_versions", _must_not_read)

    assert main(["--root", str(root), "--changelog-section", value]) == 2
    captured = capsys.readouterr()
    assert "--changelog-section" in captured.err
    assert "versions ok" not in captured.out + captured.err


@pytest.mark.parametrize(("tag", "rc"), [("0.1.0", 0), ("v0.1.0", 0), ("9.9.9", 1), ("v9.9.9", 1)])
def test_expect_tag_matches_with_or_without_v(tmp_path, capsys, tag, rc) -> None:
    root = _root(tmp_path)
    assert main(["--root", str(root), "--expect-tag", tag]) == rc
    captured = capsys.readouterr()
    if rc == 0:
        assert "versions ok: 0.1.0" in captured.out
    else:
        assert f"tag {tag} does not match version 0.1.0" in captured.err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--bump", "0.2.0", "--changelog-section", "0.1.0"], "cannot be combined"),
        (["--bump", "0.2.0", "--stage-pypi", "staged"], "cannot be combined"),
        (["--bump", "0.2.0", "--expect-tag", "v0.1.0"], "cannot be combined"),
        (["--write", "--changelog-section", "0.1.0"], "cannot be combined"),
        (["--write", "--stage-pypi", "staged"], "cannot be combined"),
        (["--write", "--expect-tag", "v0.1.0"], "cannot be combined"),
        (["--write"], "requires --bump"),
        (["--pypi-claims", "v0.1.0", "--write"], "cannot be combined"),
        (["--pypi-claims", "v0.1.0", "--bump", "0.2.0"], "cannot be combined"),
        (["--pypi-claims", "v0.1.0", "--changelog-section", "0.1.0"], "cannot be combined"),
        (["--pypi-claims", "v0.1.0", "--stage-pypi", "staged"], "cannot be combined"),
        (["--pypi-claims", "v0.1.0", "--expect-tag", "v0.1.0"], "cannot be combined"),
        (["--changelog-section", "0.1.0", "--stage-pypi", "staged"], "cannot be combined"),
        (["--changelog-section", "0.1.0", "--expect-tag", "v0.1.0"], "cannot be combined"),
        (["--stage-pypi", "staged", "--expect-tag", "v0.1.0"], "cannot be combined"),
        (["--bump", "0.2.0", "--changelog-section", "0.1.0", "--stage-pypi", "staged"], "cannot be combined"),
    ],
)
def test_conflicting_flag_combinations_exit_two_without_touching_the_tree(
    tmp_path, capsys, argv, message
) -> None:
    root = _root(tmp_path)
    (root / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0]\n\n- notes.\n", encoding="utf-8")
    dist = root / "dist"
    dist.mkdir()
    (dist / "janus-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
    before = _snapshot(root)
    assert main(["--root", str(root), *argv]) == 2
    captured = capsys.readouterr()
    assert message in captured.err and captured.out == ""
    assert _snapshot(root) == before
    assert not (root / "staged").exists()
