"""Generated-input checks for the MCP boundary (#504).

The four validators in :mod:`janus.mcp.limits`, the argument hash and the error
shaper are the only passage from an external string to an internal decision, so
they are the surface most worth feeding input nobody wrote by hand.

Every test here asserts a **contract**, not the current return value, and every
property is deterministic: ``derandomize=True`` plus ``database=None`` means two
runs over one commit produce the same counterexample, and the CI run is the same
set of inputs every time. ``JANUS_FUZZ_EXAMPLES`` raises the example count for
``make fuzz`` without forking this file into a second copy of the tests.

Three properties fail against the current implementation. They are pinned with
``xfail(strict=True)`` naming this card, as the card requires: fixing the code
turns them red (xpass), which forces the pin to be removed instead of forgotten.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from janus.mcp.auth import canonical_argument_hash
from janus.mcp.errors import public_error, sanitize_message
from janus.mcp.limits import (
    DEFAULT_LIMIT,
    InputBoundsError,
    Limits,
    check_file_size,
    check_limit,
    check_offset,
)

EXAMPLES = int(os.environ.get("JANUS_FUZZ_EXAMPLES", "50"))

#: One deterministic configuration for every property in this file.
FUZZ = settings(
    derandomize=True,
    database=None,
    max_examples=EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

#: The module defaults, passed explicitly so an operator's `JANUS_MCP_*`
#: variables cannot change what the contract checks on this machine.
LIMITS = Limits()

STABLE_CODES = frozenset(
    {
        "bundle_input_invalid",
        "path_missing",
        "path_invalid",
        "path_denied",
        "key_missing",
        "internal_error",
        "limit_out_of_range",
        "offset_out_of_range",
        "payload_too_large",
    }
)


@FUZZ
@given(st.integers())
def test_check_limit_is_total_over_every_integer(value: int) -> None:
    """Any int is either an effective bound in range or a typed refusal."""

    try:
        effective = check_limit(value, limits=LIMITS)
    except InputBoundsError as exc:
        assert exc.code == "limit_out_of_range"
        assert exc.max == LIMITS.max_limit
    else:
        assert effective == value
        assert 1 <= effective <= LIMITS.max_limit


def test_check_limit_none_falls_back_to_the_default_page() -> None:
    assert check_limit(None, limits=LIMITS) == LIMITS.default_limit == DEFAULT_LIMIT


@FUZZ
@given(st.integers())
def test_check_offset_is_total_over_every_integer(value: int) -> None:
    """A negative offset is refused, never folded to its absolute value."""

    if value < 0:
        with pytest.raises(InputBoundsError) as excinfo:
            check_offset(value)
        assert excinfo.value.code == "offset_out_of_range"
    else:
        assert check_offset(value) == value


@FUZZ
@given(
    st.text(
        alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")),
        min_size=1,
        max_size=12,
    )
)
def test_a_missing_path_shares_one_code_and_never_echoes_the_path(name: str) -> None:
    """Every missing input maps to ``path_missing`` with no layout in the payload."""

    missing = Path("/tmp/janus-fuzz-missing") / name
    with pytest.raises(FileNotFoundError) as excinfo:
        check_file_size(missing, purpose="evidence")

    payload = public_error(excinfo.value)
    assert payload["error"]["code"] == "path_missing"
    assert "/tmp/janus-fuzz-missing" not in json.dumps(payload)
    assert payload["error"]["correlation_id"]


@FUZZ
@given(st.integers(min_value=0, max_value=9))
def test_file_size_is_allowed_below_the_ceiling_and_refused_above(size: int) -> None:
    """The size gate is total: pass under the bound, one stable code above it."""

    directory = Path(tempfile.mkdtemp(prefix="janus-fuzz-"))
    try:
        blob = directory / "blob.bin"
        blob.write_bytes(b"x" * size)
        small = Limits(max_tool_file_bytes=4)

        if size <= small.max_tool_file_bytes:
            assert check_file_size(blob, purpose="evidence", limits=small) is None
            return

        with pytest.raises(InputBoundsError) as excinfo:
            check_file_size(blob, purpose="evidence", limits=small)
        error = excinfo.value
        assert error.code == "payload_too_large"
        assert error.purpose == "evidence"
        assert error.limit_bytes == small.max_tool_file_bytes
        payload = public_error(error)
        assert payload["error"]["code"] == "payload_too_large"
        assert str(blob) not in json.dumps(payload)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


JSON_SCALARS = st.none() | st.booleans() | st.integers() | st.text(max_size=8)
JSON_VALUES = st.recursive(
    JSON_SCALARS,
    lambda children: st.lists(children, max_size=3)
    | st.dictionaries(st.text(max_size=4), children, max_size=3),
)


@FUZZ
@given(JSON_VALUES)
def test_canonical_argument_hash_is_total_over_json(value: object) -> None:
    """Any JSON-shaped argument hashes to one 64-hex digest, never a crash."""

    digest = canonical_argument_hash("thesis_create", {"value": value})
    assert len(digest) == 64
    assert set(digest) <= set("0123456789abcdef")


@FUZZ
@given(
    st.lists(
        st.tuples(st.text(min_size=1, max_size=6), st.integers()),
        min_size=1,
        max_size=5,
        unique_by=lambda pair: pair[0],
    )
)
def test_the_hash_does_not_depend_on_argument_order(
    pairs: list[tuple[str, int]],
) -> None:
    """Key insertion order is not part of the approval identity."""

    forward = dict(pairs)
    backward = dict(reversed(pairs))
    assert canonical_argument_hash("write", forward) == canonical_argument_hash(
        "write", backward
    )


@FUZZ
@given(
    st.text(alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")), max_size=8),
    st.text(alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")), max_size=8),
)
def test_public_error_always_uses_a_stable_code_and_strips_roots(
    user: str, leaf: str
) -> None:
    """The payload is a stable enum plus a message with the root removed."""

    root = Path("/home/researcher")
    path = root / (user or "u") / (leaf or "f")
    exc = FileNotFoundError(f"cannot read {path}: it is not there")

    payload = public_error(exc, roots=[root])
    assert payload["error"]["code"] in STABLE_CODES
    assert str(root) not in json.dumps(payload)
    assert "correlation_id" in payload["error"]
    assert "U+202E" not in payload["error"]["message"]


@FUZZ
@given(st.text(max_size=40))
def test_sanitize_message_never_crashes_on_control_characters(text: str) -> None:
    """A bidi override or a newline is data: it must not escape as a failure."""

    message = sanitize_message(f"moved to /home/x/report\n\u202e{text}")
    assert isinstance(message, str)
    assert "/home/x/report" not in message


def test_the_harness_is_deterministic_and_has_no_swallowed_assertions() -> None:
    """#504 AC6: the file pins its own determinism and forbids dead asserts."""

    source = Path(__file__).read_text(encoding="utf-8")
    assert "derandomize=True" in source
    assert "database=None" in source
    assert "JANUS_FUZZ_EXAMPLES" in source
    assert "assert " + "True" not in source
    assert "except Exception:\n        pass" not in source


# --- Counterexamples the generator found, pinned as the card requires ---------


@pytest.mark.xfail(
    strict=True,
    reason="#504: canonical_argument_hash uses default=str, so a non-JSON argument "
    "is silently stringified instead of refused; a set hashes to \"{1, 2}\"",
)
@FUZZ
@given(st.sets(st.integers(), max_size=3))
def test_a_non_json_argument_is_refused_not_stringified(values: set[int]) -> None:
    with pytest.raises((TypeError, ValueError)):
        canonical_argument_hash("write", {"values": values})


@pytest.mark.xfail(
    strict=True,
    reason="#504: json.dumps allows NaN, so float('nan') is silently hashed as "
    "the non-standard literal NaN instead of being refused",
)
@FUZZ
@given(st.floats(allow_nan=True).filter(lambda value: value != value))
def test_a_nan_argument_is_refused_not_hashed(value: float) -> None:
    with pytest.raises((TypeError, ValueError)):
        canonical_argument_hash("write", {"price": value})


@pytest.mark.xfail(
    strict=True,
    reason="#504: the unix-path pattern has a lookbehind excluding ':', so a "
    "file:///home/... URL keeps its absolute path in the payload",
)
@FUZZ
@given(
    st.text(alphabet=st.characters(whitelist_categories=("Ll", "Nd")), min_size=1, max_size=8)
)
def test_a_file_url_does_not_leak_its_absolute_path(name: str) -> None:
    path = f"/home/researcher/{name}"
    payload = public_error(FileNotFoundError(f"cannot open file://{path}"))
    assert path not in json.dumps(payload)
