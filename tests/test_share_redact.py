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
    scan_credentials,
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


@pytest.mark.parametrize(
    "key",
    ["clientSecret", "accessToken", "privateKey", "secretKey", "awsSecretAccessKey", "apiKey"],
)
def test_a_camel_case_credential_name_is_refused(key: str) -> None:
    """F1: casing alone must not defeat the name rule; a camelCase producer emits these."""

    assert find_credentials({key: "irrelevant"}) == (key,)


@pytest.mark.parametrize("key", ["client-secret", "client.secret", "Client.Secret", "aws-secret-access-key"])
def test_separators_do_not_defeat_the_name_rule(key: str) -> None:
    """F1: `_`, `-` and `.` are the same boundary, so any spelling of a known name is refused."""

    assert find_credentials({key: "irrelevant"}) == (key,)


def test_a_nested_camel_case_field_names_its_path() -> None:
    """F1: the nested shape from Test's probe — the field is named, so the path is enough."""

    payload = {"rows": [{"clientSecret": "topsecretvalue123"}]}

    assert find_credentials(payload) == ("rows[0].clientSecret",)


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
        ("sk-" + "c" * 30, "shape:openai"),
        ("sk-proj-" + "A" * 40, "shape:openai"),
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


@pytest.mark.parametrize(
    "value",
    [
        "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz",
        "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123",
        "Authorization: Bearer sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz",
        'key="sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz"',
    ],
)
def test_a_hyphenated_openai_key_is_refused(value: str) -> None:
    """F2/B3: `sk-[A-Za-z0-9]{20,}` stopped at the first hyphen, so today's keys passed."""

    assert find_credentials({"note": value}) == ("note",)


def test_a_risk_phrase_is_not_an_openai_key() -> None:
    """The greedy `sk-[A-Za-z0-9_-]{20,}` fires on prose; only a 20+ character tail counts."""

    assert find_credentials({"note": "risk-adjusted-returns-of-the-model"}) == ()


@pytest.mark.parametrize(
    "value",
    [
        "risk-adjusted-momentum-with-quarterlyrebalancing",
        "task-based-evaluation-with-quarterlyrebalancing",
        "disk-io-profile-with-sustainedthroughputloads",
    ],
)
def test_a_word_ending_in_sk_is_not_an_openai_key(value: str) -> None:
    """N1: with no left boundary `sk-` matched inside `risk-`/`task-`/`disk-`."""

    assert find_credentials({"note": value}) == ()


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

    findings = scan_credentials({"key": "sk-" + "c" * 20}, _settings(openai_api_key="sk-" + "c" * 20))

    assert findings == [("configured-value", "key")]


def test_a_key_name_and_a_shape_on_one_path_report_once() -> None:
    """The key-name hit must not be followed by a shape hit for the same scalar."""

    payload = {"api_key": "sk-" + "c" * 20}

    assert scan_credentials(payload) == [("key-name", "api_key")]
    with pytest.raises(SharePayloadRefused) as caught:
        refuse_credentials(payload)

    assert str(caught.value) == (
        "share payload refused: key-name at 1 path(s): api_key"
    )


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


def test_share_approve_cli_uses_settings_for_a_stored_payload(
    tmp_path, monkeypatch
) -> None:
    """The CLI must not build the approve service with settings=None (#498)."""

    from typer.testing import CliRunner

    from janus.cli import app

    config = tmp_path / "config.toml"
    config.write_text(
        '[providers]\ntiingo_api_key = "sekret-from-env"\n', encoding="utf-8"
    )
    monkeypatch.setenv("JANUS_CONFIG", str(config))
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_SHARE_SECRET", "test-secret")

    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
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
    # The row is written the way it would have been before the rule existed.
    service = ShareService(store, ShareSigner("test-secret"))
    request = _request(service, {"entity_id": "ACME"})
    store.connection.execute(
        "UPDATE share_request SET payload = ? WHERE id = ?",
        ('{"entity_id": "ACME", "note": "sekret-from-env"}', request.id),
    )
    store.connection.commit()

    result = CliRunner().invoke(
        app,
        [
            "share", "approve", request.id,
            "--approver", "bob",
            "--db", str(db),
            "--json",
        ],
    )

    assert result.exit_code == 2, result.output
    assert "share payload refused: configured-value" in result.output
    row = service.get(request.id)
    assert row.status == "pending"
    assert row.envelope is None


@pytest.mark.parametrize(
    "value",
    [
        "_sk-" + "A" * 30,
        "prefix_sk-proj-" + "A" * 40,
        "a_sk-proj-" + "A" * 40,
    ],
)
def test_an_underscore_before_sk_still_opens_a_token(value: str) -> None:
    """N2: `_` in the lookbehind made `_sk-…` "inside a word", so it passed.

    `_` is a word character but not a name character here: a key pasted after
    `_` or `prefix_` is still a key. Only a letter or digit closes the token.
    """

    assert find_credentials({"note": value}) == ("note",)


@pytest.mark.parametrize(
    "value",
    [
        "xsk-" + "A" * 30,
        "1sk-" + "A" * 30,
        "risk-adjusted-momentum-with-quarterlyrebalancing",
    ],
)
def test_a_letter_or_digit_before_sk_is_not_a_token_start(value: str) -> None:
    """The other half of the choice: `xsk-`/`1sk-` are prose, not keys."""

    assert find_credentials({"note": value}) == ()
