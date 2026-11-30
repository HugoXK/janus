"""Contract tests for the hierarchical pooling card (#126 / JAN-118).

The fixture is the contract: every number below is pinned by the issue, so a
refactor that changes a prior, the standardization or the CI constant fails here
instead of in a reader's head.
"""

from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast import hierarchical

runner = CliRunner()
FIXTURE = Path(__file__).parent / "fixtures" / "hier126.json"
AS_OF = "2025-04-28T00:00:00Z"
FEATURES = {"rsi_14": 60.0, "trend": 0.03, "breadth": 0.58}
PROBES = {
    "rows": [
        {"entity": "T00", "sector": "tech", "regime": "risk-on", "features": FEATURES},
        {"entity": "T07", "sector": "healthcare", "regime": "risk-on", "features": FEATURES},
        {"entity": "ZZZ", "sector": "tech", "regime": "risk-on", "features": FEATURES},
    ]
}


def _write(path: Path, payload) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _fit(
    tmp_path: Path,
    extra: list[str] | None = None,
    dataset: str | None = None,
    out: str | None = None,
) -> Path:
    target = Path(out) if out else tmp_path / "model.json"
    args = [
        "forecast",
        "hierarchical",
        "fit",
        "--dataset",
        dataset or str(FIXTURE),
        "--as-of",
        AS_OF,
        "--out",
        str(target),
    ]
    result = runner.invoke(app, args + (extra or []))
    assert result.exit_code == 0, result.output
    return target


def _predict(tmp_path: Path, model: Path) -> list[dict]:
    probes = tmp_path / "probes.json"
    probes.write_text(json.dumps(PROBES), encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "predict",
            "--model",
            str(model),
            "--input",
            str(probes),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_fixture_is_the_contract() -> None:
    raw = FIXTURE.read_bytes()
    assert len(raw) == 4983
    assert hashlib.sha256(raw).hexdigest() == (
        "b46fafd8892ef76b602991cba8172046e0db8a329a199749e11005072b3e6efe"
    )


def test_fit_reports_counts_levels_and_card(tmp_path: Path) -> None:
    out = tmp_path / "model.json"
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "fit",
            "--dataset",
            str(FIXTURE),
            "--as-of",
            AS_OF,
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    text = result.output.strip()
    assert text.startswith("n_training=59 entities=8 digest=")
    assert len(text.rsplit("digest=", 1)[1]) == 16

    artifact = json.loads(out.read_text(encoding="utf-8"))
    assert artifact["version"] == 1
    assert artifact["card"]["tau"] == 1.0
    assert artifact["card"]["training_samples"] == 59
    assert artifact["card"]["global_precision"] == pytest.approx(1e-4)
    assert artifact["card"]["levels"] == {"entity": 8, "sector": 3, "regime": 3}
    assert artifact["card"]["limitations"]
    assert artifact["levels"]["entity"] == [
        "T00",
        "T01",
        "T02",
        "T03",
        "T04",
        "T05",
        "T06",
        "T07",
    ]
    assert artifact["levels"]["sector"] == ["energy", "healthcare", "tech"]
    assert artifact["levels"]["regime"] == ["high-vol", "range", "risk-on"]


def test_pinned_posteriors(tmp_path: Path) -> None:
    model = _fit(tmp_path)
    probes = tmp_path / "probes.json"
    probes.write_text(json.dumps(PROBES), encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "predict",
            "--model",
            str(model),
            "--input",
            str(probes),
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines() == [
        "T00 tech risk-on p=0.899000 ci90=[0.655873,0.976509] sd=0.936991 seen=yes",
        "T07 healthcare risk-on p=0.763849 ci90=[0.253397,0.968580] sd=1.370626 seen=yes",
        "ZZZ tech risk-on p=0.873291 ci90=[0.594807,0.970023] sd=0.940205 seen=no",
    ]

    pinned = {
        "T00": (0.899000, 0.655873, 0.976509, 0.936991),
        "T07": (0.763849, 0.253397, 0.968580, 1.370626),
        "ZZZ": (0.873291, 0.594807, 0.970023, 0.940205),
    }
    for row in _predict(tmp_path, model):
        probability, low, high, sd = pinned[row["entity"]]
        assert row["p_up"] == pytest.approx(probability, abs=1e-6)
        assert row["ci90"][0] == pytest.approx(low, abs=1e-6)
        assert row["ci90"][1] == pytest.approx(high, abs=1e-6)
        assert row["sd"] == pytest.approx(sd, abs=1e-6)


def test_thin_group_interval_is_visibly_wider(tmp_path: Path) -> None:
    """T00 has 15 settled rows and T07 has 1, at the same regime risk-on.

    The width gap is dominated by the offset variance that the one-row entity
    cannot pin down -- exactly the behaviour partial pooling exists to show, so
    the assertion is on the ratio rather than on the two numbers.
    """

    rows = {row["entity"]: row for row in _predict(tmp_path, _fit(tmp_path))}
    thin = rows["T07"]["ci90"]
    thick = rows["T00"]["ci90"]
    assert (thin[1] - thin[0]) == pytest.approx(0.715183, abs=1e-6)
    assert (thick[1] - thick[0]) == pytest.approx(0.320637, abs=1e-6)
    assert (thin[1] - thin[0]) >= 2 * (thick[1] - thick[0])


def test_pooling_collapses_on_demand(tmp_path: Path) -> None:
    pooled = {row["entity"]: row for row in _predict(tmp_path, _fit(tmp_path))}
    assert pooled["T00"]["p_up"] - pooled["T07"]["p_up"] == pytest.approx(0.135151, abs=1e-6)

    flat = {
        row["entity"]: row
        for row in _predict(tmp_path, _fit(tmp_path, ["--tau", "0"]))
    }
    assert flat["T00"]["p_up"] == pytest.approx(0.888280, abs=1e-6)
    assert abs(flat["T00"]["p_up"] - flat["T07"]["p_up"]) < 1e-9


def test_as_of_is_a_hard_cut(tmp_path: Path) -> None:
    dataset = json.loads(FIXTURE.read_text(encoding="utf-8"))
    baseline = _predict(tmp_path, _fit(tmp_path))

    future = dict(dataset)
    future["rows"] = dataset["rows"] + [
        ["2025-04-27", "T00", "tech", "risk-on", 60.0, 0.03, 0.58, 0]
    ]
    future_path = tmp_path / "future.json"
    future_path.write_text(json.dumps(future), encoding="utf-8")
    result = _fit(tmp_path, dataset=str(future_path))
    artifact = json.loads(result.read_text(encoding="utf-8"))
    assert artifact["card"]["training_samples"] == 59
    for before, after in zip(baseline, _predict(tmp_path, result), strict=True):
        assert after["p_up"] == pytest.approx(before["p_up"], abs=1e-12)
        assert after["sd"] == pytest.approx(before["sd"], abs=1e-12)
        assert after["ci90"][0] == pytest.approx(before["ci90"][0], abs=1e-12)
        assert after["ci90"][1] == pytest.approx(before["ci90"][1], abs=1e-12)

    # The same row dated 2025-03-27 resolves 2025-04-26, before the fit date, so
    # it must move the estimate: the test cannot pass by ignoring the row.
    settled = dict(dataset)
    settled["rows"] = dataset["rows"] + [
        ["2025-03-27", "T00", "tech", "risk-on", 60.0, 0.03, 0.58, 0]
    ]
    settled_path = tmp_path / "settled.json"
    settled_path.write_text(json.dumps(settled), encoding="utf-8")
    moved = _predict(tmp_path, _fit(tmp_path, dataset=str(settled_path)))
    assert any(
        abs(after["p_up"] - before["p_up"]) > 1e-6
        for before, after in zip(baseline, moved, strict=True)
    )


def test_fit_is_deterministic(tmp_path: Path) -> None:
    first = _fit(tmp_path, out=str(tmp_path / "first.json"))
    second = _fit(tmp_path, out=str(tmp_path / "second.json"))
    assert first.read_bytes() == second.read_bytes()

    dataset = json.loads(FIXTURE.read_text(encoding="utf-8"))
    shuffled = list(dataset["rows"])
    random.Random(118).shuffle(shuffled)
    shuffled_path = tmp_path / "shuffled.json"
    shuffled_path.write_text(
        json.dumps({"version": 1, "rows": shuffled}),
        encoding="utf-8",
    )
    shuffled_model = _fit(
        tmp_path,
        dataset=str(shuffled_path),
        out=str(tmp_path / "shuffled-model.json"),
    )
    assert json.loads(shuffled_model.read_text())["digest"] == json.loads(
        first.read_text()
    )["digest"]

    for before, after in zip(
        _predict(tmp_path, first), _predict(tmp_path, shuffled_model), strict=True
    ):
        assert after["p_up"] == pytest.approx(before["p_up"], abs=1e-9)


def test_walk_forward_replay(tmp_path: Path) -> None:
    probes = tmp_path / "probes.json"
    probes.write_text(json.dumps(PROBES), encoding="utf-8")
    dates = tmp_path / "dates.json"
    dates.write_text(
        json.dumps(["2025-03-03T00:00:00Z", "2025-04-28T00:00:00Z"]),
        encoding="utf-8",
    )
    out = tmp_path / "replay.jsonl"
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "walk-forward",
            "--dataset",
            str(FIXTURE),
            "--probes",
            str(probes),
            "--dates",
            str(dates),
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 6
    assert [(line["as_of"], line["entity"]) for line in lines] == [
        ("2025-03-03T00:00:00Z", "T00"),
        ("2025-03-03T00:00:00Z", "T07"),
        ("2025-03-03T00:00:00Z", "ZZZ"),
        ("2025-04-28T00:00:00Z", "T00"),
        ("2025-04-28T00:00:00Z", "T07"),
        ("2025-04-28T00:00:00Z", "ZZZ"),
    ]
    early = lines[0]
    assert early["p_up"] == pytest.approx(0.993925, abs=1e-6)
    assert early["n_training"] == 19
    assert lines[3]["p_up"] == pytest.approx(0.899000, abs=1e-6)
    assert lines[3]["n_training"] == 59

    rows = hierarchical.load_dataset(FIXTURE)
    probe_rows = hierarchical.load_probes(probes)
    standalone = []
    for stamp in ("2025-03-03T00:00:00Z", "2025-04-28T00:00:00Z"):
        moment = datetime.fromisoformat(stamp)
        assert moment.tzinfo is not None
        model = hierarchical.fit(rows, moment)
        standalone.extend(hierarchical.predict(model, probe_rows))
    for line, direct in zip(lines, standalone, strict=True):
        assert line["p_up"] == pytest.approx(direct["p_up"], abs=1e-12)
        assert line["sd"] == pytest.approx(direct["sd"], abs=1e-12)


def test_missing_probe_feature_names_the_field_and_row(tmp_path: Path) -> None:
    model = _fit(tmp_path)
    probes = tmp_path / "probes.json"
    probes.write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "entity": "T00",
                        "sector": "tech",
                        "regime": "risk-on",
                        "features": {"rsi_14": 60.0, "breadth": 0.58},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "predict",
            "--model",
            str(model),
            "--input",
            str(probes),
        ],
    )
    assert result.exit_code == 3
    assert "hierarchical: missing feature trend in row 1" in result.output


def test_fewer_than_two_settled_rows_is_exit_3(tmp_path: Path) -> None:
    out = tmp_path / "model.json"
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "fit",
            "--dataset",
            str(FIXTURE),
            "--as-of",
            "2025-01-07T00:00:00Z",
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 3
    assert "hierarchical: fewer than 2 settled rows at as_of 2025-01-07T00:00:00Z" in (
        result.output
    )


def test_constant_feature_is_exit_3(tmp_path: Path) -> None:
    dataset = tmp_path / "constant.json"
    dataset.write_text(
        json.dumps(
            {
                "version": 1,
                "rows": [
                    ["2025-01-01", "A", "tech", "range", 50.0, 0.01, 0.5, 1],
                    ["2025-01-02", "A", "tech", "range", 50.0, 0.02, 0.6, 0],
                ],
            }
        ),
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "fit",
            "--dataset",
            str(dataset),
            "--as-of",
            "2025-03-01T00:00:00Z",
            "--out",
            str(tmp_path / "model.json"),
        ],
    )
    assert result.exit_code == 3
    assert "hierarchical: constant feature rsi_14 in the fit window" in result.output


def test_usage_errors_are_exit_2(tmp_path: Path) -> None:
    future = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "fit",
            "--dataset",
            str(FIXTURE),
            "--as-of",
            "2099-01-01T00:00:00Z",
            "--out",
            str(tmp_path / "model.json"),
        ],
    )
    assert future.exit_code == 2
    assert "hierarchical: as_of 2099-01-01T00:00:00Z is in the future" in future.output

    negative = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "fit",
            "--dataset",
            str(FIXTURE),
            "--as-of",
            AS_OF,
            "--tau",
            "-1",
            "--out",
            str(tmp_path / "model.json"),
        ],
    )
    assert negative.exit_code == 2
    assert "hierarchical: --tau must be a finite non-negative number" in negative.output

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    malformed = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "fit",
            "--dataset",
            str(broken),
            "--as-of",
            AS_OF,
            "--out",
            str(tmp_path / "model.json"),
        ],
    )
    assert malformed.exit_code == 2
    assert "hierarchical: malformed JSON" in malformed.output

    artifact = json.loads(_fit(tmp_path).read_text(encoding="utf-8"))
    artifact["version"] = 2
    versioned = tmp_path / "version2.json"
    versioned.write_text(json.dumps(artifact), encoding="utf-8")
    probes = tmp_path / "probes.json"
    probes.write_text(json.dumps(PROBES), encoding="utf-8")
    unknown = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "predict",
            "--model",
            str(versioned),
            "--input",
            str(probes),
        ],
    )
    assert unknown.exit_code == 2
    assert "hierarchical: unknown artifact version 2, expected 1" in unknown.output


def test_tampered_artifact_is_rejected(tmp_path: Path) -> None:
    model = _fit(tmp_path)
    artifact = json.loads(model.read_text(encoding="utf-8"))
    artifact["theta"][0] = artifact["theta"][0] + 1.0
    model.write_text(json.dumps(artifact), encoding="utf-8")
    probes = tmp_path / "probes.json"
    probes.write_text(json.dumps(PROBES), encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "predict",
            "--model",
            str(model),
            "--input",
            str(probes),
        ],
    )
    assert result.exit_code == 3
    assert "hierarchical: artifact digest mismatch" in result.output


def test_non_finite_hessian_is_exit_4(tmp_path: Path, monkeypatch) -> None:
    real_design = hierarchical._design

    def poisoned(*args, **kwargs):
        matrix = real_design(*args, **kwargs)
        matrix[:] = np.nan
        return matrix

    monkeypatch.setattr(hierarchical, "_design", poisoned)
    result = runner.invoke(
        app,
        [
            "forecast",
            "hierarchical",
            "fit",
            "--dataset",
            str(FIXTURE),
            "--as-of",
            AS_OF,
            "--out",
            str(tmp_path / "model.json"),
        ],
    )
    assert result.exit_code == 4
    assert "hierarchical: non-finite Hessian" in result.output
    assert not (tmp_path / "model.json").exists()
