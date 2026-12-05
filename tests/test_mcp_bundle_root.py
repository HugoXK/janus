"""#502: the file tools refuse a path outside the root they were configured with.

`janus_bundle_verify` turned a caller's string into `Path(path)` and stat'ed it,
so a read-scope caller could ask whether any host path exists, how big it is, and
whether it is a structured bundle — the verifier answers "no manifest" instead of
erroring, which is itself an oracle. The two scenario loaders already confined
themselves; these tests pin that all three now fail closed, and that the refusal
happens before any `stat`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from janus.mcp.limits import PathOutsideRoot
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore


def _service(tmp_path: Path, *, bundle_root: Path | None = None) -> JanusService:
    return JanusService(JanusStore(str(tmp_path / "janus.db")), bundle_root=bundle_root)


def test_an_out_of_root_path_is_refused_before_any_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bundles"
    root.mkdir()
    service = _service(tmp_path, bundle_root=root)

    probed: list[Path] = []
    statted: list[Path] = []
    original_exists = Path.exists
    original_stat = Path.stat

    def spy_exists(self: Path) -> bool:  # noqa: ANN001 - patched method
        probed.append(self)
        return original_exists(self)

    def spy_stat(self: Path, *args: object, **kwargs: object) -> object:  # noqa: ANN001
        statted.append(self)
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", spy_exists)
    monkeypatch.setattr(Path, "stat", spy_stat)

    with pytest.raises(PathOutsideRoot) as excinfo:
        service.bundle_verify("/etc/passwd")

    assert excinfo.value.code == "path_outside_root"
    assert probed == []
    # The root itself is resolved while it is configured, so only the caller's
    # path must never be stat'ed: `abspath` is lexical and the refusal precedes
    # `Path.resolve()`.
    assert [str(path) for path in statted if str(path) == "/etc/passwd"] == []


@pytest.mark.parametrize("escape", ["../outside", "nested/../../outside"])
def test_a_dotdot_escape_is_refused(tmp_path: Path, escape: str) -> None:
    root = tmp_path / "bundles"
    root.mkdir()
    (tmp_path / "outside").mkdir()
    service = _service(tmp_path, bundle_root=root)

    with pytest.raises(PathOutsideRoot):
        service.bundle_verify(str(root / escape))


def test_a_symlink_that_points_outside_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "bundles"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    service = _service(tmp_path, bundle_root=root)

    with pytest.raises(PathOutsideRoot):
        service.bundle_verify(str(root / "link"))


def test_the_root_is_not_a_bundle_and_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "bundles"
    root.mkdir()
    service = _service(tmp_path, bundle_root=root)

    with pytest.raises(PathOutsideRoot):
        service.bundle_verify(str(root))


def test_an_oversized_file_inside_the_root_still_says_payload_too_large(
    tmp_path: Path,
) -> None:
    from janus.mcp.limits import load_limits

    root = tmp_path / "bundles"
    root.mkdir()
    big = root / "big.json"
    big.write_bytes(b"0" * (load_limits().max_tool_file_bytes + 1))
    service = _service(tmp_path, bundle_root=root)

    with pytest.raises(Exception) as excinfo:
        service.bundle_verify(str(big))

    assert getattr(excinfo.value, "code", None) == "payload_too_large"


def test_an_oversized_file_outside_the_root_is_refused_for_the_root(
    tmp_path: Path,
) -> None:
    from janus.mcp.limits import load_limits

    root = tmp_path / "bundles"
    root.mkdir()
    big = tmp_path / "big.json"
    big.write_bytes(b"0" * (load_limits().max_tool_file_bytes + 1))
    service = _service(tmp_path, bundle_root=root)

    with pytest.raises(PathOutsideRoot):
        service.bundle_verify(str(big))


def test_a_missing_path_inside_the_root_keeps_the_no_manifest_verdict(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bundles"
    root.mkdir()
    service = _service(tmp_path, bundle_root=root)

    verdict = service.bundle_verify(str(root / "absent"))

    # verify_bundle's own answer for a missing path, unchanged by #502.
    assert verdict["ok"] is False
    assert verdict["errors"] == ["missing manifest.json"]


def test_the_env_variable_sets_the_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "from-env"
    root.mkdir()
    monkeypatch.setenv("JANUS_MCP_BUNDLE_ROOT", str(root))
    service = _service(tmp_path)

    assert service._bundle_root() == root.resolve()
    with pytest.raises(PathOutsideRoot):
        service.bundle_verify(str(tmp_path / "outside"))


def test_the_store_directory_is_the_default_root(tmp_path: Path) -> None:
    service = JanusService(JanusStore(str(tmp_path / "janus.db")))

    assert service._bundle_root() == tmp_path.resolve()


def test_a_memory_store_falls_back_to_the_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    service = JanusService(JanusStore(":memory:"))

    assert service._bundle_root() == tmp_path.resolve()


def test_an_explicit_root_wins_over_the_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    other = tmp_path / "from-env"
    other.mkdir()
    monkeypatch.setenv("JANUS_MCP_BUNDLE_ROOT", str(other))
    service = _service(tmp_path, bundle_root=explicit)

    assert service._bundle_root() == explicit.resolve()
    with pytest.raises(PathOutsideRoot):
        service.bundle_verify(str(other / "bundle"))


def test_beliefbench_without_a_scenarios_root_refuses_instead_of_reading_host(
    tmp_path: Path,
) -> None:
    service = JanusService(JanusStore(str(tmp_path / "janus.db")))

    with pytest.raises(PathOutsideRoot) as excinfo:
        service.beliefbench(str(tmp_path / "scenarios"))

    assert excinfo.value.code == "path_outside_root"
    assert "no scenarios root configured" in str(excinfo.value)


def test_the_refusal_reaches_the_caller_as_path_outside_root() -> None:
    """AC4: the typed refusal survives `public_error` with no path in the payload."""

    from janus.mcp.errors import public_error

    payload = public_error(PathOutsideRoot("bundle"))

    assert payload["error"]["code"] == "path_outside_root"
    assert "/" not in payload["error"]["message"]
    assert payload["error"]["correlation_id"]
