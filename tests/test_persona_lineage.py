from __future__ import annotations

import hashlib
import inspect
import json
from datetime import datetime, timedelta, timezone

import pytest

from janus.memory.models import Persona
from janus.memory.store import JanusStore
from janus.persona.lineage import (
    Generation,
    LineageCycleError,
    LineageGapError,
    canonical_persona_json,
    compare_generations,
    fitness_from_returns,
    lineage,
    persona_digest,
)
from janus.persona.tournament import max_drawdown

T0 = datetime(2026, 1, 1, 9, 30, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=30)
T2 = T1 + timedelta(days=30)


def _persona(
    persona_id: str,
    created_at: datetime,
    *,
    parent_id: str | None = None,
    fitness: dict[str, float] | None = None,
) -> Persona:
    rules: dict[str, object] = {"fitness": dict(fitness or {})}
    if parent_id is not None:
        rules["parent_id"] = parent_id
    return Persona(
        id=persona_id,
        name=persona_id.title(),
        profile={"quality": 0.5},
        weights={"quality": 1.0},
        rules=rules,
        version="0.2.0",
        created_at=created_at,
    )


def _store(*personas: Persona) -> JanusStore:
    store = JanusStore(":memory:")
    for persona in personas:
        store.insert_persona(persona)
    return store


def _three_generations() -> tuple[JanusStore, dict[str, Persona]]:
    root = _persona("root", T0, fitness={"calibration": 0.21, "drawdown": 0.11})
    middle = _persona(
        "middle",
        T1,
        parent_id="root",
        fitness={"calibration": 0.17, "drawdown": 0.08},
    )
    leaf = _persona(
        "leaf",
        T2,
        parent_id="middle",
        fitness={"calibration": 0.12, "drawdown": 0.05},
    )
    return _store(root, middle, leaf), {"root": root, "middle": middle, "leaf": leaf}


def test_lineage_metadata_round_trips_through_the_store() -> None:
    store = _store()

    store.insert_persona(_persona("root", T0, fitness={"calibration": 0.2}))
    store.insert_persona(_persona("leaf", T2, parent_id="root"))
    loaded = store.get_persona("leaf")

    assert loaded is not None
    assert loaded.rules["parent_id"] == "root"
    assert [item.persona_id for item in lineage(store, "leaf")] == ["root", "leaf"]
    assert store.get_persona("missing") is None


def test_lineage_returns_root_to_leaf() -> None:
    store, _ = _three_generations()

    chain = lineage(store, "leaf")

    assert [generation.persona_id for generation in chain] == ["root", "middle", "leaf"]
    assert [generation.parent_id for generation in chain] == [None, "root", "middle"]
    assert [generation.created_at for generation in chain] == [T0, T1, T2]
    assert chain[-1].fitness["calibration"] == pytest.approx(0.12)


def test_lineage_of_a_root_is_one_generation() -> None:
    store, _ = _three_generations()

    chain = lineage(store, "root")

    assert [generation.persona_id for generation in chain] == ["root"]
    assert chain[0].parent_id is None


def test_lineage_cycle_names_the_closed_loop() -> None:
    store = _store(
        _persona("a", T0, parent_id="b"),
        _persona("b", T1, parent_id="a"),
    )

    with pytest.raises(LineageCycleError) as raised:
        lineage(store, "a")

    message = str(raised.value)
    assert "a -> b -> a" in message


def test_dangling_parent_is_a_gap_not_a_root() -> None:
    store = _store(_persona("leaf", T1, parent_id="ghost-version"))

    with pytest.raises(LineageGapError) as raised:
        lineage(store, "leaf")

    assert "ghost-version" in str(raised.value)


def test_unknown_persona_is_a_gap() -> None:
    store, _ = _three_generations()

    with pytest.raises(LineageGapError) as raised:
        lineage(store, "never-saved")

    assert "never-saved" in str(raised.value)


def test_lineage_honours_as_of() -> None:
    store, _ = _three_generations()

    assert [item.persona_id for item in lineage(store, "middle", as_of=T1)] == [
        "root",
        "middle",
    ]
    with pytest.raises(LineageGapError):
        lineage(store, "leaf", as_of=T1)


def test_lineage_rejects_naive_as_of() -> None:
    store, _ = _three_generations()

    with pytest.raises(ValueError, match="as_of must be timezone-aware"):
        lineage(store, "leaf", as_of=datetime(2026, 2, 1))


def test_compare_reports_every_requested_generation() -> None:
    store, _ = _three_generations()

    report = compare_generations(store, ["leaf", "root", "middle"], metric="calibration")

    assert len(report.rows) == 3
    assert len(report.rows) == len(["leaf", "root", "middle"])
    assert [row.persona_id for row in report.rows] == ["root", "middle", "leaf"]
    assert [row.value for row in report.rows] == pytest.approx([0.21, 0.17, 0.12])
    assert report.skipped == ()


def test_compare_has_no_best_or_top_filter() -> None:
    names = set(inspect.signature(compare_generations).parameters)

    assert not {name for name in names if "best" in name.lower() or "top" in name.lower()}
    assert "limit" not in names


def test_compare_drawdown_reuses_tournament_max_drawdown() -> None:
    returns = [0.02, -0.05, 0.01, -0.03, 0.04]
    drawdown = max_drawdown(returns)
    store = _store(
        _persona("root", T0, fitness={"drawdown": drawdown, "calibration": 0.2}),
        _persona(
            "leaf",
            T1,
            parent_id="root",
            fitness={"drawdown": drawdown, "calibration": 0.1},
        ),
    )

    report = compare_generations(store, ["root", "leaf"], metric="drawdown")

    for row in report.rows:
        assert row.value == pytest.approx(max_drawdown(returns), abs=1e-12)


def test_fitness_from_returns_reuses_max_drawdown() -> None:
    returns = [0.01, -0.02, -0.01, 0.03]
    drawdown = max_drawdown(returns)

    fitness = fitness_from_returns(returns, calibration=0.09)

    assert fitness["drawdown"] == pytest.approx(drawdown, abs=1e-12)
    assert fitness["calibration"] == pytest.approx(0.09)
    assert "fitness" not in fitness


def test_compare_is_byte_identical_across_calls() -> None:
    store, _ = _three_generations()

    first = compare_generations(store, ["leaf", "middle", "root"], metric="drawdown")
    second = compare_generations(store, ["leaf", "middle", "root"], metric="drawdown")

    assert json.dumps(first.to_dict(), sort_keys=True) == json.dumps(
        second.to_dict(), sort_keys=True
    )


def test_compare_sorts_ties_by_persona_id() -> None:
    store = _store(
        _persona("zeta", T0, fitness={"calibration": 0.3}),
        _persona("alpha", T0, fitness={"calibration": 0.1}),
    )

    report = compare_generations(store, ["zeta", "alpha"], metric="calibration")

    assert [row.persona_id for row in report.rows] == ["alpha", "zeta"]


def test_compare_rejects_unknown_metric() -> None:
    store, _ = _three_generations()

    with pytest.raises(ValueError) as raised:
        compare_generations(store, ["root"], metric="sharpe")

    assert "sharpe" in str(raised.value)


def test_compare_rejects_empty_persona_ids() -> None:
    store, _ = _three_generations()

    with pytest.raises(ValueError, match="at least one persona_id"):
        compare_generations(store, [], metric="calibration")


def test_compare_rejects_duplicate_persona_ids() -> None:
    store, _ = _three_generations()

    with pytest.raises(ValueError, match="duplicate"):
        compare_generations(store, ["root", "root"], metric="calibration")


def test_compare_keeps_rows_when_a_metric_is_missing() -> None:
    store = _store(_persona("root", T0, fitness={"calibration": 0.2}))

    report = compare_generations(store, ["root"], metric="drawdown")

    assert len(report.rows) == 1
    assert report.rows[0].value is None
    assert len(report.skipped) == 1
    assert report.skipped[0].persona_id == "root"
    assert "drawdown" in report.skipped[0].reason


def test_generation_requires_created_at() -> None:
    with pytest.raises(ValueError, match="created_at"):
        Generation(persona_id="p", parent_id=None, created_at=None, fitness={})  # type: ignore[arg-type]


def test_generation_requires_aware_created_at() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        Generation(
            persona_id="p",
            parent_id=None,
            created_at=datetime(2026, 1, 1),
            fitness={},
        )


def test_generation_rejects_empty_ids() -> None:
    with pytest.raises(ValueError, match="persona_id"):
        Generation(persona_id="", parent_id=None, created_at=T0, fitness={})

    with pytest.raises(ValueError, match="parent_id"):
        Generation(persona_id="p", parent_id="", created_at=T0, fitness={})


def test_generation_rejects_bad_fitness() -> None:
    with pytest.raises(ValueError, match="fitness"):
        Generation(
            persona_id="p",
            parent_id=None,
            created_at=T0,
            fitness={"drawdown": "not-a-number"},  # type: ignore[dict-item]
        )


def test_lineage_rejects_malformed_rule_parent_id() -> None:
    store = _store(
        Persona(
            id="leaf",
            name="Leaf",
            profile={},
            weights={},
            rules={"parent_id": ""},
            created_at=T0,
        )
    )

    with pytest.raises(ValueError, match="parent_id"):
        lineage(store, "leaf")


def test_lineage_rejects_empty_persona_id() -> None:
    store, _ = _three_generations()

    with pytest.raises(ValueError, match="persona_id"):
        lineage(store, "")


def test_digest_shape() -> None:
    persona = _persona("root", T0, fitness={"calibration": 0.21, "drawdown": 0.11})

    canonical = canonical_persona_json(persona)
    digest = persona_digest(persona)

    assert digest == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert len(digest) == 64 and digest == digest.lower()
    assert all(char in "0123456789abcdef" for char in digest)
    assert canonical == json.dumps(
        json.loads(canonical),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    assert ": " not in canonical and ", " not in canonical


def test_digest_order_independent() -> None:
    first = Persona(
        id="p",
        name="P",
        profile={"quality": 0.5, "value": 0.2},
        weights={"quality": 1.0, "value": 2.0},
        rules={"fitness": {"calibration": 0.2, "drawdown": 0.1}, "tags": ["b", "a"]},
        version="0.2.0",
        created_at=T0,
    )
    second = Persona(
        name="P",
        id="p",
        profile={"value": 0.2, "quality": 0.5},
        weights={"value": 2.0, "quality": 1.0},
        rules={"tags": ["b", "a"], "fitness": {"drawdown": 0.1, "calibration": 0.2}},
        created_at=T0,
        version="0.2.0",
    )

    assert canonical_persona_json(first) == canonical_persona_json(second)
    assert persona_digest(first) == persona_digest(second)


def test_digest_keeps_list_order() -> None:
    base = _persona("root", T0, fitness={"calibration": 0.21})
    reordered = base.model_copy(update={"rules": {**base.rules, "tags": ["a", "b"]}})
    flipped = base.model_copy(update={"rules": {**base.rules, "tags": ["b", "a"]}})

    assert persona_digest(reordered) != persona_digest(flipped)


def test_digest_sensitive() -> None:
    base = _persona("root", T0, fitness={"calibration": 0.21})
    digest = persona_digest(base)

    for changed in (
        base.model_copy(update={"id": "other"}),
        base.model_copy(update={"name": "Other"}),
        base.model_copy(update={"weights": {"quality": 2.0}}),
        base.model_copy(update={"created_at": T1}),
        base.model_copy(update={"rules": {"fitness": {"calibration": 0.22}}}),
    ):
        assert persona_digest(changed) != digest


def test_digest_golden() -> None:
    persona = _persona("root", T0, fitness={"calibration": 0.21, "drawdown": 0.11})

    assert persona_digest(persona) == "f2aac2aa8ca9348a856d6d05a273124137b686cf3f076e33d349fd1db4e965ff"


def test_digest_names_a_missing_required_field() -> None:
    partial = Persona.model_construct(
        id="p",
        profile={"quality": 0.5},
        weights={"quality": 1.0},
        rules={},
        version="0.1.0",
        created_at=T0,
    )

    with pytest.raises(ValueError, match="name"):
        canonical_persona_json(partial)
    with pytest.raises(ValueError, match="name"):
        persona_digest(partial)
