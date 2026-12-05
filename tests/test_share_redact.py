"""The outbound boundary refuses credential-shaped payloads (#490).

Four rules, each pinned here both ways: the shape it catches and the near-miss
it must let through. The refusal message names paths and never values, because
it ends up in a terminal and in pasted bug reports.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from janus.config import Settings
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from janus.share.redact import (
    SharePayloadRefused,
    find_credentials,
    refuse_credentials,
)
from janus.share.service import ShareService
from janus.share.signing import ShareSigner

AS_OF = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _settings(**providers: str) -> Settings:
    return Settings(providers=dict(providers))


def _service(settings: Settings | None = None) -> tuple[JanusStore, ShareService]:
    store = JanusStore(":memory:")
    store.insert_observation(
        Observation(
            id="sec:seed",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="sec_edgar",
            published_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
            value={"close": 100.0},
            raw_hash="hash:sec:seed",
        )
    )
    return store, ShareService(store, ShareSigner("test-secret"), settings=settings)


def _request(service: ShareService, payload: dict) -> object:
    return service.request(
        kind="forecast",
        payload=payload,
        as_of=AS_OF,
        snapshot_hash="snap-abc",
        requested_by="alice",
    )


# --- rule 1: key-name -------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    ["api_key", "API_KEY", " token ", "access_token", "password", "x-api-key", "tiingo_api_key"],
)
def test_a_credential_key_name_is_refused(key: str) -> None:
    assert find_credentials({key: "irrelevant"}) == (key,)


@pytest.mark.parametrize(
    "key",
    ["aws_secret_access_key", "secret_key", "access_key", "bearer", "x-amz-security-token"],
)
def test_a_raw_credential_field_is_refused_by_name(key: str) -> None:
    """F2: an AWS secret sits in its own field; no shape catches it, so the name must."""

    assert find_credentials({key: "9f8e"}) == (key,)


@pytest.mark.parametrize("key", ["max_tokens", "tokenizer", "token_count", "token_budget"])
def test_names_that_only_contain_token_are_not_credentials(key: str) -> None:
    """Substring matching would refuse the briefs we ship; only exact + suffix count."""

    assert find_credentials({key: 1}) == ()


def test_a_nested_key_names_its_path() -> None:
    payload = {"rows": [{"entity_id": "ACME", "api_key": "x"}]}

    assert find_credentials(payload) == ("rows[0].api_key",)


# --- rule 2: configured-value ----------------------------------------------


def test_a_configured_provider_value_is_refused_even_under_an_innocent_key() -> None:
    settings = _settings(tiingo_api_key="sekret-from-env")

    assert find_credentials({"note": "prefix sekret-from-env suffix"}, settings) == ("note",)


def test_a_configured_value_check_is_inert_without_settings() -> None:
    assert find_credentials({"note": "sekret-from-env"}, None) == ()


# --- rule 3: shapes ---------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        ("ghp_" + "a" * 36, "shape:github"),
        ("github_pat_" + "b" * 20, "shape:github"),
        ("sk-" + "c" * 20, "shape:openai"),
        ("AKIA" + "D" * 16, "shape:aws"),
        ("xoxb-" + "1" * 10, "shape:slack"),
        ("-----BEGIN RSA PRIVATE KEY-----", "shape:private-key"),
    ],
)
def test_a_known_credential_shape_is_refused(value: str, rule: str) -> None:
    with pytest.raises(SharePayloadRefused) as caught:
        refuse_credentials({"anything": value})

    assert caught.value.rule == rule
    assert caught.value.paths == ("anything",)


@pytest.mark.parametrize(
    "value",
    [
        "paste this: ghp_" + "a" * 36,
        "see below\nAKIA" + "D" * 16,
        "x -----BEGIN RSA PRIVATE KEY-----",
        "key=sk-" + "c" * 20 + ";",
    ],
)
def test_a_shape_is_found_inside_prose_not_only_at_the_start(value: str) -> None:
    """F1: `match` anchored at 0, so a key pasted into a sentence passed."""

    assert find_credentials({"note": value}) == ("note",)


def test_a_short_lookalike_is_not_a_shape() -> None:
    assert find_credentials({"note": "sk-short"}) == ()


# --- the message ------------------------------------------------------------


def test_the_refusal_names_paths_and_never_the_value() -> None:
    value = "AKIA" + "D" * 16
    with pytest.raises(SharePayloadRefused) as caught:
        refuse_credentials({"rows": [{"credentials": value}]})

    message = str(caught.value)
    assert message == (
        "share payload refused: shape:aws at 1 path(s): rows[0].credentials"
    )
    assert value not in message
    assert "AKIA" not in message


def test_scan_reports_one_rule_per_path() -> None:
    """F3: documented, so a caller does not read the list as exhaustive per path."""

    from janus.share.redact import scan_credentials

    findings = scan_credentials({"key": "sk-" + "c" * 20}, _settings(openai_api_key="sk-" + "c" * 20))

    assert findings == [("configured-value", "key")]


def test_two_runs_on_one_payload_print_the_same_line() -> None:
    payload = {"b": {"api_key": "x"}, "a": [{"token": "y"}]}
    first = str(pytest.raises(SharePayloadRefused, refuse_credentials, payload).value)
    second = str(pytest.raises(SharePayloadRefused, refuse_credentials, payload).value)

    assert first == second
    assert "a[0].token, b.api_key" in first


# --- the boundary -----------------------------------------------------------


def test_a_refused_request_writes_no_row_and_no_audit_event() -> None:
    store, service = _service()
    with pytest.raises(SharePayloadRefused):
        _request(service, {"entity_id": "ACME", "api_key": "irrelevant"})

    assert store.connection.execute("SELECT COUNT(*) FROM share_request").fetchone()[0] == 0
    assert store.connection.execute("SELECT COUNT(*) FROM share_audit").fetchone()[0] == 0


def test_a_clean_payload_still_requests() -> None:
    _, service = _service()

    request = _request(service, {"prediction_id": "p1", "probability": 0.7})

    assert request.status == "pending"


def test_approve_re_checks_a_row_that_was_created_before_the_rule() -> None:
    store, service = _service()
    request = _request(service, {"entity_id": "ACME"})
    store.connection.execute(
        "UPDATE share_request SET payload = ? WHERE id = ?",
        ('{"entity_id": "ACME", "api_key": "irrelevant"}', request.id),
    )
    store.connection.commit()

    with pytest.raises(SharePayloadRefused):
        service.approve(request.id, approver="bob")

    row = service.get(request.id)
    assert row.status == "pending"
    assert row.envelope is None


def test_approving_a_clean_request_still_signs() -> None:
    _, service = _service()
    request = _request(service, {"entity_id": "ACME"})

    approved = service.approve(request.id, approver="bob")

    assert approved.status == "approved"
    assert approved.envelope is not None
