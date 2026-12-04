#!/usr/bin/env python3
"""Case study 1: the point-in-time brief for one entity (#61).

Run with ``uv run python examples/case_study_brief.py``. Offline, no API key, no
environment variables: the store is built in a temporary directory and thrown
away. The output is identical on every run — the fixed ``as_of`` below is the
only clock the brief is allowed to see, and the row published after it must not
appear in the counts.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _fixtures as fixtures  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as workdir:
        store = fixtures.make_store(str(Path(workdir) / "case.db"))
        fixtures.seed_observations(store)
        fixtures.seed_thesis(store)

        payload = fixtures.service(store).brief(fixtures.ENTITY, as_of=fixtures.AS_OF)

        # The brief is the JSON a user would keep; write it so the run leaves a
        # concrete artifact, then print the summary a terminal reader needs.
        out = Path(workdir) / "brief-ACME.json"
        rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        out.write_text(rendered, encoding="utf-8")
        brief_lines = len(rendered.splitlines())
        leaked = fixtures.AFTER_AS_OF_SOURCE in rendered
        if leaked:
            raise RuntimeError(
                f"{fixtures.AFTER_AS_OF_SOURCE} leaked into the brief: the "
                "point-in-time cut is broken"
            )

    print("Janus case study: brief")
    print(f"as_of={fixtures.AS_OF.isoformat()}")
    print(
        f"entity={fixtures.ENTITY} observations={len(payload['observations'])} "
        f"theses={len(payload['theses'])} forecasts={len(payload['forecasts'])}"
    )
    print(f"brief-ACME.json lines={brief_lines}")
    print(f"post_as_of_row_present={str(leaked).lower()}")
    print("The row published after as_of is not in the brief: research tooling, not investment advice.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
