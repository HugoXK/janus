"""The MCP SDK generation probes, and the one-decode rule they drive (#451).

``mcp`` 2.x percent-decodes a templated resource parameter before the handler
runs; 1.x passes the escaped segment through untouched. Both are supported
install paths, so the resource layer must decode exactly once in total — never
on 2.x, exactly once on 1.x — and the tests below pin both branches of that
decision without depending on which wheel is installed.
"""

from __future__ import annotations

import importlib.metadata

import pytest

from janus.mcp.compat import SDK_DECODES_PERCENT, SDK_QUERY_TEMPLATES, decode_once


def _installed_version() -> str | None:
    """The installed ``mcp`` version, read here rather than trusted from the module.

    The default test job installs only the ``dev`` extra, so ``mcp`` is absent
    there; the probe must answer that state too, and the test has to be able to
    name it in a skip reason without raising.
    """

    try:
        return importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return None


def _sdk_label() -> str:
    version = _installed_version()
    return f"mcp {version}" if version else "mcp is not installed"


def test_the_probe_agrees_with_the_installed_distribution() -> None:
    # A version change cannot silently flip the decode semantics: it reddens
    # this test first. An absent SDK is the safe branch on both probes, and the
    # mcp / mcp-v1 CI jobs are where either generation is really exercised.
    version = _installed_version()
    if version is None:
        assert SDK_DECODES_PERCENT is False
        assert SDK_QUERY_TEMPLATES is False
        return
    major = int(version.split(".", 1)[0])

    assert SDK_DECODES_PERCENT == (major >= 2)
    assert SDK_QUERY_TEMPLATES == (major >= 2)


def test_identity_when_the_sdk_already_decoded() -> None:
    # 2.x hands the handler a decoded value, so a second decode would turn
    # ``%2520`` into a space and make a literal '%' silently addressable — the
    # transport-level double decode #451 F1 is about.
    assert decode_once("Health%20Care", sdk_decodes=True) == "Health%20Care"
    assert decode_once("50%2520Growth", sdk_decodes=True) == "50%2520Growth"
    assert decode_once("Health Care", sdk_decodes=True) == "Health Care"


def test_exactly_one_decode_when_the_sdk_does_not() -> None:
    assert decode_once("Health%20Care", sdk_decodes=False) == "Health Care"
    # One decode only: ``%2520`` becomes ``%20``, never a space.
    assert decode_once("50%2520Growth", sdk_decodes=False) == "50%20Growth"
    # An invalid escape is left as written, so a literal '%' survives.
    assert decode_once("50% Growth", sdk_decodes=False) == "50% Growth"


def test_query_template_matches_with_and_without_as_of() -> None:
    if not SDK_QUERY_TEMPLATES:
        pytest.skip(f"{_sdk_label()}: no query templates; the as_of query is 2.x-only")

    from mcp.shared.uri_template import UriTemplate

    market = UriTemplate.parse("janus://market{?as_of}")
    assert market.match("janus://market") == {}
    assert market.match("janus://market?as_of=2026-01-02T00:00:00Z") == {
        "as_of": "2026-01-02T00:00:00Z"
    }

    sector = UriTemplate.parse("janus://sector/{name}{?as_of}")
    assert sector.match("janus://sector/Health%20Care") == {"name": "Health Care"}
    assert sector.match(
        "janus://sector/Health%20Care?as_of=2026-01-02T00:00:00Z"
    ) == {"name": "Health Care", "as_of": "2026-01-02T00:00:00Z"}
    # The SDK treats the query as order-agnostic and partial.
    assert sector.match(
        "janus://sector/Health%20Care?extra=1&as_of=2026-01-02"
    ) == {"name": "Health Care", "as_of": "2026-01-02"}


def test_old_sdk_templates_carry_no_query_and_do_not_match_one() -> None:
    if SDK_QUERY_TEMPLATES:  # pragma: no cover - the 1.x branch
        pytest.skip(f"{_sdk_label()}: supports query templates")

    # The 1.x API only exists when 1.x is installed; without any SDK the `dev`
    # job has nothing to assert here, and this is not a query-template skip.
    pytest.importorskip("mcp")

    from mcp.server.fastmcp.resources.templates import ResourceTemplate

    def handler() -> str:
        return ""

    template = ResourceTemplate.from_function(handler, "janus://market")
    assert template.matches("janus://market") == {}
    # On 1.x a client that appends ``?as_of=`` gets an unknown resource, not a
    # page that silently ignores the parameter.
    assert template.matches("janus://market?as_of=2026-01-02") is None
