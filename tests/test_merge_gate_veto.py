from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


merge_gate = _load("merge_gate")

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
AUTHOR = "HugoXK"
DISTINCT_SECURITY = "janus-security"  # a separate identity, not the author


def _install(monkeypatch, *, labels=None, comments=None, timeline=None) -> None:
    def fake_api(path: str):
        if path.startswith("/pulls/"):
            return {
                "user": {"login": AUTHOR},
                "head": {"sha": HEAD},
                "labels": [{"name": name} for name in (labels or [])],
            }
        if path.startswith("/issues/") and "/timeline" in path:
            return timeline or []
        if path.startswith("/issues/") and "/comments" in path:
            return comments or []
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)


def _comment(body: str, stamp: str, login: str = "HugoXK") -> dict:
    return {"user": {"login": login}, "body": body, "created_at": stamp}


def _labelled(name: str, stamp: str) -> dict:
    return {"event": "labeled", "label": {"name": name}, "created_at": stamp}


def test_block_label_without_clear_is_a_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    veto = merge_gate.security_veto("15", AUTHOR)
    assert veto is not None
    assert "security-block" in veto


def test_clear_after_the_label_lifts_the_veto(monkeypatch) -> None:
    # Positive control for the fail-closed rule: a clear still works, but only
    # from a security identity that is not the author. Patched here because the
    # real deployment currently has all roles on one account.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", DISTINCT_SECURITY)
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[
            _comment(
                "security-clear at " + HEAD,
                "2026-11-29T00:10:00Z",
                DISTINCT_SECURITY,
            )
        ],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_clear_before_the_label_does_not_lift_it(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", DISTINCT_SECURITY)
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[
            _comment(
                "security-clear at " + HEAD,
                "2026-11-29T00:00:00Z",
                DISTINCT_SECURITY,
            )
        ],
        timeline=[_labelled("security-block", "2026-11-29T00:10:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_author_clear_does_not_lift_its_own_label_block(monkeypatch) -> None:
    # The shared-account case: HugoXK authors the PR and also posts the clear.
    # Both logins match SECURITY_LOGIN and the owner seat, so only the author
    # exclusion keeps this fail-closed. Card #163: ambiguous provenance is not
    # accepted; the release is a human unlabelling, not a comment.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", "HugoXK")
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[_comment("security-clear at " + HEAD, "2026-11-29T00:10:00Z", AUTHOR)],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    veto = merge_gate.security_veto("15", AUTHOR)
    assert veto is not None
    assert "no security-clear comment follows it" in veto


def test_author_clear_does_not_lift_a_comment_block(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", "HugoXK")
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("security-block at " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment("security-clear at " + HEAD, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_second_party_clear_lifts_a_comment_block(monkeypatch) -> None:
    # Same shape as above but from a distinct security identity: the veto must
    # lift, so "author clear is refused" cannot be satisfied by breaking
    # clearance altogether.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", DISTINCT_SECURITY)
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("security-block at " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "security-clear at " + HEAD,
                "2026-11-29T00:20:00Z",
                DISTINCT_SECURITY,
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_block_comment_from_another_seat_is_a_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("security-block at " + HEAD, "2026-11-29T00:00:00Z", "HugoXK-bot")
        ],
        timeline=[],
    )
    veto = merge_gate.security_veto("15", AUTHOR)
    assert veto is not None
    assert "block" in veto


def test_only_the_security_seat_can_lift_a_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("security-block at " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment("security-clear at " + HEAD, "2026-11-29T00:20:00Z", "HugoXK-bot"),
        ],
        timeline=[],
    )
    # The reviewer seat posts here too, but clearance is the security seat's
    # (or the owner's) statement, not any bot comment that uses the word.
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_no_block_means_no_veto(monkeypatch) -> None:
    _install(monkeypatch, labels=["area:dx"], comments=[], timeline=[])
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_quoting_both_markers_from_another_seat_does_not_lift(monkeypatch) -> None:
    # Reviewer probe at 3e030459: any non-author comment naming both markers
    # reset `blocking` to None, so wording alone lifted a comment veto. Only a
    # seat that may clear, and only with a clear posted after the block, lifts.
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("security-block at " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "the security-block is stale, security-clear at " + HEAD,
                "2026-11-29T00:20:00Z",
                "HugoXK-bot",
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_label_without_a_located_event_fails_closed(monkeypatch) -> None:
    # Label present, no `labeled` event readable: previously label_at was None
    # and the whole label path was skipped, i.e. a present veto read as absent.
    _install(monkeypatch, labels=["security-block"], comments=[], timeline=[])
    veto = merge_gate.security_veto("15", AUTHOR)
    assert veto is not None
    assert "could not be located" in veto


def test_label_event_beyond_the_first_page_is_found(monkeypatch) -> None:
    # Busy PRs push the `labeled` event off page 1. The page-2 timestamp must be
    # the one compared against a clear, not a missing value.
    filler = [
        {"event": "commented", "created_at": f"2026-11-29T00:{i:02d}:00Z"}
        for i in range(100)
    ]
    labelled = _labelled("security-block", "2026-11-29T01:00:00Z")

    def fake_api(path: str):
        if path.startswith("/pulls/"):
            return {
                "user": {"login": AUTHOR},
                "head": {"sha": HEAD},
                "labels": [{"name": "security-block"}],
            }
        if "/timeline" in path:
            page = path.rsplit("page=", 1)[1]
            return filler if page == "1" else [labelled]
        if "/comments" in path:
            return []
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)
    veto = merge_gate.security_veto("15", AUTHOR)
    assert veto is not None
    # The timestamp was located, so the message is the "no clear follows"
    # variant rather than the fail-closed "could not be located" one.
    assert "no security-clear comment follows it" in veto



def test_negated_clearance_does_not_lift_the_veto(monkeypatch) -> None:
    # #191's clearance regex was negation-blind: each of these sentences lifted
    # its veto. A seat saying the block is NOT cleared must not clear it.
    # Posted by the security seat itself, so the only thing standing between
    # these sentences and a lifted veto is the negation check.
    for sentence in (
        "security-block is NOT cleared",
        "security-block stands; it is not cleared",
        "security-block cannot be cleared until security signs off",
        "security-clear is not valid here",
        "no security-clear has been posted yet",
    ):
        monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", DISTINCT_SECURITY)
        _install(
            monkeypatch,
            labels=["security-block"],
            comments=[
                _comment(sentence, "2026-11-29T00:20:00Z", DISTINCT_SECURITY)
            ],
            timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
        )
        veto = merge_gate.security_veto("15", AUTHOR)
        assert veto is not None, sentence


def test_negated_clearance_does_not_lift_a_comment_block(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", DISTINCT_SECURITY)
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("security-block at " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "security-clear is not valid at " + HEAD,
                "2026-11-29T00:20:00Z",
                DISTINCT_SECURITY,
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_inline_code_mention_is_not_a_block(monkeypatch) -> None:
    # Discussing a marker in backticks is not making the claim; #191's writeup
    # and every PR body that quotes `security-block` would otherwise self-block.
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(
                "the `security-block` label is what the gate reads",
                "2026-11-29T00:10:00Z",
                "HugoXK-bot",
            )
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_distinct_seat_clear_after_a_comment_block_lifts(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGIN", DISTINCT_SECURITY)
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("security-block at " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "security-clear: reviewed, no finding, at " + HEAD,
                "2026-11-29T00:20:00Z",
                DISTINCT_SECURITY,
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None
