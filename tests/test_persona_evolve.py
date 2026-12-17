"""`janus persona evolve`: the held-out gate plus the versioned artifact (#45).

The pure gate already lives in ``janus.persona.evolution``. These tests pin the
command boundary: the same fixture and candidate produce the same artifact byte
for byte, a dry run writes nothing, ``--apply`` writes exactly one versioned row
and a second run is idempotent, and a losing candidate leaves the store alone.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from packaging.version import Version
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Persona
from janus.memory.store import JanusStore
from janus.persona.evolution import (
    EvolutionError,
    agentdescent_propose,
    agentdescent_reward,
    agentdescent_run,
    agentdescent_tasks,
    candidate_from_agentdescent,
    require_agentdescent,
)
from janus.persona.lineage import persona_digest
from janus.persona.profile import DIMENSIONS
from janus.persona.tournament import TournamentScenario, persona_probability
from janus.persona.weighting import PersonaPolicy, build_persona

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "persona" / "evolution.json"
CANDIDATE = ROOT / "tests" / "fixtures" / "persona" / "candidate.json"

CUT = datetime(2026, 1, 1, tzinfo=timezone.utc)
AGENT_CUT = datetime(2026, 1, 10, tzinfo=timezone.utc)
AS_OF = datetime(2026, 2, 1, tzinfo=timezone.utc)
runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter
    splits option names into separately styled runs."""
    return _ANSI.sub("", text)

REPORT_KEYS = {
    "winner", "decision", "incumbent_id", "candidate_id", "heldout_delta",
    "seed", "persona_digest", "fitness_cut", "as_of", "train_n", "holdout_n",
    "ignored_n", "incumbent_score", "candidate_score", "versioned_id",
    "versioned_version", "versioned_digest", "artifact_digest",
}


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


# --- #806: AgentDescent as a proposal source behind the held-out gate ---


def _agent_profile(contrarian: float) -> dict[str, float]:
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile["contrarian"] = contrarian
    return profile


def _canonical(profile: dict[str, float]) -> str:
    return json.dumps(profile, sort_keys=True, separators=(",", ":"))


def _agent_result(
    profile: dict[str, float],
    *,
    rendered: str | None = None,
    error: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        rendered=_canonical(profile) if rendered is None else rendered,
        error=error,
        final_reward=0.75,
        initial_reward=0.5,
        stop_reason="max_rounds",
        history=["round-1", "round-2", "round-3"],
    )


def _invoke_agentdescent(
    path: Path, *extra: str, fitness_cut: datetime = AGENT_CUT
) -> "object":
    return runner.invoke(
        app,
        [
            "persona",
            "evolve",
            str(FIXTURE),
            "--incumbent",
            "base",
            "--proposer",
            "agentdescent",
            "--fitness-cut",
            fitness_cut.isoformat(),
            "--as-of",
            AS_OF.isoformat(),
            *extra,
        ],
        env={"JANUS_DB": str(path)},
    )


def _stub_agentdescent(
    monkeypatch: pytest.MonkeyPatch, *, result: object, captured: dict[str, object]
) -> ModuleType:
    module = ModuleType("agentdescent")

    class Task:
        def __init__(self, id: str, prompt: str, meta: object = None) -> None:
            self.id = id
            self.prompt = prompt
            self.meta = meta

    class SingleSlot:
        def __init__(self, key: str, initial_value: str) -> None:
            self.key = key
            self.initial_value = initial_value
            captured["slot"] = (key, initial_value)

    def evolve(*args: object, **kwargs: object) -> object:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return result

    module.Task = Task  # type: ignore[attr-defined]
    module.SingleSlot = SingleSlot  # type: ignore[attr-defined]
    module.evolve = evolve  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agentdescent", module)
    return module


def _scenario(sid: str, resolved: datetime) -> TournamentScenario:
    return TournamentScenario(
        id=sid,
        entity_id="ACME",
        as_of=datetime(2025, 12, 1, tzinfo=timezone.utc),
        resolved_at=resolved,
        outcome=1.0,
        features={"rsi_14": 50.0},
    )


def test_candidate_from_agentdescent_maps_the_evolved_profile() -> None:
    incumbent = _persona(0.0, "base")
    profile = _agent_profile(1.0)
    result = _agent_result(profile)

    candidate = candidate_from_agentdescent(result, incumbent, as_of=AS_OF)

    assert candidate.created_at == AS_OF
    assert list(candidate.profile) == DIMENSIONS
    assert candidate.profile == pytest.approx(profile)
    assert candidate.weights == PersonaPolicy(candidate.profile).feature_weights()
    assert candidate.id == "base@agentdescent"
    assert candidate.name == "base (AgentDescent)"
    assert candidate.version == "0.1.0"
    rules = candidate.rules["agentdescent"]
    assert set(rules) == {
        "rendered_digest", "final_reward", "initial_reward", "stop_reason", "rounds"
    }
    assert rules == {
        "rendered_digest": hashlib.sha256(result.rendered.encode("utf-8")).hexdigest(),
        "final_reward": 0.75,
        "initial_reward": 0.5,
        "stop_reason": "max_rounds",
        "rounds": 3,
    }
    assert "agentdescent" not in incumbent.rules

    reordered = json.dumps({key: profile[key] for key in reversed(DIMENSIONS)})
    reordered_result = _agent_result(profile, rendered=reordered)
    assert persona_digest(
        candidate_from_agentdescent(reordered_result, incumbent, as_of=AS_OF)
    ) == persona_digest(candidate)


def test_candidate_from_agentdescent_refuses_failed_and_malformed_results() -> None:
    incumbent = _persona(0.0, "base")
    with pytest.raises(EvolutionError) as raised:
        candidate_from_agentdescent(
            _agent_result(_agent_profile(1.0), error="backend down"),
            incumbent,
            as_of=AS_OF,
        )
    assert raised.value.code == "agentdescent_failed"
    assert "backend down" in str(raised.value)

    bad_renders = [
        "not json",
        "{}",
        _canonical({**_agent_profile(1.0), "extra": 0.5}),
        json.dumps({**_agent_profile(1.0), "contrarian": True}),
        json.dumps({**_agent_profile(1.0), "horizon": float("nan")}),
        json.dumps({**_agent_profile(1.0), "horizon": float("inf")}),
        json.dumps({**_agent_profile(1.0), "horizon": 1.1}),
    ]
    for rendered in bad_renders:
        with pytest.raises(EvolutionError) as raised:
            candidate_from_agentdescent(
                _agent_result(_agent_profile(1.0), rendered=rendered),
                incumbent,
                as_of=AS_OF,
            )
        assert raised.value.code == "agentdescent_unmappable"


def test_agentdescent_stub_cli_is_deterministic_and_sees_only_training_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    result = _agent_result(_agent_profile(1.0))
    captured: dict[str, object] = {}
    _stub_agentdescent(monkeypatch, result=result, captured=captured)

    first = _invoke_agentdescent(path, "--json")
    second = _invoke_agentdescent(path, "--json")

    assert first.exit_code == 0, first.output
    assert first.output == second.output
    payload = json.loads(first.output)
    assert set(payload) == REPORT_KEYS
    assert payload["candidate_id"] == "base@agentdescent"
    assert payload["seed"] == 7

    args = captured["args"]
    kwargs = captured["kwargs"]
    tasks = args[0]
    assert args[1] is agentdescent_reward
    assert tasks[0].meta["outcome"] == 1.0
    assert [task.id for task in tasks] == [
        "ev-2025-12-05",
        "ev-2025-12-12",
        "ev-2025-12-19",
        "ev-2026-01-08",
    ]
    assert "ev-2026-01-22" not in [task.id for task in tasks]
    assert "ev-2026-01-29" not in [task.id for task in tasks]
    assert kwargs["n_workers"] == 1
    assert kwargs["max_concurrency"] == 1
    assert kwargs["seed"] == 7
    assert kwargs["rounds"] == 3
    assert kwargs["verbose"] is False
    assert kwargs["run"] is agentdescent_run
    assert kwargs["propose"] is agentdescent_propose
    key, initial_value = captured["slot"]
    assert key == "profile"
    assert initial_value == _canonical(_agent_profile(0.0))


def test_agentdescent_apply_respects_the_gate_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    losing_path = tmp_path / "losing.db"
    _seed(losing_path)
    captured: dict[str, object] = {}
    _stub_agentdescent(
        monkeypatch,
        result=_agent_result(_agent_profile(0.0)),
        captured=captured,
    )
    before = _snapshot(losing_path)
    losing = _invoke_agentdescent(losing_path, "--apply", "--json")
    assert losing.exit_code == 0, losing.output
    assert json.loads(losing.output)["decision"] == "no_promotion"
    assert _snapshot(losing_path) == before

    path = tmp_path / "winning.db"
    _seed(path)
    captured.clear()
    _stub_agentdescent(
        monkeypatch, result=_agent_result(_agent_profile(1.0)), captured=captured
    )
    first = _invoke_agentdescent(path, "--apply", "--json")
    assert first.exit_code == 0, first.output
    payload = json.loads(first.output)
    assert payload["decision"] == "promote"
    versioned_id = payload["versioned_id"]
    assert versioned_id == f"base@{payload['persona_digest'][:12]}"
    stored = JanusStore(str(path)).get_persona(versioned_id)
    assert stored is not None
    assert stored.rules["agentdescent"] == {
        "rendered_digest": hashlib.sha256(
            _canonical(_agent_profile(1.0)).encode("utf-8")
        ).hexdigest(),
        "final_reward": 0.75,
        "initial_reward": 0.5,
        "stop_reason": "max_rounds",
        "rounds": 3,
    }
    assert stored.rules["evolution"]["as_of"] == AS_OF.isoformat()
    assert len(_snapshot(path)) == 2

    second = _invoke_agentdescent(path, "--apply", "--json")
    assert second.exit_code == 0, second.output
    assert second.output == first.output
    assert len(_snapshot(path)) == 2


def test_agentdescent_cli_refusals_are_typed_and_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    before = _snapshot(path)
    captured: dict[str, object] = {}

    _stub_agentdescent(
        monkeypatch,
        result=_agent_result(_agent_profile(1.0), rendered="not json"),
        captured=captured,
    )
    unmappable = _invoke_agentdescent(path, "--json")
    assert unmappable.exit_code == 2
    assert "error [agentdescent_unmappable]:" in unmappable.output
    assert "Traceback" not in unmappable.output
    assert _snapshot(path) == before

    _stub_agentdescent(
        monkeypatch,
        result=_agent_result(_agent_profile(1.0), error="backend down"),
        captured=captured,
    )
    failed = _invoke_agentdescent(path, "--json")
    assert failed.exit_code == 2
    assert "error [agentdescent_failed]:" in failed.output
    assert "Traceback" not in failed.output
    assert _snapshot(path) == before

    captured.clear()
    _stub_agentdescent(
        monkeypatch,
        result=_agent_result(_agent_profile(1.0)),
        captured=captured,
    )
    missing = _invoke_agentdescent(path, "--json", fitness_cut=CUT)
    assert missing.exit_code == 2
    assert "error [agentdescent_tasks_invalid]:" in missing.output
    assert "Traceback" not in missing.output
    assert "args" not in captured
    assert _snapshot(path) == before

    conflict = _invoke_agentdescent(path, "--candidate", str(CANDIDATE))
    assert conflict.exit_code == 2
    assert "--candidate" in _plain(conflict.output)
    assert "args" not in captured
    assert _snapshot(path) == before


def test_agentdescent_tasks_refuses_fewer_than_four_and_duplicate_ids() -> None:
    rows = [
        _scenario("a", datetime(2025, 12, 5, tzinfo=timezone.utc)),
        _scenario("b", datetime(2025, 12, 12, tzinfo=timezone.utc)),
        _scenario("c", datetime(2025, 12, 19, tzinfo=timezone.utc)),
    ]
    with pytest.raises(EvolutionError) as raised:
        agentdescent_tasks(rows, fitness_cut=CUT)
    assert raised.value.code == "agentdescent_tasks_invalid"

    duplicate = rows + [_scenario("a", datetime(2026, 1, 8, tzinfo=timezone.utc))]
    with pytest.raises(EvolutionError) as raised:
        agentdescent_tasks(duplicate, fitness_cut=AGENT_CUT)
    assert raised.value.code == "agentdescent_tasks_invalid"


def test_offline_agentdescent_callables_are_deterministic_and_need_no_key() -> None:
    profile = _agent_profile(0.0)
    rendered = _canonical(profile)
    features = {"rsi_14": 65.0, "return_21d": 0.05, "breadth": 0.7}
    task = SimpleNamespace(
        id="t-1", prompt="", meta={"features": features, "outcome": 1.0}
    )
    output = agentdescent_run(rendered, task)
    probability = json.loads(output)["probability"]
    assert 0.0 < probability < 1.0
    probe = Persona(id="probe", name="probe", profile=profile, weights={})
    assert probability == pytest.approx(persona_probability(features, probe))
    reward = agentdescent_reward(task, output)
    assert reward == pytest.approx(1.0 - (probability - 1.0) ** 2)

    first = agentdescent_propose(rendered, task, output, reward)
    second = agentdescent_propose(rendered, task, output, reward)
    assert isinstance(first, str)
    assert first == second
    evolved = json.loads(first)
    assert set(evolved) == set(DIMENSIONS)
    assert all(0.0 <= value <= 1.0 for value in evolved.values())

    perfect = SimpleNamespace(
        id="t-2", prompt="", meta={"features": features, "outcome": 0.5}
    )
    perfect_output = json.dumps({"probability": 0.5})
    assert agentdescent_reward(perfect, perfect_output) == 1.0
    assert agentdescent_propose(rendered, perfect, perfect_output, 1.0) is None


def test_real_agentdescent_package_maps_to_a_persona_if_installed() -> None:
    agentdescent = pytest.importorskip("agentdescent")
    tasks = [
        agentdescent.Task(
            id=f"t-{index}",
            prompt="p",
            meta={"features": {"rsi_14": 50.0}, "outcome": float(index % 2)},
        )
        for index in range(4)
    ]
    result = agentdescent.evolve(
        tasks,
        agentdescent_reward,
        run=agentdescent_run,
        propose=agentdescent_propose,
        strategy=agentdescent.SingleSlot(
            key="profile", initial_value=_canonical(_agent_profile(0.0))
        ),
        rounds=1,
        n_workers=1,
        max_concurrency=1,
        seed=7,
    )
    candidate = candidate_from_agentdescent(
        result, _persona(0.0, "base"), as_of=AS_OF
    )
    assert candidate.id == "base@agentdescent"
