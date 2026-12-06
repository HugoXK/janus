"""A per-caller call budget for the MCP boundary (#494).

#422 bounded the size of one call. Nothing bounded the number of calls: every
tool call authenticates, evaluates a scope, appends an audit row and may touch
the store, so one caller could issue them without end. The threat model states
the residual — "No per-caller rate limiting or concurrency quota" — and this is
the smallest control that answers it.

Design choices, each deliberate:

* **Per caller id, not per tool.** A caller that spreads its traffic across ten
  tools is still one caller; the budget is the identity's, not the method's.
* **The injected clock.** The bucket refills from :meth:`Authorizer.now`, never
  from ``time.time()``: a test advances a fake clock, and two runs over the same
  clock sequence produce the same allow/deny sequence. Refill is whole elapsed
  seconds, so there is no rounding surprise, no timer and no thread.
* **Integer tokens, exact credit.** A token is a call. Elapsed whole seconds
  earn ``calls / window`` tokens and the remainder is carried in whole
  "call-seconds", so a caller polling every ten seconds with ``3/60`` still
  earns a token (discarding the remainder would starve it forever). Tokens stay
  integers, so ``retry_after_seconds`` is always the ceiling of
  ``window / calls`` and is reported as an integer.
* **Burst is stated, not configured.** The bucket starts full and holds at most
  ``calls`` tokens: a cold caller may issue ``calls`` requests back to back and
  is then limited. There is no separate burst parameter to get wrong.
* **No persistence.** A restart refills the bucket, and a second process sharing
  the token keeps its own bucket. The docs say so; a local control cannot do
  better than its process.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Mapping, Optional

#: Calls a caller may make per window when the operator says nothing.
DEFAULT_RATE_LIMIT_CALLS = 120
#: Seconds in the default window.
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60
#: Ceilings an operator may raise a bound to; above these a value is a typo.
HARD_MAX_RATE_LIMIT_CALLS = 100_000
HARD_MAX_RATE_LIMIT_WINDOW_SECONDS = 100_000

ENV_RATE_LIMIT_CALLS = "JANUS_MCP_RATE_LIMIT_CALLS"
ENV_RATE_LIMIT_WINDOW_SECONDS = "JANUS_MCP_RATE_LIMIT_WINDOW_SECONDS"


class RateLimitConfigError(ValueError):
    """A ``JANUS_MCP_RATE_LIMIT_*`` variable is not a usable number."""


@dataclass(frozen=True)
class RateLimit:
    """One resolved budget: ``calls`` tokens per ``window_seconds``."""

    calls: int = DEFAULT_RATE_LIMIT_CALLS
    window_seconds: int = DEFAULT_RATE_LIMIT_WINDOW_SECONDS

    def retry_after_seconds(self) -> int:
        """Seconds until the refill rule grants the next token.

        Tokens are earned in whole seconds at ``calls / window`` per second, so
        the first second that yields one is ``ceil(window / calls)`` — twenty
        seconds for the default three-per-minute shape, never a float and never
        a timestamp.
        """

        return max(1, math.ceil(self.window_seconds / self.calls))


def _int_env(
    source: Mapping[str, str],
    name: str,
    default: int,
    *,
    ceiling: int,
) -> int:
    raw = source.get(name)
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError as exc:
        raise RateLimitConfigError(f"{name} must be an integer, got {text!r}") from exc
    if value < 1:
        raise RateLimitConfigError(f"{name} must be at least 1, got {value}")
    if value > ceiling:
        raise RateLimitConfigError(f"{name}={value} exceeds the hard ceiling {ceiling}")
    return value


def load_rate_limit(env: Optional[Mapping[str, str]] = None) -> RateLimit:
    """Resolve the budget from ``JANUS_MCP_RATE_LIMIT_*``, validating each value.

    A rate limit of ``0`` is refused rather than read as "unlimited": the
    operator who wants the old behaviour sets a number they can defend.
    """

    source = os.environ if env is None else env
    return RateLimit(
        calls=_int_env(
            source,
            ENV_RATE_LIMIT_CALLS,
            DEFAULT_RATE_LIMIT_CALLS,
            ceiling=HARD_MAX_RATE_LIMIT_CALLS,
        ),
        window_seconds=_int_env(
            source,
            ENV_RATE_LIMIT_WINDOW_SECONDS,
            DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
            ceiling=HARD_MAX_RATE_LIMIT_WINDOW_SECONDS,
        ),
    )


class TokenBucket:
    """One caller's deterministic bucket; starts full and holds ``calls``."""

    def __init__(self, limit: RateLimit, *, now: datetime) -> None:
        self.limit = limit
        self._tokens = limit.calls
        self._refilled_at = now
        #: Earned call-seconds not yet converted into a token. Kept across
        #: calls so a poll shorter than the refill interval still accumulates.
        self._credit = 0

    @property
    def tokens(self) -> int:
        return self._tokens

    def take(self, now: datetime) -> tuple[bool, int]:
        """Spend one token; return ``(allowed, retry_after_seconds)``.

        Refill is computed from elapsed **whole** seconds since the last
        refill, so the same clock sequence always yields the same decisions.
        The remainder in call-seconds is carried, so frequent polling cannot
        discard the fraction of a token it earned. A clock that moves
        backwards never grants tokens.
        """

        elapsed = int((now - self._refilled_at).total_seconds())
        if elapsed > 0:
            self._refilled_at += timedelta(seconds=elapsed)
            self._credit += elapsed * self.limit.calls
            gained, self._credit = divmod(self._credit, self.limit.window_seconds)
            if gained:
                self._tokens = min(self.limit.calls, self._tokens + gained)
        if self._tokens > 0:
            self._tokens -= 1
            return True, 0
        return False, self.limit.retry_after_seconds()
