from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.beliefbench import (
    ANSWER_IN_EVIDENCE,
    ANSWER_IN_QUESTION,
    OVERLAPPING_CONFLICT,
    POST_AS_OF_IMPORT,
    SUBSET_RULE,
    build_manifest,
    load_pack,
    pack_sha256,
    write_manifest,
)
from janus.eval.leaderboard import (
    LeaderboardError,
    render_leaderboard,
    write_leaderboard,
)

runner = CliRunner()

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "core/janus/eval/packs/beliefbench_core.json"


@pytest.fixture()
def manifest(tmp_path: Path) -> Path:
    """The manifest #221 writes for the committed pack, read as an input."""

    path = tmp_path / "manifest.json"
    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench",
            "--pack",
            str(PACK),
            "--manifest",
            str(path),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    return path


def _run(pack: Path, manifest_path: Path, out: Path):
    return runner.invoke(
        app,
        [
            "eval",
            "leaderboard",
            "--pack",
            str(pack),
            "--manifest",
            str(manifest_path),
            "--out",
            str(out),
        ],
    )


def test_leaderboard_carries_the_three_baselines_and_its_inputs(
    tmp_path: Path, manifest: Path
) -> None:
    out = tmp_path / "leaderboard.md"

    result = _run(PACK, manifest, out)

    assert result.exit_code == 0, result.output + result.stderr
    text = out.read_text(encoding="utf-8")
    bench = load_pack(PACK)
    for baseline in ("always_up", "always_down", "random"):
        assert f"`{baseline}`" in text
    assert pack_sha256(PACK) in text
    assert f"`{len(bench)}`" in text or str(len(bench)) in text
    assert bench.pack_id in text
    assert SUBSET_RULE in text


def test_leaderboard_states_the_caveats_and_the_advice_line(
    tmp_path: Path, manifest: Path
) -> None:
    out = tmp_path / "leaderboard.md"

    result = _run(PACK, manifest, out)

    assert result.exit_code == 0, result.output + result.stderr
    text = out.read_text(encoding="utf-8")
    for condition in (
        ANSWER_IN_EVIDENCE,
        ANSWER_IN_QUESTION,
        OVERLAPPING_CONFLICT,
        POST_AS_OF_IMPORT,
    ):
        assert condition in text
    assert "not investment advice" in text.lower()
    assert "no return promise" in text.lower()


def test_two_runs_are_byte_identical(tmp_path: Path, manifest: Path) -> None:
    first = tmp_path / "first.md"
    second = tmp_path / "second.md"

    assert _run(PACK, manifest, first).exit_code == 0
    assert _run(PACK, manifest, second).exit_code == 0

    assert first.read_bytes() == second.read_bytes()


def test_rendering_is_pure_and_needs_no_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: Path
) -> None:
    bench = load_pack(PACK)
    recorded = json.loads(manifest.read_text(encoding="utf-8"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    first = render_leaderboard(
        bench,
        recorded,
        pack_path=PACK,
        manifest_path=manifest,
    )
    second = render_leaderboard(
        bench,
        recorded,
        pack_path=PACK,
        manifest_path=manifest,
    )

    assert first == second
    assert list(work.iterdir()) == []


def test_the_manifest_is_required_and_named() -> None:
    # The refusal is a rich usage panel whose wrapping and colour follow the
    # terminal, so asserting the word "--manifest" inside the rendered text is
    # a width-dependent test rather than a product assertion (it passed at
    # COLUMNS=60 and 80 here and still failed on CI). Ask the command what it
    # requires instead, and keep the exit code as the runtime half: a missing
    # required option must be a usage error, not a partial artefact.
    result = runner.invoke(
        app, ["eval", "leaderboard", "--pack", str(PACK), "--out", "/tmp/lb.md"]
    )

    assert result.exit_code == 2
    group = get_command(app)
    leaderboard = group.commands["eval"].commands["leaderboard"]
    assert [param.name for param in leaderboard.params if param.required] == [
        "pack",
        "manifest",
        "out",
    ]


def test_a_manifest_that_does_not_describe_the_pack_is_refused(
    tmp_path: Path, manifest: Path
) -> None:
    tampered = tmp_path / "pack.json"
    payload = json.loads(PACK.read_text(encoding="utf-8"))
    tampered.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    out = tmp_path / "leaderboard.md"

    result = _run(tampered, manifest, out)

    combined = result.output + result.stderr
    assert result.exit_code == 1, combined
    assert "pack_sha256" in combined
    assert not out.exists()


def test_a_missing_manifest_file_is_named(
    tmp_path: Path, manifest: Path
) -> None:
    out = tmp_path / "leaderboard.md"

    result = _run(PACK, tmp_path / "absent.json", out)

    assert result.exit_code == 1
    assert "absent.json" in (result.output + result.stderr)
    assert not out.exists()


def test_rendering_does_not_embed_local_paths(
    tmp_path: Path, manifest: Path
) -> None:
    # The artefact must be a function of the pack and the manifest content, not
    # of where the operator keeps them: two identical manifests in two
    # directories must render byte-identical text, and neither the manifest's
    # directory nor the pack's checkout path may appear in it.
    bench = load_pack(PACK)
    rendered = []
    for name in ("one", "two"):
        directory = tmp_path / name
        directory.mkdir()
        copy = directory / "manifest.json"
        copy.write_bytes(manifest.read_bytes())
        rendered.append(
            render_leaderboard(
                bench,
                json.loads(copy.read_text(encoding="utf-8")),
                pack_path=PACK,
                manifest_path=copy,
            )
        )

    assert rendered[0] == rendered[1]
    assert str(tmp_path) not in rendered[0]
    assert str(PACK) not in rendered[0]
    assert "`manifest.json`" in rendered[0]


CONTAMINATED = (
    ROOT
    / "tests"
    / "fixtures"
    / "beliefbench_contamination"
    / "answer-in-evidence-fail.json"
)


def test_a_contaminated_pack_is_refused_before_it_is_scored(
    tmp_path: Path,
) -> None:
    # #437 B1: the artefact prints "a pack with any hit is refused before a
    # score is produced". That sentence has to be true for the public, pure
    # entry point too — not only for the CLI, whose load_pack happens to
    # enforce contamination by default.
    pack = tmp_path / "contaminated.json"
    pack.write_bytes(CONTAMINATED.read_bytes())
    bench = load_pack(pack, enforce_coverage=False, enforce_contamination=False)
    recorded = build_manifest(pack, bench, command="pytest contaminated leaderboard")
    manifest_path = tmp_path / "manifest.json"
    write_manifest(manifest_path, recorded)

    with pytest.raises(LeaderboardError) as error:
        render_leaderboard(
            bench,
            json.loads(manifest_path.read_text(encoding="utf-8")),
            pack_path=pack,
            manifest_path=manifest_path,
        )

    message = str(error.value)
    assert "1 structural contamination hit(s)" in message
    assert ANSWER_IN_EVIDENCE in message
    assert "refused before a score is produced" in message
    assert "| baseline |" not in message


def test_a_failed_write_keeps_the_previous_artefact(
    tmp_path: Path, manifest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A publication-shaped file is replaced atomically: a failing write leaves
    # the previous artefact, never a truncated one, and no temporary behind.
    out = tmp_path / "leaderboard.md"
    out.write_text("previous\n", encoding="utf-8")
    bench = load_pack(PACK)
    recorded = json.loads(manifest.read_text(encoding="utf-8"))

    def refuse(source: object, target: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)

    with pytest.raises(LeaderboardError, match="disk full"):
        write_leaderboard(
            out,
            bench,
            recorded,
            pack_path=PACK,
            manifest_path=manifest,
        )

    assert out.read_text(encoding="utf-8") == "previous\n"
    assert [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp")] == []
