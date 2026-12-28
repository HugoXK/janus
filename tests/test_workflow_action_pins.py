"""Pin workflow actions and keep one `astral-sh/setup-uv` pin (#923, #1064).

Workflow files are read as text: the project has no YAML dependency, and the
question is which SHA and comment are spelled, not how YAML parses. A single
divergent pin is a supply-chain drift that a diff review can miss, so this test
fails by naming the file that diverges.

Both ``*.yml`` and ``*.yaml`` are read, because GitHub Actions runs either
extension: a copied workflow saved as ``extra.yaml`` is a real second use of
the action, not a stray file. The version comment is checked for internal
consistency only; it is never resolved against the registry, so it proves the
workflows agree with each other, not that the tag matches the SHA.

``#1064`` extends the contract to every third-party ``uses:`` line. Per the
triage ruling (comment 8146091934, Option A): one exact 40-hex SHA per action
repository across all workflow files, a non-empty version comment on every
line, and for the same action+SHA comments must agree on the same major
version (``v7`` and ``v7.0.1`` are consistent; ``v6`` vs ``v7`` fails).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
USES = re.compile(
    r"uses:\s*astral-sh/setup-uv@(?P<sha>[^\s#]+)\s*(?:#\s*(?P<comment>\S+))?"
)


def _workflow_files(directory: Path = WORKFLOWS) -> list[Path]:
    return sorted({*directory.glob("*.yml"), *directory.glob("*.yaml")})


def _uses(directory: Path = WORKFLOWS) -> list[tuple[Path, str, str | None]]:
    found: list[tuple[Path, str, str | None]] = []
    for path in _workflow_files(directory):
        text = path.read_text(encoding="utf-8")
        matches = list(USES.finditer(text))
        if "astral-sh/setup-uv@" in text and not matches:
            raise AssertionError(f"{path} has an unparsable setup-uv uses line")
        for match in matches:
            found.append((path, match.group("sha"), match.group("comment")))
    return found


def test_every_setup_uv_use_shares_one_pinned_sha() -> None:
    uses = _uses()
    assert uses, "no workflow uses astral-sh/setup-uv"
    by_path = sorted({str(path) for path, _, _ in uses})
    shas = {sha for _, sha, _ in uses}
    assert shas == {
        "36300bab3f61b84e19f32b6bd26b7897f3c7e951"
    }, f"setup-uv pins diverge across {by_path}: {sorted(shas)}"


def test_every_setup_uv_sha_is_a_full_commit_and_named() -> None:
    for path, sha, comment in _uses():
        assert re.fullmatch(r"[0-9a-f]{40}", sha), f"{path} pins a short or symbol: {sha}"
        assert comment, f"{path} pins setup-uv without a version comment"
        assert re.fullmatch(r"v\d+\.\d+\.\d+", comment), (
            f"{path} has a version comment that is not vX.Y.Z: {comment}"
        )


def test_a_yaml_copy_with_the_old_pin_is_caught(tmp_path: Path) -> None:
    """M4: a second copy saved as ``.yaml`` used to pass all three tests."""

    source = WORKFLOWS / "nightly.yml"
    text = source.read_text(encoding="utf-8")
    stale = text.replace(
        "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951  # v10.4.2",
        "astral-sh/setup-uv@37802adc94f370d6bfd71619e3f0bf239e1f3b78  # v7",
    )
    assert stale != text, "nightly.yml no longer carries the shared pin"
    (tmp_path / "extra.yaml").write_text(stale, encoding="utf-8")

    assert [path.name for path in _workflow_files(tmp_path)] == ["extra.yaml"]
    shas = {sha for _, sha, _ in _uses(tmp_path)}
    assert shas == {"37802adc94f370d6bfd71619e3f0bf239e1f3b78"}, shas
    comments = {comment for _, _, comment in _uses(tmp_path)}
    assert comments == {"v7"}, comments


def test_every_setup_uv_use_names_the_same_version() -> None:
    comments = {comment for _, _, comment in _uses()}
    assert comments == {"v10.4.2"}, (
        "setup-uv version comments diverge: " + ", ".join(sorted(c or "" for c in comments))
    )


# --- #1064: every third-party action, not only setup-uv --------------------

USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<value>.*?)\s*$")
USES_VALUE = re.compile(r"^(?P<target>\S+)(?:\s+(?P<comment>#.*))?$")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
MAJOR_VERSION = re.compile(
    r"^(?:[A-Za-z0-9_.-]+/)*v(?P<major>\d+)(?:[.\-+_].*)?$"
)


@dataclass(frozen=True)
class ActionUse:
    path: Path
    line: int
    action: str
    ref: str
    comment: str | None


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return path.name


def _comment_major(comment: str) -> str:
    """Major version of a pin comment; non-``vN`` tags compare exactly."""
    match = MAJOR_VERSION.fullmatch(comment)
    return f"v{match.group('major')}" if match else comment


def _action_uses(
    directory: Path = WORKFLOWS,
) -> tuple[list[ActionUse], list[str]]:
    uses: list[ActionUse] = []
    problems: list[str] = []
    for path in _workflow_files(directory):
        shown = _display_path(path)
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1
        ):
            match = USES_LINE.match(line)
            if match is None:
                if re.match(r"^\s*(?:-\s*)?uses:", line):
                    problems.append(
                        f"{shown}:{lineno}: unparsable uses line {line.strip()!r}"
                    )
                continue
            value = match.group("value")
            parsed = USES_VALUE.fullmatch(value)
            if parsed is None:
                problems.append(f"{shown}:{lineno}: unparsable uses value {value!r}")
                continue
            target = parsed.group("target")
            if target.startswith("./"):
                continue
            raw_comment = parsed.group("comment")
            comment = raw_comment[1:].strip() if raw_comment is not None else None
            if not comment:
                comment = None
            action, marker, ref = target.rpartition("@")
            if not marker or not action or not ref:
                problems.append(
                    f"{shown}:{lineno}: {target} is not of the form action@ref"
                )
                continue
            uses.append(
                ActionUse(path=path, line=lineno, action=action, ref=ref, comment=comment)
            )
    return uses, problems


def _action_pin_problems(directory: Path = WORKFLOWS) -> list[str]:
    uses, problems = _action_uses(directory)
    for use in uses:
        where = f"{_display_path(use.path)}:{use.line}"
        if not FULL_SHA.fullmatch(use.ref):
            problems.append(
                f"{where}: {use.action}@{use.ref} must pin a full 40-hex commit SHA"
            )
        if not use.comment:
            problems.append(
                f"{where}: {use.action}@{use.ref} is missing a version comment"
            )

    by_repo: dict[str, list[ActionUse]] = {}
    for use in uses:
        repo = "/".join(use.action.split("/")[:2])
        by_repo.setdefault(repo, []).append(use)

    for repo, group in sorted(by_repo.items()):
        sha_counts = Counter(use.ref for use in group)
        shared_ref = min(sha_counts, key=lambda ref: (-sha_counts[ref], ref))
        expected = next(use for use in group if use.ref == shared_ref)
        expected_where = f"{_display_path(expected.path)}:{expected.line}"
        for use in group:
            if use.ref != shared_ref:
                problems.append(
                    f"{_display_path(use.path)}:{use.line}: {use.action}@{use.ref} "
                    f"diverges from {repo}@{shared_ref} at {expected_where}"
                )

        for ref in sorted({use.ref for use in group}):
            same_ref = [use for use in group if use.ref == ref]
            if len(same_ref) < 2:
                continue
            majors = Counter(_comment_major(use.comment or "") for use in same_ref)
            shared_major = min(majors, key=lambda major: (-majors[major], major))
            expected = next(
                use
                for use in same_ref
                if _comment_major(use.comment or "") == shared_major
            )
            expected_where = f"{_display_path(expected.path)}:{expected.line}"
            for use in same_ref:
                major = _comment_major(use.comment or "")
                if major != shared_major:
                    problems.append(
                        f"{_display_path(use.path)}:{use.line}: {use.action}@{ref} "
                        f"comment '# {use.comment}' has major {major}, diverges from "
                        f"{shared_major} at {expected_where}"
                    )
    return problems


def test_every_third_party_action_use_is_pinned_and_consistent() -> None:
    uses, parse_problems = _action_uses()
    assert parse_problems == [], "\n".join(parse_problems)
    assert uses, "no third-party workflow action was parsed"
    problems = _action_pin_problems()
    assert problems == [], "\n".join(problems)


def test_local_action_uses_are_excluded(tmp_path: Path) -> None:
    directory = tmp_path / "workflows"
    directory.mkdir()
    (directory / "local.yml").write_text(
        "jobs:\n"
        "  call:\n"
        "    uses: ./.github/workflows/reusable.yml\n"
        "  run:\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7\n",
        encoding="utf-8",
    )
    uses, problems = _action_uses(directory)
    assert problems == []
    assert [(use.action, use.ref) for use in uses] == [
        ("actions/checkout", "3d3c42e5aac5ba805825da76410c181273ba90b1")
    ]
    assert _action_pin_problems(directory) == []


def _copy_workflows(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for source in _workflow_files():
        (destination / source.name).write_text(
            source.read_text(encoding="utf-8"), encoding="utf-8"
        )


def _rewrite(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{path.name} does not contain {old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _apply_pin_mutation(workflows: Path, mutation: str) -> None:
    checkout = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    setup_uv = (
        "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951  # v10.4.2"
    )
    if mutation == "mutable-ref":
        _rewrite(workflows / "ci.yml", checkout, "actions/checkout@v7")
    elif mutation == "short-sha":
        _rewrite(workflows / "nightly.yml", checkout, "actions/checkout@3d3c42e")
    elif mutation == "dropped-comment":
        _rewrite(workflows / "nightly.yml", f"{checkout}  # v7", checkout)
    elif mutation == "diverging-sha":
        _rewrite(
            workflows / "review-gate.yml",
            checkout,
            f"actions/checkout@{'a' * 40}",
        )
    elif mutation == "divergent-major-comment":
        _rewrite(
            workflows / "security.yml",
            f"{checkout}  # v7",
            f"{checkout}  # v6",
        )
    elif mutation == "yaml-copy-old-pin":
        stale = (workflows / "nightly.yml").read_text(encoding="utf-8").replace(
            setup_uv,
            "astral-sh/setup-uv@37802adc94f370d6bfd71619e3f0bf239e1f3b78  # v7",
        )
        assert "37802adc94f370d6bfd71619e3f0bf239e1f3b78" in stale
        (workflows / "extra.yaml").write_text(stale, encoding="utf-8")
    else:
        raise AssertionError(f"unknown mutation {mutation}")


@pytest.mark.parametrize(
    ("mutation", "offender", "action", "value"),
    [
        ("mutable-ref", "ci.yml", "actions/checkout", "actions/checkout@v7"),
        (
            "short-sha",
            "nightly.yml",
            "actions/checkout",
            "actions/checkout@3d3c42e",
        ),
        (
            "dropped-comment",
            "nightly.yml",
            "actions/checkout",
            "missing a version comment",
        ),
        (
            "diverging-sha",
            "review-gate.yml",
            "actions/checkout",
            f"actions/checkout@{'a' * 40}",
        ),
        (
            "divergent-major-comment",
            "security.yml",
            "actions/checkout",
            "comment '# v6'",
        ),
        (
            "yaml-copy-old-pin",
            "extra.yaml",
            "astral-sh/setup-uv",
            "37802adc94f370d6bfd71619e3f0bf239e1f3b78",
        ),
    ],
)
def test_action_pin_mutation_is_caught(
    tmp_path: Path, mutation: str, offender: str, action: str, value: str
) -> None:
    workflows = tmp_path / "workflows"
    _copy_workflows(workflows)
    assert _action_pin_problems(workflows) == []
    _apply_pin_mutation(workflows, mutation)
    problems = _action_pin_problems(workflows)
    assert problems, f"{mutation} was not caught"
    matching = [
        problem
        for problem in problems
        if offender in problem and action in problem and value in problem
    ]
    assert matching, (
        f"{mutation}: no problem names {offender}, {action} and {value}:\n"
        + "\n".join(problems)
    )
