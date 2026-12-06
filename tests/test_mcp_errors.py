"""#423: keep absolute local paths out of tool error payloads.

``docs/SECURITY-THREAT-MODEL.md`` row 40: error text returned to the *caller*
carried the operating system's wording, home directory included. The MCP
surface is a caller boundary, so the payload must not hand over the research
machine's layout; the full text still goes to the server log at DEBUG with a
correlation id, because diagnostics are moved, not deleted.
"""

from __future__ import annotations

import json
import logging

import pytest

from janus.eval.bundle import InvalidBundleInput
from janus.mcp.auth import AuthorizationError, Authorizer, TokenRegistry
from janus.mcp.errors import public_error, sanitize_message
from janus.mcp.server import _guarded, _guarded_json
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore


def _reader(store: JanusStore) -> Authorizer:
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "reader", "token": "reader-token", "scopes": ["read"]}]}
    )
    return Authorizer(store, tokens=registry, caller_token="reader-token")


def test_bundle_verdict_carries_no_absolute_path(tmp_path) -> None:
    """A missing path is a verdict (``ok: false``), and a verdict leaks nothing."""

    # The bundle root has to be named since #502: an unconfigured root means the
    # store directory (here the cwd), not "any path".
    service = JanusService(JanusStore(":memory:"), bundle_root=tmp_path)
    guarded = _guarded(service.bundle_verify)

    missing = tmp_path / "nowhere"
    verdict = guarded(str(missing))
    assert verdict["ok"] is False
    assert verdict["errors"] == ["missing manifest.json"]
    assert str(tmp_path) not in json.dumps(verdict)

    # A directory holding a malformed manifest is a verdict too; the
    # JSONDecodeError text names lines and columns, never the file.
    malformed = tmp_path / "hollow"
    malformed.mkdir()
    (malformed / "manifest.json").write_text("{ not json", encoding="utf-8")
    verdict = guarded(str(malformed))
    assert verdict["ok"] is False
    assert str(tmp_path) not in json.dumps(verdict)


def test_invalid_bundle_input_mapping_hides_the_path(tmp_path) -> None:
    """The ``:85``/``:89`` shape: the class message interpolates the path."""

    error = InvalidBundleInput(f"report not found: {tmp_path / 'report.json'}")
    payload = public_error(error, roots=(tmp_path,))
    assert payload["error"]["code"] == "bundle_input_invalid"
    assert str(tmp_path) not in json.dumps(payload)
    assert "<path>" in payload["error"]["message"]


def test_scenario_error_carries_no_absolute_path(tmp_path) -> None:
    service = JanusService(JanusStore(":memory:"), scenarios_root=tmp_path)
    guarded_persona = _guarded(lambda path: service.persona_tournament(path, seed=7))
    guarded_bench = _guarded(service.beliefbench)

    for guarded in (guarded_persona, guarded_bench):
        payload = guarded(str(tmp_path / "gone.json"))
        assert payload["error"]["code"] == "path_missing"
        assert str(tmp_path) not in json.dumps(payload)

    # A directory where a scenario file is expected is a different failure; it
    # is still sanitized and still a stable code.
    directory = tmp_path / "a-directory"
    directory.mkdir()
    payload = guarded_bench(str(directory))
    assert payload["error"]["code"] in {"path_invalid", "internal_error"}
    assert str(tmp_path) not in json.dumps(payload)


def test_full_detail_is_logged(caplog, tmp_path) -> None:
    service = JanusService(JanusStore(":memory:"), scenarios_root=tmp_path)
    guarded = _guarded(service.beliefbench)
    missing = tmp_path / "somewhere.json"

    with caplog.at_level(logging.DEBUG, logger="janus.mcp.errors"):
        payload = guarded(str(missing))

    correlation_id = payload["error"]["correlation_id"]
    assert correlation_id in caplog.text
    assert str(missing) in caplog.text  # the operator keeps the real path
    assert str(missing) not in json.dumps(payload)  # the caller does not


def test_success_payloads_are_untouched() -> None:
    store = JanusStore(":memory:")
    service = JanusService(store)

    assert _guarded(service.list_theses)() == []
    assert json.loads(_guarded_json(lambda: json.dumps([]))()) == []

    authorizer = _reader(store)
    with pytest.raises(AuthorizationError) as excinfo:
        authorizer.require_read("janus_thesis_create")
    denial = _guarded(lambda: authorizer.require_read("janus_thesis_create"))()
    # A denial is not reshaped: it is AuthorizationError.to_dict() verbatim.
    assert denial == {"error": excinfo.value.to_dict()}


def test_windows_and_home_paths_are_stripped(tmp_path) -> None:
    message = (
        f"cannot open C:\\Users\\alice\\janus.db or {tmp_path}/nested/thing.json; "
        "see https://example.com/docs"
    )
    clean = sanitize_message(message, roots=(tmp_path,))

    assert "alice" not in clean
    assert str(tmp_path) not in clean
    assert "<path>" in clean
    assert "https://example.com/docs" in clean  # a URL is not a local path


def test_a_file_url_loses_its_path_but_other_schemes_stay_whole() -> None:
    """#594 AC4: only ``file://`` is a local path; ``https://`` and ``janus://``
    are readable identifiers a caller needs verbatim."""

    payload = public_error(FileNotFoundError("cannot open file:///home/researcher/alpha"))
    message = payload["error"]["message"]
    assert "<path>" in message
    assert "/home/researcher/alpha" not in message

    for uri in ("https://example.com/x", "janus://theses"):
        assert sanitize_message(f"cannot read {uri}") == f"cannot read {uri}"
