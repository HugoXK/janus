# Code tour

Where things live, in the order a newcomer usually needs them. Every path and
every `file:line` below is checked by `tests/test_code_tour.py`, so a rename or a
moved entry point fails the suite instead of leaving this page stale.

| Area | Path | What it owns | Entry point | Command |
| --- | --- | --- | --- | --- |
| Memory | `core/janus/memory/` | Observations, point-in-time views, audit chain, snapshots | `core/janus/memory/store.py:101` (`JanusStore`) | `uv run pytest tests/test_store_threading.py -q` |
| Analysis | `core/janus/analysis/` | Deterministic indicators and feature materialisation | `core/janus/analysis/feature_store.py:22` (`FeatureStore`) | `uv run pytest tests/test_feature_store_threading.py -q` |
| Forecast | `core/janus/forecast/` | Prediction records, settlement, Brier / log loss, calibration | `core/janus/forecast/calibration.py:22` (`brier_score`) | `uv run pytest tests/test_calibration_service.py -q` |
| Evaluation | `core/janus/eval/` | BeliefBench, finance benchmarks, research bundles | `core/janus/eval/beliefbench.py:212` (`BeliefBench`) | `uv run pytest tests/test_beliefbench.py -q` |
| Brief | `core/janus/brief/` | The daily brief: facts, gaps, rendering, schedules | `core/janus/brief/render.py:30` (`BriefRangeError`) | `uv run pytest tests/test_brief.py -q` |
| MCP surface | `core/janus/mcp/` | One service façade, scoped tools, the MCP server wrapper | `core/janus/mcp/service.py:101` (`JanusService`) | `uv run pytest tests/test_mcp_service.py -q` |
| Scripts | `scripts/` | Gate and release plumbing that is not Python API | `scripts/merge-pr.sh:1` | `bash -n scripts/merge-pr.sh` |
| Tests | `tests/` | The suite the five local gates run | `pyproject.toml:61` | `uv run pytest -q` |

## How the gates map to the tree

The five local gates are described in `docs/REVIEW-CHECKLIST.md` and defined in
`Makefile:12-40`. When a change touches one of the areas above, the matching
test file in the command column is the first thing to run; the full suite is the
last.

## Where to read next

- `docs/ARCHITECTURE.md` — the invariants behind the module boundaries.
- `docs/REVIEW-CHECKLIST.md` — what a review of a change in any of these areas
  has to check before merge.
- `docs/BACKLOG.md` — the cards, grouped by area, with the state of each.
