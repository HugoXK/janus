"""Contract tests for the per-fragment backlog table renderer.

Each test builds its own fragment directory and target file under ``tmp_path``;
nothing here reads or writes the real ``docs/BACKLOG.md``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.backlog_fragments import (
    BEGIN_MARKER,
    END_MARKER,
    check,
    main,
    render,
    write,
)

COLUMNS = "| Id | Area | Priority | Status | Title |"
RULE = "| --- | --- | --- | --- | --- |"


def _row(fragment_id: str, area: str = "dx", priority: str = "P2") -> str:
    return f"| {fragment_id} | {area} | {priority} | planned | Title for {fragment_id} |"


def _table(*rows: str) -> str:
    return "\n".join([COLUMNS, RULE, *rows]) + "\n"


def _fragment(directory: Path, name: str, row: str, body: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(row + "\n" + body, encoding="utf-8")
    return path


def _target(path: Path, table: str, *, before: str = "# Backlog\n\n", after: str = "\nfooter\n") -> Path:
    path.write_text(f"{before}{BEGIN_MARKER}\n{table}{END_MARKER}\n{after}", encoding="utf-8")
    return path


def test_render_sorts_by_numeric_id_not_lexicographically(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-10.md", _row("JAN-10"))
    _fragment(fragments, "JAN-9.md", _row("JAN-9"))
    _fragment(fragments, "JAN-100.md", _row("JAN-100"))

    assert render(fragments) == _table(_row("JAN-9"), _row("JAN-10"), _row("JAN-100"))


def test_render_is_deterministic_and_ignores_fragment_body(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-002.md", _row("JAN-002"), body="Some prose that is not part of the row.\n")
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))

    first = render(fragments)
    second = render(fragments)
    assert first == second
    assert first == _table(_row("JAN-001"), _row("JAN-002"))


def test_empty_directory_renders_a_header_only_table(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    fragments.mkdir()
    assert render(fragments) == _table()


def test_missing_directory_names_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent"
    with pytest.raises(ValueError, match=f"fragment directory does not exist: {missing}"):
        render(missing)


def test_duplicate_ids_name_both_files(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    first = _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    second = _fragment(fragments, "JAN-001-dup.md", _row("JAN-001"))

    with pytest.raises(ValueError) as caught:
        render(fragments)
    message = str(caught.value)
    assert first.name in message
    assert second.name in message
    assert "JAN-001" in message


def test_missing_column_names_the_file_and_the_column(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "JAN-001.md", "| JAN-001 | dx | P2 | planned |")

    with pytest.raises(ValueError) as caught:
        render(fragments)
    message = str(caught.value)
    assert path.name in message
    assert "Title" in message


def test_extra_column_is_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "JAN-001.md", "| JAN-001 | dx | P2 | planned | T | extra |")

    with pytest.raises(ValueError, match=path.name):
        render(fragments)


def test_a_row_that_is_not_pipe_delimited_is_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", "JAN-001 | dx | P2 | planned | T")

    with pytest.raises(
        ValueError,
        match=r"expected a pipe-delimited table row starting and ending with '\|'",
    ):
        render(fragments)


def test_an_id_that_is_not_jan_numbered_is_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "JAN-001.md", _row("JAN-one"))

    with pytest.raises(ValueError, match=path.name):
        render(fragments)


def test_empty_cell_names_the_column(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "JAN-001.md", "| JAN-001 |  | P2 | planned | T |")

    with pytest.raises(ValueError) as caught:
        render(fragments)
    message = str(caught.value)
    assert path.name in message
    assert "Area" in message


def test_invalid_utf8_names_the_file(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    fragments.mkdir()
    path = fragments / "JAN-001.md"
    path.write_bytes(b"| JAN-001 | dx | P2 | planned | \xff |\n")

    with pytest.raises(ValueError) as caught:
        render(fragments)
    assert path.name in str(caught.value)


def test_check_passes_on_a_matching_table(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    target = _target(tmp_path / "BACKLOG.md", render(fragments))

    assert check(fragments, target) == 0


def test_check_reports_the_first_differing_line_with_file_and_number(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    _fragment(fragments, "JAN-002.md", _row("JAN-002"))
    stale = _table(_row("JAN-001"), _row("JAN-002", area="data"))
    target = _target(tmp_path / "BACKLOG.md", stale)

    assert check(fragments, target) == 1
    out = capsys.readouterr().out
    # Before = "# Backlog\n\n" (2 lines), begin marker on line 3, header and
    # rule on 4-5, so the second row (the stale one) is file line 7.
    assert f"{target}:7:" in out
    assert "JAN-002" in out


def test_check_detects_whitespace_drift_on_a_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    drifted = render(fragments).replace("| JAN-001 |", "| JAN-001  |")
    target = _target(tmp_path / "BACKLOG.md", drifted)

    assert check(fragments, target) == 1
    # Header is file line 4, the rule line 5, the drifted row line 6.
    assert f"{target}:6:" in capsys.readouterr().out


def test_check_refuses_a_target_without_markers(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    target = tmp_path / "BACKLOG.md"
    target.write_text("# Backlog\n", encoding="utf-8")

    with pytest.raises(ValueError, match=target.name):
        check(fragments, target)


def test_write_replaces_only_the_table_segment(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    target = _target(tmp_path / "BACKLOG.md", _table(), before="# Backlog\n\nintro\n\n", after="\nfooter text\n")

    write(fragments, target)

    text = target.read_text(encoding="utf-8")
    assert render(fragments) in text
    assert text.startswith("# Backlog\n\nintro\n\n" + BEGIN_MARKER + "\n")
    assert text.endswith(END_MARKER + "\n" + "\nfooter text\n")


def test_cli_check_exit_codes_and_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    matching = _target(tmp_path / "good.md", render(fragments))
    stale = _target(tmp_path / "stale.md", _table())

    assert main(["--check", "--fragments", str(fragments), "--target", str(matching)]) == 0
    assert "up to date" in capsys.readouterr().out
    assert main(["--check", "--fragments", str(fragments), "--target", str(stale)]) == 1
    assert "stale" in capsys.readouterr().out


def test_cli_invalid_input_exits_nonzero_and_names_the_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "absent"
    target = tmp_path / "BACKLOG.md"
    target.write_text("# Backlog\n", encoding="utf-8")

    assert main(["--check", "--fragments", str(missing), "--target", str(target)]) == 2
    err = capsys.readouterr().err
    assert str(missing) in err


def test_lowercase_fragment_name_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "jan-950.md", _row("JAN-950"))
    target = _target(tmp_path / "BACKLOG.md", _table())

    with pytest.raises(ValueError) as caught:
        render(fragments)
    assert path.name in str(caught.value)

    assert main(["--check", "--fragments", str(fragments), "--target", str(target)]) == 2
    assert path.name in capsys.readouterr().err


@pytest.mark.parametrize("name", ["JAN-950.MD", "JAN-950.markdown", "JAN-950.md.bak"])
def test_fragment_name_with_wrong_extension_is_refused(tmp_path: Path, name: str) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, name, _row("JAN-950"))

    with pytest.raises(ValueError, match=path.name):
        render(fragments)


def test_fragment_name_with_a_leading_zero_is_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "JAN-0950.md", _row("JAN-950"))

    with pytest.raises(ValueError, match=path.name):
        render(fragments)


def test_fragment_name_must_match_the_id_on_line_one(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "JAN-950.md", _row("JAN-951"))

    with pytest.raises(ValueError) as caught:
        render(fragments)
    message = str(caught.value)
    assert path.name in message
    assert "JAN-951" in message


def test_a_directory_named_like_a_fragment_is_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    fragments.mkdir()
    path = fragments / "JAN-950.md"
    path.mkdir()

    with pytest.raises(ValueError, match=path.name):
        render(fragments)


def test_entries_that_do_not_start_with_jan_stay_ignored(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    (fragments / "README.md").write_text("notes\n", encoding="utf-8")
    (fragments / ".gitkeep").write_text("", encoding="utf-8")
    (fragments / "seconds.md").write_text("not a fragment\n", encoding="utf-8")

    assert render(fragments) == _table(_row("JAN-001"))


def test_write_reports_a_noop_without_touching_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    target = _target(tmp_path / "BACKLOG.md", _table())

    assert main(["--write", "--fragments", str(fragments), "--target", str(target)]) == 0
    assert "updated" in capsys.readouterr().out
    first = target.read_bytes()
    first_mtime = target.stat().st_mtime_ns

    assert main(["--write", "--fragments", str(fragments), "--target", str(target)]) == 0
    out = capsys.readouterr().out
    assert "already up to date" in out
    assert "updated" not in out
    assert target.read_bytes() == first
    assert target.stat().st_mtime_ns == first_mtime


def test_two_begin_markers_are_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    target = tmp_path / "BACKLOG.md"
    target.write_text(
        f"{BEGIN_MARKER}\n{_table()}{BEGIN_MARKER}\n{END_MARKER}\n", encoding="utf-8"
    )

    with pytest.raises(ValueError) as caught:
        check(fragments, target)
    message = str(caught.value)
    assert target.name in message
    assert "exactly one" in message


def test_two_end_markers_are_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    target = tmp_path / "BACKLOG.md"
    target.write_text(
        f"{BEGIN_MARKER}\n{_table()}{END_MARKER}\n{END_MARKER}\n", encoding="utf-8"
    )

    with pytest.raises(ValueError) as caught:
        check(fragments, target)
    message = str(caught.value)
    assert target.name in message
    assert "exactly one" in message


def test_end_before_begin_is_refused(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    target = tmp_path / "BACKLOG.md"
    target.write_text(f"{END_MARKER}\n{_table()}{BEGIN_MARKER}\n", encoding="utf-8")

    with pytest.raises(ValueError) as caught:
        check(fragments, target)
    message = str(caught.value)
    assert target.name in message
    assert "before" in message


def test_a_duplicate_style_name_is_refused_when_it_is_alone(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, "JAN-950-dup.md", _row("JAN-950"))

    with pytest.raises(ValueError) as caught:
        render(fragments)
    message = str(caught.value)
    assert path.name in message
    assert "JAN-950.md" in message


@pytest.mark.parametrize(
    "name", ["jan-950.md", "JAN-950.MD", "JAN-950.markdown", "JAN-0950.md"]
)
def test_cli_check_refuses_each_near_miss_with_exit_2(
    tmp_path: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fragments = tmp_path / "backlog"
    path = _fragment(fragments, name, _row("JAN-950"))
    target = _target(tmp_path / "BACKLOG.md", _table())

    assert main(["--check", "--fragments", str(fragments), "--target", str(target)]) == 2
    assert path.name in capsys.readouterr().err


def test_cli_check_refuses_a_directory_named_like_a_fragment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fragments = tmp_path / "backlog"
    fragments.mkdir()
    (fragments / "JAN-950.md").mkdir()
    target = _target(tmp_path / "BACKLOG.md", _table())

    assert main(["--check", "--fragments", str(fragments), "--target", str(target)]) == 2
    assert "JAN-950.md" in capsys.readouterr().err


def _sample_row(fragment_id: str) -> str:
    return (
        f"| {fragment_id} | dx | P2 | example | Sample entry for {fragment_id} |"
    )


def test_example_fragments_move_out_of_the_plan_table(tmp_path: Path) -> None:
    """#677: a sample is a fixture, not a plan row."""

    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-901.md", _sample_row("JAN-901"))
    _fragment(fragments, "JAN-902.md", _sample_row("JAN-902"))

    rendered = render(fragments)
    plan, _, samples = rendered.partition("### Sample fragments")
    assert _table() in plan
    assert "| JAN-901 |" not in plan
    assert "| JAN-902 |" not in plan
    assert samples
    assert _sample_row("JAN-901") in rendered
    assert _sample_row("JAN-902") in rendered
    assert rendered.count("| example |") == 2


def test_a_mixed_directory_splits_plan_rows_from_samples(tmp_path: Path) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    _fragment(fragments, "JAN-901.md", _sample_row("JAN-901"))
    _fragment(fragments, "JAN-002.md", _row("JAN-002"))

    rendered = render(fragments)
    plan, _, samples = rendered.partition("### Sample fragments")
    assert plan == _table(_row("JAN-001"), _row("JAN-002")) + "\n"
    assert samples
    assert "| JAN-901 |" in samples
    assert "| JAN-001 |" not in samples
    assert "| JAN-002 |" not in samples


def test_write_keeps_both_generated_sections_in_the_marked_segment(
    tmp_path: Path,
) -> None:
    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    _fragment(fragments, "JAN-901.md", _sample_row("JAN-901"))
    target = _target(tmp_path / "BACKLOG.md", _table())

    assert write(fragments, target) is True
    text = target.read_text(encoding="utf-8")
    segment = text.split(BEGIN_MARKER)[1].split(END_MARKER)[0]
    assert "Sample fragments" in segment
    assert "JAN-901" in segment
    assert check(fragments, target) == 0


EXPECTED_SAMPLE_HEADING = "### Sample fragments (fixtures, not commitments)"


def test_the_sample_block_uses_the_specified_heading_and_order(
    tmp_path: Path,
) -> None:
    """#677 AC1: plan table, one blank line, the fixed heading, one blank
    line, then the sample table -- and nothing between the heading and its
    table."""

    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    _fragment(fragments, "JAN-901.md", _sample_row("JAN-901"))

    expected = f"{_table(_row('JAN-001'))}\n{EXPECTED_SAMPLE_HEADING}\n\n{_table(_sample_row('JAN-901'))}"
    assert render(fragments) == expected


def test_the_plan_section_holds_no_example_row(tmp_path: Path) -> None:
    """#677 AC3, as ruled by the Dev Lead: the plan section (everything before
    the sample heading) carries no ``example`` status row. The sample rows keep
    their literal ``example`` cell, so the file-wide count stays 3 on this
    tree."""

    fragments = tmp_path / "backlog"
    _fragment(fragments, "JAN-001.md", _row("JAN-001"))
    _fragment(fragments, "JAN-901.md", _sample_row("JAN-901"))
    _fragment(fragments, "JAN-902.md", _sample_row("JAN-902"))

    plan, _, samples = render(fragments).partition(EXPECTED_SAMPLE_HEADING)
    assert "| example |" not in plan
    assert samples.count("| example |") == 2
