"""What the installed MCP SDK does to a templated resource parameter.

``mcp`` 2.x percent-decodes a template parameter before the resource handler
runs (its URI template matcher returns ``"Health Care"`` for
``janus://sector/Health%20Care``); 1.x passes the escaped segment through
untouched. Both are supported install paths — the ``mcp`` and ``mcp-v1`` CI
jobs — so the resource layer decodes exactly once in total: never on 2.x,
exactly once on 1.x. That keeps ``%2520`` refused by name on both generations
instead of being decoded into a space on one of them (#451 F1).

The generation is read from the installed distribution, not from an import
probe: on 1.x ``mcp.shared.uri_template`` imports fine and is exactly the
module whose ``{?as_of}`` compilation raises, so "import succeeded" would pick
the 2.x branch on 1.x.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from urllib.parse import unquote

try:
    #: The installed ``mcp`` version, or ``None`` when it is not installed.
    #: The default test job installs only the ``dev`` extra, so "absent" is a
    #: real state here and the probes below must answer it without raising.
    SDK_VERSION: str | None = version("mcp")
except PackageNotFoundError:  # pragma: no cover - exercised in the dev-only job
    SDK_VERSION = None


def _major(value: str | None) -> int:
    """The leading component of *value*, or ``0`` when there is nothing to read."""

    if not value:
        return 0
    try:
        return int(value.split(".", 1)[0])
    except ValueError:  # pragma: no cover - a version string we cannot read
        return 0


_SDK_MAJOR = _major(SDK_VERSION)

#: ``True`` when the SDK's resource layer already percent-decoded once.
SDK_DECODES_PERCENT = _SDK_MAJOR >= 2

#: ``True`` when ``{?as_of}`` query templates parse. 1.x compiles the template
#: into a regex group name and raises ``re.error`` on the ``?``.
SDK_QUERY_TEMPLATES = _SDK_MAJOR >= 2


def decode_once(value: str, *, sdk_decodes: bool) -> str:
    """Percent-decode *value* once unless the SDK already did it.

    The flag is a parameter, not a module read, so both branches are pinned in
    tests regardless of which wheel is installed. On 2.x this is the identity:
    a second decode would turn ``%2520`` into a space and make a literal ``%``
    silently addressable, which the resource layer refuses by name instead.
    """

    return value if sdk_decodes else unquote(value)
