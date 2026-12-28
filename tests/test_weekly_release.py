"""Tests for the weekly release version planner.

Run with ``python3 tests/test_weekly_release.py`` (janus, daythread, lares) or
``python3 scripts/test_weekly_release.py`` (latent). Standard library only.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import weekly_release as wr  # noqa: E402

FRIDAY = "2026-12-04T12:00:00Z"
SAME_WEEK = "2026-12-04T13:00:00Z"
NEXT_WEEK = "2026-12-11T12:00:00Z"
PREV_WEEK = "2026-11-27T12:00:00Z"


class PlanTests(unittest.TestCase):
    def test_first_release_uses_the_tree_version(self) -> None:
        result = wr.plan("0.1.0", "", "", FRIDAY, published_tags=[])
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["version"], "0.1.0")
        self.assertEqual(result["bump"], "none")

    def test_a_tag_from_an_earlier_week_bumps_the_minor(self) -> None:
        result = wr.plan(
            "0.1.0", "v0.1.0", PREV_WEEK, FRIDAY, published_tags=["v0.1.0"]
        )
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["version"], "0.2.0")
        self.assertEqual(result["bump"], "minor")

    def test_a_second_release_in_the_same_utc_week_bumps_the_patch(self) -> None:
        # A tag earlier in the same UTC week (Wednesday) still follows the
        # version rule: the Friday slot is the second release of that week.
        result = wr.plan(
            "0.2.0", "v0.2.0", "2026-12-02T12:00:00Z", FRIDAY, published_tags=["v0.2.0"]
        )
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["version"], "0.2.1")
        self.assertEqual(result["bump"], "patch")

    def test_a_pre_release_tag_does_not_fill_the_slot(self) -> None:
        # v0.2.0-alpha.1 was published on a Saturday after the Friday slot. A
        # pre-release consumes nothing, so Friday still ships its 0.2.0.
        result = wr.plan(
            "0.2.0-alpha.1",
            "v0.2.0-alpha.1",
            "2026-11-28T08:51:06Z",
            "2026-12-04T09:30:00Z",
            published_tags=["v0.2.0-alpha.1"],
        )
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["version"], "0.2.0")
        self.assertEqual(result["bump"], "release")

    def test_the_catch_up_after_the_slot_shipped_refuses_a_second_release(self) -> None:
        result = wr.plan(
            "0.2.0", "v0.2.0", "2026-12-04T12:05:00Z", SAME_WEEK, published_tags=["v0.2.0"]
        )
        self.assertFalse(result["shouldRelease"])
        self.assertIn("slot-shipped", result["reason"])

    def test_a_tag_exactly_at_the_boundary_fills_the_slot(self) -> None:
        result = wr.plan(
            "0.2.0", "v0.2.0", FRIDAY, SAME_WEEK, published_tags=["v0.2.0"]
        )
        self.assertFalse(result["shouldRelease"])
        self.assertIn("slot-shipped", result["reason"])

    def test_a_prerelease_tag_publishes_its_core_version(self) -> None:
        result = wr.plan(
            "0.2.0-alpha.1",
            "v0.2.0-alpha.1",
            PREV_WEEK,
            FRIDAY,
            published_tags=["v0.2.0-alpha.1"],
        )
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["version"], "0.2.0")
        self.assertEqual(result["bump"], "release")

    def test_an_unreadable_tag_date_refuses_instead_of_guessing(self) -> None:
        # #reviews: an empty date used to fall through the slot guard and turn
        # a due minor into a patch. A tag whose week cannot be read must refuse.
        result = wr.plan(
            "0.2.0", "v0.2.0", "", FRIDAY, published_tags=["v0.2.0"]
        )
        self.assertFalse(result["shouldRelease"])
        self.assertIn("unknown-tag-date", result["reason"])
        self.assertEqual(result["version"], "")

    def test_a_tag_with_no_release_refuses_to_advance(self) -> None:
        result = wr.plan(
            "0.2.0", "v0.2.0", PREV_WEEK, FRIDAY, published_tags=["v0.1.0"]
        )
        self.assertFalse(result["shouldRelease"])
        self.assertIn("unreleased-tag", result["reason"])
        self.assertEqual(result["version"], "")

    def test_an_abandoned_tag_is_carried_past_and_named(self) -> None:
        result = wr.plan(
            "0.2.0",
            "v0.2.0",
            PREV_WEEK,
            FRIDAY,
            published_tags=["v0.1.0"],
            abandoned_tags=["v0.1.1", "v0.2.0"],
        )
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["version"], "0.3.0")
        self.assertEqual(result["supersedes"], ["v0.1.1", "v0.2.0"])
        self.assertIn("carries past", result["reason"])

    def test_a_published_tag_is_not_superseded(self) -> None:
        result = wr.plan(
            "0.2.0",
            "v0.2.0",
            PREV_WEEK,
            FRIDAY,
            published_tags=["v0.1.1", "v0.2.0"],
            abandoned_tags=["v0.1.1"],
        )
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["supersedes"], [])

    def test_a_stale_tree_refuses_instead_of_guessing(self) -> None:
        result = wr.plan(
            "0.3.0", "v0.2.0", PREV_WEEK, FRIDAY, published_tags=["v0.2.0"]
        )
        self.assertFalse(result["shouldRelease"])
        self.assertIn("version-files-mismatch", result["reason"])

    def test_an_invalid_current_version_refuses(self) -> None:
        result = wr.plan("next", "v0.2.0", PREV_WEEK, FRIDAY, published_tags=[])
        self.assertFalse(result["shouldRelease"])
        self.assertIn("invalid-current", result["reason"])

    def test_an_invalid_tag_refuses(self) -> None:
        result = wr.plan("0.2.0", "release-2", PREV_WEEK, FRIDAY, published_tags=[])
        self.assertFalse(result["shouldRelease"])
        self.assertIn("invalid-tag", result["reason"])

    def test_asking_for_no_release_feed_keeps_the_planner_usable(self) -> None:
        result = wr.plan("0.2.0", "v0.2.0", PREV_WEEK, FRIDAY)
        self.assertTrue(result["shouldRelease"])
        self.assertEqual(result["version"], "0.3.0")


class BoundaryTests(unittest.TestCase):
    def test_the_boundary_before_the_slot_is_the_previous_friday(self) -> None:
        self.assertEqual(
            wr.latest_boundary("2026-12-04T11:59:00Z").strftime("%Y-%m-%dT%H:%M:%SZ"),
            "2026-11-27T12:00:00Z",
        )

    def test_the_boundary_after_the_slot_is_this_friday(self) -> None:
        self.assertEqual(
            wr.latest_boundary("2026-12-04T12:00:00Z").strftime("%Y-%m-%dT%H:%M:%SZ"),
            "2026-12-04T12:00:00Z",
        )
        self.assertEqual(
            wr.latest_boundary("2026-12-06T09:00:00Z").strftime("%Y-%m-%dT%H:%M:%SZ"),
            "2026-12-04T12:00:00Z",
        )

    def test_an_unreadable_slot_time_has_no_boundary(self) -> None:
        self.assertIsNone(wr.latest_boundary("soon"))


class WriteTests(unittest.TestCase):
    def _tree(self, files: dict[str, str]) -> tempfile.TemporaryDirectory:
        temp = tempfile.TemporaryDirectory()
        for name, content in files.items():
            path = Path(temp.name) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return temp

    def test_writes_a_toml_version(self) -> None:
        with self._tree({"pyproject.toml": '[project]\nname = "x"\nversion = "0.1.0"\n'}) as root:
            path = Path(root) / "pyproject.toml"
            wr.write_version(path, "0.2.0")
            self.assertIn('version = "0.2.0"', path.read_text(encoding="utf-8"))

    def test_writes_a_python_version(self) -> None:
        with self._tree({"pkg/__init__.py": '__version__ = "0.1.0"\n'}) as root:
            path = Path(root) / "pkg/__init__.py"
            wr.write_version(path, "0.2.0")
            self.assertIn('__version__ = "0.2.0"', path.read_text(encoding="utf-8"))

    def test_writes_a_json_version_and_the_workspace_root_entry(self) -> None:
        payload = json.dumps({"version": "0.1.0", "packages": {"": {"version": "0.1.0"}}})
        with self._tree({"package.json": payload}) as root:
            path = Path(root) / "package.json"
            wr.write_version(path, "0.2.0")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["version"], "0.2.0")
            self.assertEqual(data["packages"][""]["version"], "0.2.0")

    def test_an_unknown_file_type_refuses(self) -> None:
        with self._tree({"VERSION": "0.1.0\n"}) as root:
            with self.assertRaises(ValueError):
                wr.write_version(Path(root) / "VERSION", "0.2.0")

    def test_a_file_without_a_version_line_refuses(self) -> None:
        with self._tree({"pyproject.toml": '[project]\nname = "x"\n'}) as root:
            with self.assertRaises(ValueError):
                wr.write_version(Path(root) / "pyproject.toml", "0.2.0")


class CheckTests(unittest.TestCase):
    def test_check_accepts_the_released_version(self) -> None:
        with tempfile.TemporaryDirectory():
            self.assertEqual(wr.main(["--current", "0.2.0", "--check", "0.2.0"]), 0)

    def test_check_rejects_a_stale_tree(self) -> None:
        with tempfile.TemporaryDirectory():
            self.assertEqual(wr.main(["--current", "0.3.0", "--check", "0.2.0"]), 1)


class TransactionalWriteTests(unittest.TestCase):
    VALID = {
        ".toml": '[project]\nname = "x"\nversion = "0.1.0"\n',
        ".py": '__version__ = "0.1.0"\n',
        ".json": '{\n  "version": "0.1.0"\n}\n',
    }
    NAMES = ["a.toml", "b.py", "c.json"]

    def _tree(self, files: dict[str, str | None]):
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name)
        paths = []
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if content is not None:
                path.write_bytes(content.encode("utf-8"))
            paths.append(str(path))
        return temp, paths

    def _snapshot(self, paths: list[str]) -> dict[str, bytes | None]:
        return {
            path: Path(path).read_bytes() if Path(path).exists() else None
            for path in paths
        }

    def _run(self, argv: list[str]) -> tuple[int, dict]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = wr.main(argv)
        return rc, json.loads(out.getvalue())

    def test_set_write_happy_path_keeps_json_shape_and_writes_all_targets(self) -> None:
        files = {name: self.VALID[Path(name).suffix] for name in self.NAMES}
        temp, paths = self._tree(files)
        with temp:
            rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
            self.assertEqual(rc, 0)
            self.assertEqual(payload, {"written": paths, "version": "0.2.0"})
            self.assertIn('version = "0.2.0"', Path(paths[0]).read_text(encoding="utf-8"))
            self.assertIn('__version__ = "0.2.0"', Path(paths[1]).read_text(encoding="utf-8"))
            self.assertEqual(
                Path(paths[2]).read_text(encoding="utf-8"),
                '{\n  "version": "0.2.0"\n}\n',
            )

    def test_empty_write_list_writes_nothing(self) -> None:
        temp, paths = self._tree({"untouched.toml": self.VALID[".toml"]})
        with temp:
            before = self._snapshot(paths)
            rc, payload = self._run(["--set", "0.2.0", "--write"])
            self.assertEqual(rc, 0)
            self.assertEqual(payload, {"written": [], "version": "0.2.0"})
            self.assertEqual(self._snapshot(paths), before)

    def test_missing_version_line_at_each_position_writes_nothing(self) -> None:
        for position in range(3):
            with self.subTest(position=position):
                names = [f"f{i}.toml" for i in range(3)]
                files = {name: self.VALID[".toml"] for name in names}
                files[names[position]] = '[project]\nname = "x"\n'
                temp, paths = self._tree(files)
                with temp:
                    before = self._snapshot(paths)
                    rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
                    self.assertEqual(rc, 2)
                    self.assertIn("no version line to replace", payload["reason"])
                    self.assertEqual(self._snapshot(paths), before)

    def test_unsupported_suffix_at_each_position_writes_nothing(self) -> None:
        for position in range(3):
            with self.subTest(position=position):
                names = list(self.NAMES)
                names[position] = f"bad{position}.txt"
                files = {
                    name: (
                        'version = "0.1.0"\n'
                        if name.endswith(".txt")
                        else self.VALID[Path(name).suffix]
                    )
                    for name in names
                }
                temp, paths = self._tree(files)
                with temp:
                    before = self._snapshot(paths)
                    rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
                    self.assertEqual(rc, 2)
                    self.assertIn("no version writer for this file type", payload["reason"])
                    self.assertEqual(self._snapshot(paths), before)

    def test_missing_target_at_each_position_writes_nothing(self) -> None:
        for position in range(3):
            with self.subTest(position=position):
                files = {
                    name: (
                        None
                        if index == position
                        else self.VALID[Path(name).suffix]
                    )
                    for index, name in enumerate(self.NAMES)
                }
                temp, paths = self._tree(files)
                with temp:
                    before = self._snapshot(paths)
                    rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
                    self.assertEqual(rc, 2)
                    self.assertIn(paths[position], payload["reason"])
                    self.assertEqual(self._snapshot(paths), before)

    def test_unwritable_target_at_each_position_restores_written_files(self) -> None:
        for position in range(3):
            with self.subTest(position=position):
                files = {name: self.VALID[Path(name).suffix] for name in self.NAMES}
                temp, paths = self._tree(files)
                target = paths[position]
                real_write_bytes = Path.write_bytes

                def fail_target(path, data, target=target, real=real_write_bytes):
                    if str(path) == target:
                        raise PermissionError(f"injected unwritable target: {target}")
                    return real(path, data)

                with temp, mock.patch.object(Path, "write_bytes", fail_target):
                    before = self._snapshot(paths)
                    rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
                    self.assertEqual(rc, 2)
                    self.assertIn(f"injected unwritable target: {target}", payload["reason"])
                    self.assertEqual(self._snapshot(paths), before)

    def test_partial_write_failure_at_each_position_restores_failing_target(self) -> None:
        for position in range(3):
            with self.subTest(position=position):
                files = {name: self.VALID[Path(name).suffix] for name in self.NAMES}
                temp, paths = self._tree(files)
                target = paths[position]
                state = {"failed": False}
                real_write_bytes = Path.write_bytes

                def partially_write_then_fail(
                    path, data, target=target, state=state, real=real_write_bytes
                ):
                    if str(path) == target and not state["failed"]:
                        state["failed"] = True
                        with open(path, "wb") as handle:
                            handle.write(data[: len(data) // 2])
                        raise OSError(f"injected partial write failure: {target}")
                    return real(path, data)

                with temp, mock.patch.object(
                    Path, "write_bytes", partially_write_then_fail
                ):
                    before = self._snapshot(paths)
                    rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
                    self.assertEqual(rc, 2)
                    self.assertIn(
                        f"injected partial write failure: {target}", payload["reason"]
                    )
                    self.assertEqual(self._snapshot(paths), before)
                    self.assertEqual(Path(target).read_bytes(), before[target])

    def test_rollback_restores_three_written_targets_when_fourth_fails(self) -> None:
        names = [f"f{i}.toml" for i in range(4)]
        files = {name: self.VALID[".toml"] for name in names}
        temp, paths = self._tree(files)
        state = {"failed": False}
        calls = []
        real_write_bytes = Path.write_bytes

        def fail_fourth(path, data):
            calls.append((str(path), data))
            if str(path) == paths[3] and not state["failed"]:
                state["failed"] = True
                raise OSError(f"injected fourth write failure: {paths[3]}")
            return real_write_bytes(path, data)

        with temp, mock.patch.object(Path, "write_bytes", fail_fourth):
            before = self._snapshot(paths)
            rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
            self.assertEqual(rc, 2)
            self.assertIn(f"injected fourth write failure: {paths[3]}", payload["reason"])
            self.assertEqual(self._snapshot(paths), before)
            failure_index = next(
                index
                for index, (path, _data) in enumerate(calls)
                if path == paths[3]
            )
            restored = {path: data for path, data in calls[failure_index + 1 :]}
            for path in paths[:3]:
                self.assertEqual(restored.get(path), before[path])

    def test_rollback_failure_reports_the_original_and_rollback_errors(self) -> None:
        names = [f"f{i}.toml" for i in range(3)]
        files = {name: self.VALID[".toml"] for name in names}
        temp, paths = self._tree(files)
        state = {"rollback": False}
        real_write_bytes = Path.write_bytes

        def fail_second_and_rollback(path, data):
            if state["rollback"] and str(path) == paths[0]:
                raise OSError(f"injected rollback failure: {paths[0]}")
            if str(path) == paths[1]:
                state["rollback"] = True
                raise OSError(f"injected write failure: {paths[1]}")
            return real_write_bytes(path, data)

        with temp, mock.patch.object(Path, "write_bytes", fail_second_and_rollback):
            rc, payload = self._run(["--set", "0.2.0", "--write", *paths])
            self.assertEqual(rc, 2)
            self.assertIn(f"injected write failure: {paths[1]}", payload["reason"])
            self.assertIn("rollback failed", payload["reason"])
            self.assertIn(f"injected rollback failure: {paths[0]}", payload["reason"])

    def test_plan_write_happy_path_writes_all_targets_and_keeps_json_shape(self) -> None:
        files = {name: self.VALID[Path(name).suffix] for name in self.NAMES}
        temp, paths = self._tree(files)
        with temp:
            rc, payload = self._run(
                [
                    "--current", "0.2.0",
                    "--last-tag", "v0.2.0",
                    "--last-tag-date", "2026-11-27T12:00:00Z",
                    "--now", FRIDAY,
                    "--published-tags", "v0.2.0",
                    "--abandoned-tags", "",
                    "--write", *paths,
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(payload["shouldRelease"])
            self.assertEqual(payload["version"], "0.3.0")
            self.assertEqual(payload["written"], paths)
            self.assertEqual(payload["current"], "0.2.0")
            self.assertEqual(
                json.loads(Path(paths[2]).read_text(encoding="utf-8"))["version"],
                "0.3.0",
            )

    def test_plan_refusal_with_write_leaves_tree_untouched(self) -> None:
        files = {name: self.VALID[Path(name).suffix] for name in self.NAMES}
        temp, paths = self._tree(files)
        with temp:
            before = self._snapshot(paths)
            rc, payload = self._run(
                [
                    "--current", "0.2.0",
                    "--last-tag", "v0.2.0",
                    "--last-tag-date", "2026-12-04T12:05:00Z",
                    "--now", SAME_WEEK,
                    "--published-tags", "v0.2.0",
                    "--abandoned-tags", "",
                    "--write", *paths,
                ]
            )
            self.assertEqual(rc, 0)
            self.assertFalse(payload["shouldRelease"])
            self.assertEqual(payload["written"], [])
            self.assertEqual(self._snapshot(paths), before)

    def test_plan_write_failure_at_each_position_restores_tree(self) -> None:
        for position in range(3):
            with self.subTest(position=position):
                names = [f"f{i}.toml" for i in range(3)]
                files = {name: self.VALID[".toml"] for name in names}
                files[names[position]] = '[project]\nname = "x"\n'
                temp, paths = self._tree(files)
                with temp:
                    before = self._snapshot(paths)
                    rc, payload = self._run(
                        [
                            "--current", "0.2.0",
                            "--last-tag", "v0.2.0",
                            "--last-tag-date", "2026-11-27T12:00:00Z",
                            "--now", FRIDAY,
                            "--published-tags", "v0.2.0",
                            "--abandoned-tags", "",
                            "--write", *paths,
                        ]
                    )
                    self.assertEqual(rc, 2)
                    self.assertFalse(payload["shouldRelease"])
                    self.assertIn("no version line to replace", payload["reason"])
                    self.assertEqual(self._snapshot(paths), before)


if __name__ == "__main__":
    unittest.main()
