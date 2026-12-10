"""#397: a PASS may only cite lines the sha it binds can actually supply."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "review_gate", ROOT / ".github" / "scripts" / "review_gate.py"
)
assert SPEC is not None and SPEC.loader is not None
review_gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review_gate)

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
SEAT_TOKEN = bytes(range(16)).hex()
SEAT_HASH = hashlib.sha256(SEAT_TOKEN.encode()).hexdigest()
FILES = {
    "core/janus/memory/store.py": "\n".join(f"line {i}" for i in range(1, 198)),  # 197 lines
    "docs/a/notes.md": "one\ntwo\nthree",
    "docs/b/notes.md": "one\ntwo",
}


def _install(
    monkeypatch, body: str | None = None, *, files=None, truncated=False, calls=None
) -> None:
    table = FILES if files is None else files
    monkeypatch.setenv("GH_REPO", "HugoXK/janus")
    monkeypatch.setenv("PR", "15")
    monkeypatch.setenv("REVIEWER_LOGIN", "HugoXK-bot")
    review_gate._TREES.clear()

    def fake_api(path: str):
        if calls is not None:
            calls.append(path)
        route = path.split("?")[0]
        if route == "/pulls/15":
            return {"user": {"login": "HugoXK"}, "head": {"sha": HEAD}}
        if route == f"/git/trees/{HEAD}":
            tree = [{"path": name, "type": "blob"} for name in sorted(table)]
            return {"tree": tree, "truncated": truncated}
        if route.startswith("/contents/"):
            name, _, ref = path[len("/contents/") :].partition("?ref=")
            if ref != HEAD or name not in table:
                raise RuntimeError(f"GET {path} -> 404")
            return {
                "encoding": "base64",
                "content": base64.b64encode(table[name].encode()).decode(),
            }
        if route.startswith("/pulls/15/reviews"):
            return [_review(body)] if body is not None else []
        if route.startswith("/issues/15/comments"):
            return [
                {
                    "user": {"login": "HugoXK-bot"},
                    "body": (
                        "Seat digest for Janus Reviewer 1 — this is not a claim.\n"
                        f"Head {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n"
                    ),
                    "created_at": "2026-12-03T22:59:00Z",
                },
                {
                    "user": {"login": "HugoXK"},
                    "body": f"claim: Janus Reviewer 1 at {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n",
                    # A claim is stamped by the API; the gate refuses one it
                    # cannot show to precede the verdict (#545). An untouched
                    # comment has the same update and creation time (#749).
                    "created_at": "2026-12-03T23:00:00Z",
                    "updated_at": "2026-12-03T23:00:00Z",
                },
            ]
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(review_gate, "_api", fake_api)


def _review(body: str) -> dict:
    return {
        "user": {"login": "HugoXK-bot"},
        "state": "APPROVED",
        "body": f"{body}\nSeat-token: {SEAT_TOKEN}",
        "commit_id": HEAD,
        "submitted_at": "2026-12-04T00:00:00Z",
    }


# --- check_refs: the five shapes the card names ---------------------------


def test_out_of_range_line_is_a_failure(monkeypatch) -> None:
    _install(monkeypatch)
    failures, notes = review_gate.check_refs(
        f"Verdict: PASS at {HEAD}\nDiff review: core/janus/memory/store.py:199-205", HEAD
    )
    assert len(failures) == 1
    assert "store.py:199-205" in failures[0]
    assert "197 lines" in failures[0]
    assert not notes


def test_in_range_line_is_clean(monkeypatch) -> None:
    _install(monkeypatch)
    failures, notes = review_gate.check_refs(
        f"Verdict: PASS at {HEAD}\nDiff review: core/janus/memory/store.py:190-197", HEAD
    )
    assert failures == []
    assert notes == []


def test_missing_path_is_a_failure(monkeypatch) -> None:
    _install(monkeypatch)
    failures, _ = review_gate.check_refs(
        f"Verdict: PASS at {HEAD}\nDiff review: core/janus/nope.py:3", HEAD
    )
    assert len(failures) == 1
    assert "no such path" in failures[0]
    assert HEAD in failures[0]


def test_unique_basename_resolves_at_the_bound_sha(monkeypatch) -> None:
    calls: list[str] = []
    _install(monkeypatch, calls=calls)
    failures, notes = review_gate.check_refs(
        f"Verdict: PASS at {HEAD}\nDiff review: core/janus/memory/store.py:7", HEAD
    )
    assert (failures, notes) == ([], [])
    assert f"/contents/core/janus/memory/store.py?ref={HEAD}" in calls


def test_ambiguous_basename_lists_candidates(monkeypatch) -> None:
    _install(monkeypatch)
    failures, _ = review_gate.check_refs(
        f"Verdict: PASS at {HEAD}\nDiff review: notes.md:1", HEAD
    )
    assert len(failures) == 1
    assert "ambiguous basename" in failures[0]
    assert "docs/a/notes.md" in failures[0] and "docs/b/notes.md" in failures[0]


# --- refs that must be ignored -------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "See https://example.com/x.py:12 for context",
        "Image https://github.com/o/r/blob/x/a.png:1 is unrelated",
        "Path traversal ../../etc/passwd:1 is not a repo path",
        "No line number in core/janus/memory/store.py",
    ],
)
def test_non_repo_refs_are_not_failures(line: str) -> None:
    failures, _ = review_gate.check_refs(f"Verdict: PASS at {HEAD}\n{line}", HEAD)
    assert failures == []


def test_failure_list_is_capped(monkeypatch) -> None:
    _install(monkeypatch)
    body = f"Verdict: PASS at {HEAD}\n" + "\n".join(
        f"core/janus/memory/store.py:{400 + i}" for i in range(14)
    )
    failures, _ = review_gate.check_refs(body, HEAD)
    assert len(failures) == review_gate.REF_FAILURE_CAP + 1
    assert failures[-1] == "(+4 more)"


# --- the gate itself ------------------------------------------------------


def test_bound_pass_with_stale_line_is_red(monkeypatch) -> None:
    _install(
        monkeypatch, f"Verdict: PASS at {HEAD}\nDiff review: core/janus/memory/store.py:199"
    )
    ok, message = review_gate.evaluate()
    assert ok is False
    assert "store.py:199" in message and HEAD in message


def test_bound_pass_with_valid_line_is_green(monkeypatch) -> None:
    _install(
        monkeypatch, f"Verdict: PASS at {HEAD}\nDiff review: core/janus/memory/store.py:12"
    )
    ok, message = review_gate.evaluate()
    assert ok is True
    assert "PASS" in message


def test_request_changes_refs_are_not_resolved(monkeypatch) -> None:
    _install(monkeypatch, f"Verdict: REQUEST_CHANGES at {HEAD}\ncore/janus/nope.py:9")
    ok, message = review_gate.evaluate()
    assert ok is False
    assert "REQUEST_CHANGES" in message
    assert "no such path" not in message
