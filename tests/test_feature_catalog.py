"""Feature catalog tests (#125): as-of visibility, deprecation, SLO, determinism.

The catalog is metadata over ``feature_value``: description, owner, lineage,
freshness SLO and deprecation. Every refusal below is a named exception, because
"missing" and "deprecated" and "stale" are different answers and an empty value
would hide which one happened.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.feature_catalog import (
    CatalogConflict,
    CatalogDigestMismatch,
    CatalogInputError,
    DeprecatedFeature,
    FeatureCatalog,
    StaleFeature,
    UnknownFeature,
    UnknownVersion,
)
from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.memory.migrations import LATEST_VERSION
from janus.memory.store import JanusStore

FIXTURE = Path(__file__).parent / "fixtures" / "feature_catalog" / "catalog.json"
AS_OF = datetime(2026, 2, 24, tzinfo=timezone.utc)
runner = CliRunner()

SOURCE = {"source": "tiingo:prices", "as_of": "2026-02-20T00:00:00+00:00"}


def _store(tmp_path: Path) -> JanusStore:
    return JanusStore(str(tmp_path / "janus.db"))


def _catalog(tmp_path: Path) -> FeatureCatalog:
    return FeatureCatalog(_store(tmp_path))


def _record(catalog: FeatureCatalog, name: str = "momentum", **overrides: object) -> str:
    kwargs: dict[str, object] = {
        "description": "12-1 momentum",
        "owner": "quant-research",
        "lineage": [dict(SOURCE)],
        "freshness_slo_seconds": 86400,
        "recorded_at": AS_OF - timedelta(days=10),
    }
    kwargs.update(overrides)
    return catalog.record(name, "v1", **kwargs)  # type: ignore[arg-type]


def _materialize(
    store: JanusStore,
    *,
    name: str,
    computed_at: datetime,
    as_of: datetime | None = None,
    version: str = "v1",
) -> None:
    """Materialize a value and pin ``computed_at`` so age arithmetic is exact.

    ``computations`` stamp the wall clock at write time; the catalog's SLO is a
    statement about that stamp, so the test sets it instead of sleeping. The
    value's own ``as_of`` is the materialisation clock unless ``as_of`` is given
    separately, which is how a test builds "present at this clock, computed
    later" -- the shape the read clock has to hide.
    """

    FeatureStore(store).materialize(
        "ACME",
        as_of or computed_at,
        {name: 0.5, "feature_version": version},
        version=version,
    )
    with store.locked():
        with store.connection:
            store.connection.execute(
                "UPDATE feature_value SET computed_at = ? WHERE name = ? AND version = ?",
                (computed_at.isoformat(), name, version),
            )


def test_the_fixture_matches_the_fixture_shape() -> None:
    # The fixture is the shared object the failure-state tests read; a typo in a
    # key would otherwise surface as a KeyError deep inside a probe.
    payload = json.loads(FIXTURE.read_text())
    assert payload["as_of"] == AS_OF.isoformat()
    names = {(entry["name"], entry["version"]) for entry in payload["entries"]}
    assert names == {("momentum", "v1"), ("momentum", "v2"), ("value_ratio", "v1"), ("growth_carry", "v1")}


def test_feature_catalog_migration_has_the_documented_columns() -> None:
    # 20 introduced this table; later migrations are additive and the whole
    # series is pinned by tests/test_migrations.py.
    assert LATEST_VERSION >= 20
    store = JanusStore(":memory:")
    columns = [row["name"] for row in store.connection.execute("PRAGMA table_info(feature_catalog)")]
    assert columns == [
        "name",
        "version",
        "description",
        "owner",
        "lineage",
        "freshness_slo_s",
        "deprecated_at",
        "recorded_at",
        "record_digest",
    ]


def test_record_is_idempotent_and_a_silent_edit_is_a_conflict(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    first = _record(catalog)
    second = _record(catalog)
    assert first == second
    rows = catalog.store.connection.execute("SELECT COUNT(*) FROM feature_catalog").fetchone()[0]
    assert rows == 1

    with pytest.raises(CatalogConflict, match="description") as conflict:
        _record(catalog, description="12-1 momentum, revised")
    assert conflict.value.changed_fields == ["description"]
    assert conflict.value.existing_digest == first
    assert conflict.value.incoming_digest != first
    # A stale fingerprint is refused rather than applied to a row it never saw.
    with pytest.raises(CatalogDigestMismatch, match="expect_digest"):
        _record(catalog, description="12-1 momentum, revised", expect_digest="0" * 64)

    revised = _record(
        catalog,
        description="12-1 momentum, revised",
        expect_digest=first,
        recorded_at=AS_OF - timedelta(days=1),
    )
    assert revised != first
    entry = catalog.show("momentum", AS_OF)
    assert entry["description"] == "12-1 momentum, revised"
    assert entry["recorded_at"] == (AS_OF - timedelta(days=1)).isoformat()


def test_recorded_at_cannot_move_backwards(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    late = AS_OF - timedelta(days=10)
    digest = _record(catalog, recorded_at=late)

    # The row is invisible before it was registered ...
    assert catalog.catalog(AS_OF - timedelta(days=20))["entries"] == []
    assert catalog.catalog(AS_OF - timedelta(days=20))["hidden"] == 1

    # ... and no revision may rewrite that registration into the past.
    with pytest.raises(CatalogInputError, match="cannot move backwards"):
        _record(
            catalog,
            description="revised",
            recorded_at=AS_OF - timedelta(days=40),
            expect_digest=digest,
        )
    assert catalog.catalog(AS_OF - timedelta(days=20))["entries"] == []


def test_deprecation_stamp_is_final(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    registered = _record(catalog, recorded_at=AS_OF - timedelta(days=30))
    deprecated = _record(
        catalog,
        deprecated_at=AS_OF - timedelta(days=10),
        expect_digest=registered,
        recorded_at=AS_OF - timedelta(days=20),
    )
    probe = AS_OF - timedelta(days=7)

    with pytest.raises(DeprecatedFeature):
        catalog.show("momentum", probe)

    # Moving the retirement later would resurrect the feature in between.
    with pytest.raises(CatalogInputError, match="stamp is final"):
        _record(
            catalog,
            deprecated_at=AS_OF - timedelta(days=5),
            expect_digest=deprecated,
            recorded_at=AS_OF - timedelta(days=6),
        )
    # The earlier view is still retired, so the refused move changed nothing.
    with pytest.raises(DeprecatedFeature):
        catalog.show("momentum", probe)


def test_an_unchanged_row_is_a_no_op_whatever_the_stamp(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    first = catalog.record(
        "momentum",
        "v1",
        description="12-1 momentum",
        owner="quant-research",
        lineage=[dict(SOURCE)],
        freshness_slo_seconds=86400,
    )
    # A retry with the default utcnow() must return the stored digest, not
    # conflict on recorded_at, and must not add a row.
    second = catalog.record(
        "momentum",
        "v1",
        description="12-1 momentum",
        owner="quant-research",
        lineage=[dict(SOURCE)],
        freshness_slo_seconds=86400,
    )
    assert first == second
    rows = catalog.store.connection.execute(
        "SELECT COUNT(*) FROM feature_catalog"
    ).fetchone()[0]
    assert rows == 1


def test_a_padded_key_is_stored_trimmed(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    digest = _record(catalog, name="  momentum  ")
    assert catalog.show("momentum", AS_OF)["name"] == "momentum"
    rows = catalog.store.connection.execute(
        "SELECT name FROM feature_catalog"
    ).fetchall()
    assert [row[0] for row in rows] == ["momentum"]
    assert _record(catalog, name="momentum") == digest


def test_a_stamp_that_is_not_a_datetime_is_a_typed_error(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    with pytest.raises(CatalogInputError, match="recorded_at must be a datetime"):
        _record(catalog, recorded_at="2026-01-01")  # type: ignore[arg-type]


def test_a_materialisation_after_the_clock_is_not_aged_in(tmp_path: Path) -> None:
    """A value computed after the read clock is absent, not age zero.

    The read clock is checked before the arithmetic: the older predicate
    (``computed_at <= as_of`` was not applied at all) reported the future row
    and clamped its negative age to zero, claiming freshness at a clock that
    had not reached it yet.
    """

    catalog = _catalog(tmp_path)
    _record(catalog, freshness_slo_seconds=3600)
    _materialize(
        catalog.store,
        name="momentum",
        computed_at=AS_OF + timedelta(seconds=600),
        as_of=AS_OF - timedelta(days=2),
    )

    earlier = catalog.show("momentum", AS_OF - timedelta(days=1))
    assert earlier["last_computed_at"] is None
    assert earlier["age_seconds"] is None
    assert earlier["stale"] is True

    entry = catalog.show("momentum", AS_OF)
    assert entry["last_computed_at"] is None
    assert entry["age_seconds"] is None
    assert entry["stale"] is True


def test_a_row_is_invisible_before_it_was_recorded(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    early = AS_OF - timedelta(days=40)
    _record(catalog, name="momentum", recorded_at=early)
    _record(catalog, name="value_ratio", recorded_at=AS_OF - timedelta(days=1))

    payload = catalog.catalog(early + timedelta(days=1))
    assert [entry["name"] for entry in payload["entries"]] == ["momentum"]
    assert payload["hidden"] == 1


def test_deprecation_takes_effect_at_its_own_timestamp(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    _record(catalog)
    retire = AS_OF - timedelta(days=5)
    _record(catalog, deprecated_at=retire, expect_digest=_digest(catalog))

    before = catalog.catalog(retire - timedelta(seconds=1))
    assert [entry["name"] for entry in before["entries"]] == ["momentum"]
    at = catalog.catalog(retire)
    assert at["entries"] == []
    with pytest.raises(DeprecatedFeature, match="deprecated_at"):
        catalog.show("momentum", retire)


def _digest(catalog: FeatureCatalog) -> str:
    row = catalog.store.connection.execute(
        "SELECT record_digest FROM feature_catalog WHERE name = 'momentum' AND version = 'v1'"
    ).fetchone()
    return row["record_digest"]


def test_a_deprecated_row_cannot_be_revived(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    _record(catalog)
    _record(catalog, deprecated_at=AS_OF - timedelta(days=5), expect_digest=_digest(catalog))
    with pytest.raises(CatalogInputError, match="cannot be revived"):
        _record(
            catalog,
            deprecated_at=None,
            expect_digest=_digest(catalog),
            recorded_at=AS_OF,
        )


def test_editing_a_deprecated_row_keeps_its_read_clock(tmp_path: Path) -> None:
    """An edit that repeats the final deprecation stamp must not hide the row.

    ``catalog()`` needs ``recorded_at <= as_of < deprecated_at``. The documented
    update path passes the current digest and the same ``deprecated_at``, so
    storing the default ``recorded_at=utcnow()`` beside a past deprecation stamp
    made the row visible at no clock at all -- and the two guards then refused
    every way back, leaving direct SQL as the only recovery.
    """

    catalog = _catalog(tmp_path)
    first = _record(catalog)
    retired = AS_OF - timedelta(days=5)
    deprecated = _record(catalog, deprecated_at=retired, expect_digest=first)
    stored = catalog.store.connection.execute(
        "SELECT recorded_at, deprecated_at FROM feature_catalog WHERE name = 'momentum'"
    ).fetchone()

    revised = _record(
        catalog,
        description="12-1 momentum, revised",
        deprecated_at=retired,
        expect_digest=deprecated,
        recorded_at=None,
    )
    assert revised != deprecated

    row = catalog.store.connection.execute(
        "SELECT recorded_at, deprecated_at FROM feature_catalog WHERE name = 'momentum'"
    ).fetchone()
    assert row["recorded_at"] == stored["recorded_at"]
    assert row["deprecated_at"] == stored["deprecated_at"]

    before = catalog.catalog(retired - timedelta(seconds=1))
    assert [entry["name"] for entry in before["entries"]] == ["momentum"]
    assert before["entries"][0]["description"] == "12-1 momentum, revised"


def test_an_explicit_recorded_at_cannot_cross_the_deprecation_stamp(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path)
    _record(catalog)
    retired = AS_OF - timedelta(days=5)
    _record(catalog, deprecated_at=retired, expect_digest=_digest(catalog))

    with pytest.raises(CatalogInputError, match="not before its deprecation stamp"):
        _record(
            catalog,
            description="12-1 momentum, revised",
            recorded_at=retired + timedelta(days=1),
            deprecated_at=retired,
            expect_digest=_digest(catalog),
        )


def test_a_row_cannot_be_deprecated_before_it_is_recorded(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    with pytest.raises(CatalogInputError, match="cannot be deprecated at"):
        _record(catalog, recorded_at=AS_OF, deprecated_at=AS_OF - timedelta(days=1))
    with pytest.raises(CatalogInputError, match="cannot be deprecated at"):
        _record(catalog, recorded_at=AS_OF, deprecated_at=AS_OF)


def test_an_update_cannot_cross_the_two_clocks_either(tmp_path: Path) -> None:
    """The update path is where the hole was: an existing row, a new stamp.

    Deprecating an already recorded row at a stamp *before* its stored
    ``recorded_at`` crosses the pair on write. The default ``recorded_at`` keeps
    the stored clock (that is the documented edit path), so the substituted
    clock has to be re-checked -- otherwise the row is visible at no clock and
    neither B1 nor B2 can repair it.
    """

    catalog = _catalog(tmp_path)  # recorded_at = AS_OF - 10d
    _record(catalog)
    with pytest.raises(CatalogInputError, match="cannot be deprecated at"):
        _record(
            catalog,
            deprecated_at=AS_OF - timedelta(days=20),
            expect_digest=_digest(catalog),
            recorded_at=None,
        )

    row = catalog.store.connection.execute(
        "SELECT recorded_at, deprecated_at FROM feature_catalog WHERE name = 'momentum'"
    ).fetchone()
    assert row["deprecated_at"] is None
    assert [entry["name"] for entry in catalog.catalog(AS_OF)["entries"]] == ["momentum"]


def test_the_catalog_is_deterministic_and_ordered(tmp_path: Path) -> None:
    first = _catalog(tmp_path)
    _record(first, name="value_ratio", recorded_at=AS_OF - timedelta(days=20))
    _record(first, name="momentum", recorded_at=AS_OF - timedelta(days=10))
    one = first.catalog(AS_OF)
    two = first.catalog(AS_OF)
    assert json.dumps(one, sort_keys=True) == json.dumps(two, sort_keys=True)
    assert one["catalog_hash"] == two["catalog_hash"]
    assert [entry["name"] for entry in one["entries"]] == ["momentum", "value_ratio"]

    reverse = FeatureCatalog(JanusStore(str(tmp_path / "reverse.db")))
    _record(reverse, name="momentum", recorded_at=AS_OF - timedelta(days=10))
    _record(reverse, name="value_ratio", recorded_at=AS_OF - timedelta(days=20))
    assert reverse.catalog(AS_OF)["catalog_hash"] == one["catalog_hash"]


def test_freshness_slo_marks_a_stale_feature_and_refuses_on_request(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    _record(catalog)
    _materialize(catalog.store, name="momentum", computed_at=AS_OF - timedelta(seconds=7200))

    entry = catalog.show("momentum", AS_OF)
    assert entry["age_seconds"] == 7200
    assert entry["freshness_slo_seconds"] == 86400
    # Inside the SLO: reported as fresh, and --require-fresh is satisfied.
    assert entry["stale"] is False
    assert catalog.show("momentum", AS_OF, require_fresh=True)["age_seconds"] == 7200

    # A tighter SLO over the same age is a refusal, and the message carries the
    # three numbers a caller needs to decide whether that is a bug or a gap.
    _record(
        catalog,
        freshness_slo_seconds=3600,
        expect_digest=_digest(catalog),
        recorded_at=AS_OF - timedelta(days=1),
    )
    assert catalog.show("momentum", AS_OF)["stale"] is True
    with pytest.raises(StaleFeature, match="age_seconds=7200 slo_seconds=3600"):
        catalog.show("momentum", AS_OF, require_fresh=True)

    # Never materialized: stale with no age to report.
    _record(catalog, name="value_ratio")
    never = catalog.show("value_ratio", AS_OF)
    assert never["stale"] is True
    assert never["age_seconds"] is None
    assert never["last_computed_at"] is None
    with pytest.raises(StaleFeature, match="age_seconds=None"):
        catalog.show("value_ratio", AS_OF, require_fresh=True)


def test_unknown_name_and_unknown_version_are_different_answers(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    _record(catalog)
    with pytest.raises(UnknownFeature, match="no catalog entry"):
        catalog.show("nope", AS_OF)
    with pytest.raises(UnknownVersion, match="versions_known=\\['v1'\\]"):
        catalog.show("momentum", AS_OF, version="v9")


def test_input_validation_names_the_field(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    naive = datetime(2026, 2, 24)
    with pytest.raises(CatalogInputError, match="timezone-aware"):
        catalog.catalog(naive)
    with pytest.raises(CatalogInputError, match="description"):
        _record(catalog, description="   ")
    with pytest.raises(CatalogInputError, match="owner"):
        _record(catalog, owner="")
    with pytest.raises(CatalogInputError, match="lineage"):
        _record(catalog, lineage=[])
    with pytest.raises(CatalogInputError, match="freshness_slo_seconds"):
        _record(catalog, freshness_slo_seconds=0)
    with pytest.raises(CatalogInputError, match="freshness_slo_seconds"):
        _record(catalog, freshness_slo_seconds=True)
    with pytest.raises(CatalogInputError, match="deprecated_at"):
        _record(catalog, deprecated_at=datetime(2026, 2, 1))


def test_the_fixture_drives_every_failure_state(tmp_path: Path) -> None:
    payload = json.loads(FIXTURE.read_text())
    as_of = datetime.fromisoformat(payload["as_of"])
    catalog = _catalog(tmp_path)
    store = catalog.store
    for entry in payload["entries"]:
        catalog.record(
            entry["name"],
            entry["version"],
            description=entry["description"],
            owner=entry["owner"],
            lineage=entry["lineage"],
            freshness_slo_seconds=entry["freshness_slo_seconds"],
            deprecated_at=(
                datetime.fromisoformat(entry["deprecated_at"])
                if entry["deprecated_at"]
                else None
            ),
            recorded_at=datetime.fromisoformat(entry["recorded_at"]),
        )
        if entry["last_computed_at"]:
            _materialize(
                store,
                name=entry["name"],
                computed_at=datetime.fromisoformat(entry["last_computed_at"]),
                version=entry["version"],
            )

    visible = catalog.catalog(as_of)
    assert [(entry["name"], entry["version"]) for entry in visible["entries"]] == [
        ("growth_carry", "v1"),
        ("momentum", "v2"),
        ("value_ratio", "v1"),
    ]
    by_name = {(entry["name"], entry["version"]): entry for entry in visible["entries"]}
    assert by_name[("momentum", "v2")]["stale"] is False
    assert by_name[("value_ratio", "v1")]["stale"] is False
    assert by_name[("growth_carry", "v1")]["age_seconds"] == 4 * 86400

    with pytest.raises(DeprecatedFeature, match="momentum v1"):
        catalog.show("momentum", as_of, version="v1")
    with pytest.raises(UnknownFeature, match="deprecated"):
        catalog.show("deprecated", as_of)
    with pytest.raises(StaleFeature, match="growth_carry"):
        catalog.show("growth_carry", as_of, require_fresh=True)
    # v2 was computed a day ago against a 24h SLO, so it is inside the window.
    assert catalog.show("momentum", as_of, version="v2", require_fresh=True)[
        "last_computed_at"
    ] == "2026-02-23T00:00:00+00:00"


def test_cli_catalog_and_entry(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    catalog = FeatureCatalog(store)
    _record(catalog)
    _materialize(store, name="momentum", computed_at=AS_OF - timedelta(seconds=60))

    listed = runner.invoke(
        app, ["features", "catalog", "--as-of", AS_OF.isoformat(), "--db", str(db), "--json"]
    )
    assert listed.exit_code == 0, listed.stdout + listed.stderr
    payload = json.loads(listed.stdout)
    assert set(payload) == {"as_of", "entries", "hidden", "catalog_hash"}
    assert payload["entries"][0]["name"] == "momentum"
    assert set(payload["entries"][0]) >= {
        "name",
        "version",
        "description",
        "owner",
        "lineage",
        "freshness_slo_seconds",
        "deprecated_at",
        "recorded_at",
        "last_computed_at",
        "age_seconds",
        "stale",
    }

    shown = runner.invoke(
        app,
        [
            "features",
            "entry",
            "momentum",
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
            "--json",
        ],
    )
    assert shown.exit_code == 0, shown.stdout + shown.stderr
    assert json.loads(shown.stdout)["owner"] == "quant-research"

    unknown = runner.invoke(
        app, ["features", "entry", "nope", "--as-of", AS_OF.isoformat(), "--db", str(db)]
    )
    assert unknown.exit_code == 3
    assert "nope" in unknown.stderr

    naive = runner.invoke(
        app, ["features", "catalog", "--as-of", "2026-02-24T00:00:00", "--db", str(db)]
    )
    assert naive.exit_code == 2
    assert "must include a timezone offset" in naive.stderr


def test_the_catalog_is_documented_where_the_other_tables_are() -> None:
    docs = (Path(__file__).parent.parent / "docs" / "DATA_MODEL.md").read_text()
    assert "### `feature_catalog`" in docs
    section = docs.split("### `feature_catalog`", 1)[1].split("\n### ", 1)[0]
    for column in (
        "description",
        "owner",
        "lineage",
        "freshness_slo_s",
        "deprecated_at",
        "record_digest",
    ):
        assert column in section
