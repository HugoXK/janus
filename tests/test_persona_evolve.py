"""`janus persona evolve`: the held-out gate plus the versioned artifact (#45).

The pure gate already lives in ``janus.persona.evolution``. These tests pin the
command boundary: the same fixture and candidate produce the same artifact byte
for byte, a dry run writes nothing, ``--apply`` writes exactly one versioned row
and a second run is idempotent, and a losing candidate leaves the store alone.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from packaging.version import Version
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Persona
from janus.memory.store import JanusStore
from janus.persona.evolution import EvolutionError, require_agentdescent
from janus.persona.lineage import persona_digest
from janus.persona.profile import DIMENSIONS
from janus.persona.weighting import build_persona

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "persona" / "evolution.json"
CANDIDATE = ROOT / "tests" / "fixtures" / "persona" / "candidate.json"

CUT = datetime(2026, 1, 1, tzinfo=timezone.utc)
AS_OF = datetime(2026, 2, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _persona(contrarian: float, persona_id: str) -> Persona:
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile["contrarian"] = contrarian
    persona = build_persona(
        profile=profile, name=persona_id, persona_id=persona_id
    )
    # A fixture persona is pinned, so the report and every digest are stable.
    persona.created_at = datetime(2025, 11, 20, tzinfo=timezone.utc)
    persona.version = "0.1.0"
    return persona


def _seed(path: Path, contrarian: float = 0.0) -> None:
    store = JanusStore(str(path))
    store.insert_persona(_persona(contrarian, "base"))


def _invoke(
    path: Path,
    *extra: str,
    incumbent: str = "base",
    candidate: Path = CANDIDATE,
) -> "object":
    return runner.invoke(
        app,
        [
            "persona",
            "evolve",
            str(FIXTURE),
            "--incumbent",
            incumbent,
            "--candidate",
            str(candidate),
            "--fitness-cut",
            CUT.isoformat(),
            "--as-of",
            AS_OF.isoformat(),
            *extra,
        ],
        env={"JANUS_DB": str(path)},
    )


def _snapshot(path: Path) -> dict[str, str]:
    store = JanusStore(str(path))
    return {
        persona.id: persona_digest(persona) for persona in store.list_personas()
    }


def _artifact(payload: dict[str, object]) -> str:
    body = {key: value for key, value in payload.items() if key != "artifact_digest"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_a_dry_run_is_reproducible_and_writes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    before = _snapshot(path)

    first = _invoke(path, "--json")
    second = _invoke(path, "--json")

    assert first.exit_code == 0, first.output
    assert first.output == second.output
    assert _snapshot(path) == before

    payload = json.loads(first.output)
    candidate = Persona.model_validate_json(CANDIDATE.read_text(encoding="utf-8"))
    assert payload["decision"] == "promote"
    assert payload["winner"] == "candidate"
    assert payload["heldout_delta"] > 0
    assert payload["seed"] == 7
    assert payload["persona_digest"] == persona_digest(candidate)
    assert (payload["train_n"], payload["holdout_n"], payload["ignored_n"]) == (
        3,
        3,
        0,
    )
    assert payload["artifact_digest"] == _artifact(payload)


def test_a_losing_candidate_leaves_the_store_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "janus.db"
    # The incumbent already carries the candidate's contrarian weight, so the
    # held-out delta is exactly zero and a tie is not a promotion.
    _seed(path, contrarian=1.0)
    before = _snapshot(path)

    result = _invoke(path, "--apply", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["decision"] == "no_promotion"
    assert payload["winner"] == "incumbent"
    assert payload["heldout_delta"] == 0.0
    assert _snapshot(path) == before


def test_apply_writes_one_versioned_row_and_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "janus.db"
    _seed(path)

    first = _invoke(path, "--apply", "--json")
    assert first.exit_code == 0, first.output
    payload = json.loads(first.output)
    assert payload["decision"] == "promote"

    store = JanusStore(str(path))
    personas = {persona.id: persona for persona in store.list_personas()}
    versioned_id = payload["versioned_id"]
    assert set(personas) == {"base", versioned_id}

    versioned = personas[versioned_id]
    assert versioned.version == payload["versioned_version"]
    assert versioned.rules["parent_id"] == "base"
    assert versioned.rules["evolution"]["as_of"] == AS_OF.isoformat()
    assert versioned.rules["evolution"]["fitness_cut"] == CUT.isoformat()
    assert versioned.rules["evolution"]["incumbent_score"] == pytest.approx(
        payload["incumbent_score"]
    )
    assert versioned.rules["evolution"]["candidate_score"] == pytest.approx(
        payload["candidate_score"]
    )
    assert "fitness" not in versioned.rules
    assert persona_digest(versioned) == payload["versioned_digest"]

    second = _invoke(path, "--apply", "--json")
    assert second.exit_code == 0, second.output
    assert second.output == first.output
    assert set(persona.id for persona in JanusStore(str(path)).list_personas()) == {
        "base",
        versioned_id,
    }


def test_missing_agentdescent_is_a_typed_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    monkeypatch.setitem(sys.modules, "agentdescent", None)

    with pytest.raises(EvolutionError) as raised:
        require_agentdescent()
    assert raised.value.code == "dependency_missing"
    assert "janus-market[evolution]" in str(raised.value)

    result = _invoke(path, "--proposer", "agentdescent")
    assert result.exit_code == 1
    assert "dependency_missing" in result.output
    assert "janus-market[evolution]" in result.output


def test_a_fitness_cut_before_every_scenario_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    early = datetime(2025, 1, 1, tzinfo=timezone.utc)

    result = runner.invoke(
        app,
        [
            "persona",
            "evolve",
            str(FIXTURE),
            "--incumbent",
            "base",
            "--candidate",
            str(CANDIDATE),
            "--fitness-cut",
            early.isoformat(),
            "--as-of",
            AS_OF.isoformat(),
        ],
        env={"JANUS_DB": str(path)},
    )

    assert result.exit_code == 2
    assert "train_empty" in result.output
    assert early.isoformat() in result.output


def test_an_unknown_incumbent_names_the_id(tmp_path: Path) -> None:
    path = tmp_path / "janus.db"
    _seed(path)

    result = runner.invoke(
        app,
        [
            "persona",
            "evolve",
            str(FIXTURE),
            "--incumbent",
            "missing",
            "--candidate",
            str(CANDIDATE),
            "--fitness-cut",
            CUT.isoformat(),
            "--as-of",
            AS_OF.isoformat(),
        ],
        env={"JANUS_DB": str(path)},
    )

    assert result.exit_code == 2
    assert "window_invalid" in result.output
    assert "missing" in result.output


def test_a_scenarios_payload_that_is_not_a_list_is_a_typed_refusal(
    tmp_path: Path,
) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({"scenarios": "x"}), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "persona",
            "evolve",
            str(broken),
            "--incumbent",
            "base",
            "--candidate",
            str(CANDIDATE),
            "--fitness-cut",
            CUT.isoformat(),
            "--as-of",
            AS_OF.isoformat(),
        ],
        env={"JANUS_DB": str(path)},
    )

    # `{"scenarios": "x"}` used to iterate the string and surface a TypeError as
    # a traceback; the boundary must name the field and exit 2 instead.
    assert result.exit_code == 2
    assert "scenarios" in result.output
    assert "Traceback" not in result.output


def test_a_second_chained_promotion_writes_a_pep_440_version(tmp_path: Path) -> None:
    """#807 B1: promoting an already-promoted persona stays a version.

    The old artifact builder appended ``+<prefix>`` to the incumbent's whole
    version, so a second promotion minted ``0.1.0+<a>+<b>`` -- two local
    separators, which ``packaging.version.Version`` refuses. The local segment
    names this promotion; the chain lives in the id and ``rules["parent_id"]``.
    """

    path = tmp_path / "janus.db"
    _seed(path)
    weaker = tmp_path / "weaker.json"
    body = json.loads(CANDIDATE.read_text(encoding="utf-8"))
    body["id"] = "acme-weaker"
    body["name"] = "Weaker candidate"
    body["profile"]["contrarian"] = 0.5
    weaker.write_text(json.dumps(body), encoding="utf-8")

    first = _invoke(path, "--apply", "--json", candidate=weaker)
    assert first.exit_code == 0, first.output
    first_payload = json.loads(first.output)
    assert first_payload["decision"] == "promote"
    assert Version(first_payload["versioned_version"])

    second = _invoke(
        path,
        "--apply",
        "--json",
        incumbent=first_payload["versioned_id"],
    )
    assert second.exit_code == 0, second.output
    second_payload = json.loads(second.output)
    assert second_payload["decision"] == "promote"
    assert second_payload["versioned_id"] != first_payload["versioned_id"]

    version = Version(second_payload["versioned_version"])
    assert version.local is not None
    assert version.local.count(".") == 0
    # The local segment is exactly this promotion's digest prefix, so the id
    # chain and the version cannot drift apart.
    prefix = second_payload["versioned_id"].rsplit("@", 1)[1]
    assert second_payload["versioned_version"] == f"0.1.0+{prefix}"

    stored = JanusStore(str(path)).get_persona(second_payload["versioned_id"])
    assert stored is not None
    assert stored.version == second_payload["versioned_version"]
    assert stored.rules["parent_id"] == first_payload["versioned_id"]
    assert {persona.id for persona in JanusStore(str(path)).list_personas()} == {
        "base",
        first_payload["versioned_id"],
        second_payload["versioned_id"],
    }
