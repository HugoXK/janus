"""Per-caller call budget on the MCP boundary (#494).

#422 bounded one call; this bounds how many calls one caller may make. The
tests below pin the bucket arithmetic, the refusal payload, the configuration
validation and — the part that makes the control safe to ship — the two places
where it must *not* apply: the pre-auth local path, and a caller that has not
authenticated yet.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from janus.mcp.auth import (
    AuthorizationError,
    AuditLedger,
    Authorizer,
    TokenRegistry,
    authorizer_from_env,
)
from janus.mcp.ratelimit import (
    DEFAULT_RATE_LIMIT_CALLS,
    DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
    ENV_RATE_LIMIT_CALLS,
    ENV_RATE_LIMIT_WINDOW_SECONDS,
    HARD_MAX_RATE_LIMIT_CALLS,
    HARD_MAX_RATE_LIMIT_WINDOW_SECONDS,
    RateLimit,
    RateLimitConfigError,
    TokenBucket,
    load_rate_limit,
)
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class Clock:
    """Injectable clock: the bucket never reads the wall clock in tests."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> None:
        self.now = self.now + timedelta(**kwargs)


def _registry() -> TokenRegistry:
    return TokenRegistry.from_mapping(
        {
            "callers": [
                {"id": "reader", "token": "reader-token", "scopes": ["read"]},
                {
                    "id": "writer",
                    "token": "writer-token",
                    "scopes": ["read", "write"],
                },
            ]
        }
    )


def _authorizer(
    store: JanusStore,
    token: str,
    *,
    calls: int = 3,
    window_seconds: int = 60,
    clock: Clock | None = None,
) -> Authorizer:
    return Authorizer(
        store,
        tokens=_registry(),
        caller_token=token,
        write_approvals_enabled=True,
        clock=clock or Clock(),
        rate_limit=RateLimit(calls=calls, window_seconds=window_seconds),
    )


def _thesis_args() -> dict[str, Any]:
    return {
        "entity_id": "ACME",
        "statement": "ACME holds its trend.",
        "horizon": "1M",
        "as_of": "2026-01-01T00:00:00+00:00",
        "falsifiers": ["close below the 50-day average"],
    }


# -- the bucket, without the authorizer ---------------------------------


def test_a_full_bucket_allows_calls_then_refuses_the_next_with_an_integer_ceiling() -> None:
    limit = RateLimit(calls=3, window_seconds=60)
    clock = Clock()
    bucket = TokenBucket(limit, now=clock.now)

    assert [bucket.take(clock.now) for _ in range(3)] == [(True, 0), (True, 0), (True, 0)]

    allowed, retry_after = bucket.take(clock.now)
    assert allowed is False
    # 60s / 3 calls is one token per 20 whole seconds: an integer, not 20.0
    assert retry_after == 20
    assert isinstance(retry_after, int)
    assert bucket.take(clock.now)[0] is False


def test_the_bucket_refills_on_whole_elapsed_seconds_only() -> None:
    limit = RateLimit(calls=3, window_seconds=60)
    clock = Clock()
    bucket = TokenBucket(limit, now=clock.now)
    for _ in range(3):
        bucket.take(clock.now)

    # 19s is 19*3//60 == 0 tokens: a partial second never rounds up a call.
    clock.advance(seconds=19)
    assert bucket.take(clock.now) == (False, 20)

    clock.advance(seconds=1)
    assert bucket.take(clock.now) == (True, 0)

    # A full window refills the bucket to its stated capacity, never above it.
    clock.advance(seconds=60)
    assert [bucket.take(clock.now)[0] for _ in range(3)] == [True, True, True]
    assert bucket.take(clock.now)[0] is False


def test_a_backwards_clock_never_grants_a_token() -> None:
    limit = RateLimit(calls=1, window_seconds=60)
    clock = Clock()
    bucket = TokenBucket(limit, now=clock.now)
    assert bucket.take(clock.now) == (True, 0)

    clock.now = clock.now - timedelta(seconds=600)
    assert bucket.take(clock.now) == (False, 60)


def test_the_default_budget_is_120_calls_per_minute() -> None:
    limit = load_rate_limit({})
    assert limit == RateLimit(
        calls=DEFAULT_RATE_LIMIT_CALLS, window_seconds=DEFAULT_RATE_LIMIT_WINDOW_SECONDS
    )
    assert (limit.calls, limit.window_seconds) == (120, 60)
    # 120/60s still has a one-second floor, so the hint is never 0.
    assert limit.retry_after_seconds() == 1


# -- configuration ------------------------------------------------------


def test_the_two_variables_override_the_defaults() -> None:
    limit = load_rate_limit(
        {
            ENV_RATE_LIMIT_CALLS: "7",
            ENV_RATE_LIMIT_WINDOW_SECONDS: "30",
        }
    )
    assert (limit.calls, limit.window_seconds) == (7, 30)


@pytest.mark.parametrize("raw", ["0", "-1", "abc", "1.5", ""])
def test_a_rate_limit_below_one_or_not_an_integer_is_refused_by_name(raw: str) -> None:
    env = {ENV_RATE_LIMIT_CALLS: raw}
    if not raw.strip():
        # A blank value is the same as unset: the default applies.
        assert load_rate_limit(env).calls == DEFAULT_RATE_LIMIT_CALLS
        return
    with pytest.raises(RateLimitConfigError) as excinfo:
        load_rate_limit(env)
    assert ENV_RATE_LIMIT_CALLS in str(excinfo.value)


def test_zero_is_refused_rather_than_read_as_unlimited() -> None:
    with pytest.raises(RateLimitConfigError) as excinfo:
        load_rate_limit({ENV_RATE_LIMIT_CALLS: "0"})
    assert "at least 1" in str(excinfo.value)


@pytest.mark.parametrize(
    ("variable", "value", "ceiling"),
    [
        (ENV_RATE_LIMIT_CALLS, str(HARD_MAX_RATE_LIMIT_CALLS + 1), HARD_MAX_RATE_LIMIT_CALLS),
        (
            ENV_RATE_LIMIT_WINDOW_SECONDS,
            str(HARD_MAX_RATE_LIMIT_WINDOW_SECONDS + 1),
            HARD_MAX_RATE_LIMIT_WINDOW_SECONDS,
        ),
    ],
)
def test_a_value_above_the_hard_ceiling_names_the_variable_and_the_ceiling(
    variable: str, value: str, ceiling: int
) -> None:
    with pytest.raises(RateLimitConfigError) as excinfo:
        load_rate_limit({variable: value})
    message = str(excinfo.value)
    assert variable in message
    assert str(ceiling) in message


def test_the_ceilings_themselves_are_accepted() -> None:
    limit = load_rate_limit(
        {
            ENV_RATE_LIMIT_CALLS: str(HARD_MAX_RATE_LIMIT_CALLS),
            ENV_RATE_LIMIT_WINDOW_SECONDS: str(HARD_MAX_RATE_LIMIT_WINDOW_SECONDS),
        }
    )
    assert (limit.calls, limit.window_seconds) == (
        HARD_MAX_RATE_LIMIT_CALLS,
        HARD_MAX_RATE_LIMIT_WINDOW_SECONDS,
    )


# -- the gates ----------------------------------------------------------


def test_the_third_read_passes_and_the_fourth_is_rate_limited() -> None:
    store = JanusStore(":memory:")
    authorizer = _authorizer(store, "reader-token", calls=3)
    for _ in range(3):
        assert authorizer.require_read("janus_thesis_list").id == "reader"

    with pytest.raises(AuthorizationError) as excinfo:
        authorizer.require_read("janus_thesis_list")
    error = excinfo.value
    assert error.code == "rate_limited"
    assert error.to_dict()["retry_after_seconds"] == 20
    assert "retry in 20s" in error.message
    assert error.message == "caller reader is limited to 3 calls per 60s; retry in 20s"


def test_the_refusal_payload_carries_no_token_material() -> None:
    store = JanusStore(":memory:")
    authorizer = _authorizer(store, "reader-token", calls=1)
    authorizer.require_read("janus_thesis_list")

    with pytest.raises(AuthorizationError) as excinfo:
        authorizer.require_read("janus_thesis_list")
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "reader-token" not in payload
    assert "token_sha256" not in payload
    assert "token" not in excinfo.value.to_dict()


def test_a_throttled_call_is_audited_as_a_denial() -> None:
    store = JanusStore(":memory:")
    authorizer = _authorizer(store, "reader-token", calls=1)
    authorizer.require_read("janus_thesis_list")
    with pytest.raises(AuthorizationError):
        authorizer.require_read("janus_thesis_list")

    rows = AuditLedger(store).query()
    assert [row["decision"] for row in rows] == ["allowed", "denied"]
    assert rows[-1]["code"] == "rate_limited"
    assert rows[-1]["caller_id"] == "reader"
    assert rows[-1]["tool"] == "janus_thesis_list"


def test_the_budget_is_shared_across_the_three_gates() -> None:
    store = JanusStore(":memory:")
    authorizer = _authorizer(store, "writer-token", calls=2)
    authorizer.require_read("janus_thesis_list")
    authorizer.require_resource("janus://theses")

    with pytest.raises(AuthorizationError) as excinfo:
        authorizer.authorize_write("janus_thesis_create", _thesis_args(), lambda: "wrote")
    assert excinfo.value.code == "rate_limited"


def test_a_throttled_write_mutates_nothing_and_lands_in_the_audit_trail() -> None:
    store = JanusStore(":memory:")
    service = JanusService(store, authorizer=_authorizer(store, "writer-token", calls=1))
    assert service.list_theses() == []

    with pytest.raises(AuthorizationError) as excinfo:
        service.create_thesis(**_thesis_args())
    assert excinfo.value.code == "rate_limited"

    assert store.list_theses() == []
    rows = AuditLedger(store).query()
    assert rows[-1]["tool"] == "janus_thesis_create"
    assert rows[-1]["decision"] == "denied"
    assert rows[-1]["code"] == "rate_limited"


def test_the_budget_returns_after_the_window() -> None:
    store = JanusStore(":memory:")
    clock = Clock()
    authorizer = _authorizer(store, "reader-token", calls=3, clock=clock)
    for _ in range(3):
        authorizer.require_read("janus_thesis_list")
    with pytest.raises(AuthorizationError):
        authorizer.require_read("janus_thesis_list")

    clock.advance(seconds=60)
    assert authorizer.require_read("janus_thesis_list").id == "reader"


# -- isolation ----------------------------------------------------------


def test_two_callers_have_independent_buckets() -> None:
    store = JanusStore(":memory:")
    clock = Clock()
    reader = _authorizer(store, "reader-token", calls=2, clock=clock)
    writer = _authorizer(store, "writer-token", calls=2, clock=clock)

    reader.require_read("janus_thesis_list")
    reader.require_read("janus_thesis_list")
    with pytest.raises(AuthorizationError):
        reader.require_read("janus_thesis_list")

    # The other caller still holds a full budget on the same store and clock.
    assert writer.require_read("janus_thesis_list").id == "writer"


def test_an_unauthenticated_caller_is_refused_before_any_budget_is_spent() -> None:
    store = JanusStore(":memory:")
    authorizer = authorizer_from_env(
        store,
        {
            # A registry is present but the caller sends no token at all.
            "JANUS_MCP_TOKENS": json.dumps(
                {"callers": [{"id": "reader", "token": "reader-token", "scopes": ["read"]}]}
            ),
            ENV_RATE_LIMIT_CALLS: "1",
        },
        clock=Clock(),
    )
    for _ in range(5):
        with pytest.raises(AuthorizationError) as excinfo:
            authorizer.require_read("janus_thesis_list")
        # Identity first: an anonymous caller never learns about a budget.
        assert excinfo.value.code == "token_invalid"

    # Every attempt is an identity denial; none ever becomes ``rate_limited``,
    # so no budget is spent on unauthenticated traffic.
    rows = AuditLedger(store).query()
    assert [row["code"] for row in rows] == ["token_invalid"] * 5


def test_the_local_path_without_an_authorizer_is_not_limited() -> None:
    store = JanusStore(":memory:")
    # No authorizer at all: the pre-auth local process (#494 AC6).
    service = JanusService(store)
    for _ in range(20):
        assert service.list_theses() == []


# -- determinism --------------------------------------------------------


def test_the_same_clock_sequence_produces_the_same_decisions() -> None:
    def decisions() -> list[str]:
        store = JanusStore(":memory:")
        clock = Clock()
        authorizer = _authorizer(store, "reader-token", calls=2, clock=clock)
        seen: list[str] = []
        for step in (0, 0, 10, 20, 20, 60, 61):
            clock.now = T0 + timedelta(seconds=step)
            try:
                authorizer.require_read("janus_thesis_list")
                seen.append("allowed")
            except AuthorizationError as exc:
                seen.append(exc.code)
        return seen

    first = decisions()
    assert first == decisions()
    assert first == [
        "allowed",
        "allowed",
        # 10s earns 10*2//60 == 0 tokens
        "rate_limited",
        # 20s earns 20*2//60 == 0 tokens
        "rate_limited",
        "rate_limited",
        # 60s earns two tokens; 61s adds the third (the take at 60 spent one)
        "allowed",
        "allowed",
    ]
