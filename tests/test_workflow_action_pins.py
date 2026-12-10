"""One `astral-sh/setup-uv` pin across every workflow (#923).

Workflow files are read as text: the project has no YAML dependency, and the
question is which SHA and comment are spelled, not how YAML parses. A single
divergent pin is a supply-chain drift that a diff review can miss, so this test
fails by naming the file that diverges.

Both ``*.yml`` and ``*.yaml`` are read, because GitHub Actions runs either
extension: a copied workflow saved as ``extra.yaml`` is a real second use of
the action, not a stray file. The version comment is checked for internal
consistency only; it is never resolved against the registry, so it proves the
workflows agree with each other, not that the tag matches the SHA.
"""

from __future__ import annotations

import re
from pathlib import Path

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
