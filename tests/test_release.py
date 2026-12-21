from __future__ import annotations

import json

import pytest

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

    assert main(["--root", str(root), "--changelog-section", "9.9.9"]) == 1
    assert "has no ## [9.9.9] section" in capsys.readouterr().err


def test_changelog_section_without_a_changelog_file_fails(tmp_path, capsys) -> None:
    root = _root(tmp_path)

    assert main(["--root", str(root), "--changelog-section", "0.1.0"]) == 1
    assert "CHANGELOG.md" in capsys.readouterr().err
