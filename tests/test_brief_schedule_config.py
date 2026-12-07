"""The shipped ``config/brief.toml`` is parsed by the suite (#684).

``load_brief_schedule()`` reads ``config/brief.toml`` whenever ``--schedule`` is
omitted, and every other brief-schedule test builds its file in ``tmp_path``.
So a required key renamed in the sample ships a config the CLI cannot open with
nothing red. This is the brief-side twin of
``tests/test_retention_schedule.py::test_default_schedule_file_parses``: the
repository's own file, through the real loader, with the values it declares.
"""

from __future__ import annotations

from pathlib import Path

from janus.brief.schedule import DEFAULT_SCHEDULE_PATH, load_brief_schedule


def test_default_brief_schedule_file_parses() -> None:
    path = Path(DEFAULT_SCHEDULE_PATH)

    assert path.is_file(), f"the shipped schedule is missing: {path}"
    schedule = load_brief_schedule(path)

    assert schedule.source == str(path)
    # `job` is commented out in the sample on purpose: leaving it out must mean
    # "brief", not "whatever the loader changes its default to".
    assert schedule.job == "brief"
    assert (schedule.local_time.hour, schedule.local_time.minute) == (7, 30)
    assert schedule.timezone == "America/New_York"
    assert schedule.entities == ("ACME",)
    assert str(schedule.output_dir) == ".janus/briefs"
    assert str(schedule.log_path) == ".janus/briefs/run.log"
