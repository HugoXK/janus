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
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[
            _comment(
                "Security-clear: " + HEAD,
                "2026-11-29T00:10:00Z",
                DISTINCT_SECURITY,
            )
        ],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_clear_before_the_label_does_not_lift_it(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[
            _comment(
                "Security-clear: " + HEAD,
                "2026-11-29T00:00:00Z",
                DISTINCT_SECURITY,
            )
        ],
        timeline=[_labelled("security-block", "2026-11-29T00:10:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_author_clear_lifts_a_label_block(monkeypatch) -> None:
    # Retraction rule: a label-derived block carries no author, so the author's
    # login may lift it. That is the daythread #47 lift in production — the
    # security seat *is* the author's login, so refusing it deadlocks the only
    # legitimate clearance we have ever had.
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[_comment("Security-clear: " + HEAD, "2026-11-29T00:10:00Z", AUTHOR)],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_shared_login_lifts_another_seats_comment_block(monkeypatch) -> None:
    # Deployed shape: SECURITY_LOGINS={"HugoXK"} and the author is HugoXK, so the
    # seat and the author are the same party. The allowlist is tested first, so
    # this clear lifts a reviewer's block. Refusing it would make a
    # comment-sourced block permanently unliftable — there is no label to remove.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({"HugoXK"}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_second_party_clear_lifts_a_comment_block(monkeypatch) -> None:
    # Same shape as above but from a distinct security identity: the veto must
    # lift, so "author clear is refused" cannot be satisfied by breaking
    # clearance altogether.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "Security-clear: " + HEAD,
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
            _comment("Security-block: " + HEAD, "2026-11-29T00:00:00Z", "HugoXK-bot")
        ],
        timeline=[],
    )
    veto = merge_gate.security_veto("15", AUTHOR)
    assert veto is not None
    assert "block" in veto


def test_login_outside_the_seat_allowlist_cannot_clear(monkeypatch) -> None:
    # A public repository lets any unaffiliated account comment, so "not the
    # author" is not access control. HugoXK-bot is the review seat, not the
    # security seat, and it cannot lift a veto.
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", "HugoXK-bot"),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_unknown_login_cannot_clear_a_label_block(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", "some-random-user")
        ],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_unknown_login_cannot_clear_a_comment_block(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", "some-random-user"),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_distinct_security_login_lifts_a_label_block(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", DISTINCT_SECURITY)
        ],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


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
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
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
            # A caller that does not ask for page 2 gets page 1 only, which is
            # what the pre-fix single-page read did.
            page = path.rsplit("&page=", 1)[1] if "&page=" in path else "1"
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
        monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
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
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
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
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "security-clear: reviewed, no finding, at " + HEAD,
                "2026-11-29T00:20:00Z",
                DISTINCT_SECURITY,
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


# The sentences the seats actually wrote in production (daythread #47):
# block 7247909044 and clear 7248008483. Neither contains either marker, so a
# marker-only parser finds neither the veto nor its lift.
REAL_BLOCK = "Security: BLOCK at `ddafc8bb0e11…` — new issue-comment fail-open…"
REAL_CLEAR = "Security: no blocker at `04674d6d…`."


def test_production_block_sentence_is_a_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[_comment(REAL_BLOCK, "2026-11-29T00:10:00Z", "HugoXK-bot")],
        timeline=[],
    )
    veto = merge_gate.security_veto("15", AUTHOR)
    assert veto is not None


def test_production_clear_sentence_lifts_when_non_author(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(REAL_BLOCK, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(REAL_CLEAR, "2026-11-29T00:20:00Z", "janus-security"),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_production_clear_lifts_a_label_block(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[_comment(REAL_CLEAR, "2026-11-29T00:10:00Z", AUTHOR)],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_production_clear_lifts_another_seats_block_when_the_seat_is_the_author(
    monkeypatch,
) -> None:
    # Same deployed shape as above, in the production vocabulary. "The author
    # may clear anything" is not the rule; "the allowlisted seat may clear" is,
    # and under one shared login those are the same party.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({"HugoXK"}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(REAL_BLOCK, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(REAL_CLEAR, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_stranger_block_marker_can_be_lifted_by_the_allowlisted_login(
    monkeypatch,
) -> None:
    # The DoS this fix removes: a passer-by's HTML marker is a comment block,
    # so it has no label to remove; the allowlisted login must be able to clear
    # it or one line from a stranger freezes the merge path forever.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({"HugoXK"}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(
                "<!-- security-block -->", "2026-11-29T00:10:00Z", "some-random-user"
            ),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_author_clear_lifts_its_own_comment_block(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(REAL_BLOCK, "2026-11-29T00:10:00Z", AUTHOR),
            _comment(REAL_CLEAR, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_bare_sha_production_block_sentence_is_a_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(
                "Security: BLOCK at ddafc8bb0e11 - fail-open",
                "2026-11-29T00:10:00Z",
                "HugoXK-bot",
            )
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_prose_quoting_the_marker_is_not_a_veto(monkeypatch) -> None:
    # Verdict-style prose: the word appears, but no structured claim does. Under
    # the earlier prose rule this blocked with no recovery path.
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(
                "Findings: the security-block marker was discussed above; "
                "no structured claim is made here.",
                "2026-11-29T00:10:00Z",
                "HugoXK-bot",
            )
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_header_line_is_a_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[_comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot")],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_html_marker_is_a_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(
                "<!-- security-block -->\nReviewer note follows.",
                "2026-11-29T00:10:00Z",
                "HugoXK-bot",
            )
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_prose_clear_lifts_nothing(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "I think this is security-clear now.",
                "2026-11-29T00:20:00Z",
                "janus-security",
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_structured_clear_lifts_a_block(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", "janus-security"),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_html_clear_lifts_a_block(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment("<!-- security-clear -->", "2026-11-29T00:20:00Z", "janus-security"),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_negated_structured_clear_lifts_nothing(monkeypatch) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "Security-clear: not valid until the fix lands",
                "2026-11-29T00:20:00Z",
                "janus-security",
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def _paged(case, page: int):
    return case.get(page, [])


def test_block_comment_beyond_the_first_page_is_a_veto(monkeypatch) -> None:
    # Fail-open if only page one is read: a block written later in the thread
    # would be invisible and the PR would merge across it.
    filler = [_comment("note", "2026-11-29T00:00:00Z", "HugoXK-bot") for _ in range(100)]
    pages = {1: filler, 2: [_comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot")]}

    def fake_api(path: str):
        if path.startswith("/pulls/"):
            return {"user": {"login": AUTHOR}, "head": {"sha": HEAD}, "labels": []}
        if "/timeline" in path:
            return []
        if "/comments" in path:
            page = int(path.rsplit("&page=", 1)[1]) if "&page=" in path else 1
            return _paged(pages, page)
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_clear_comment_beyond_the_first_page_lifts(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    filler = [_comment("note", "2026-11-29T00:00:00Z", "HugoXK-bot") for _ in range(100)]
    pages = {
        1: filler,
        2: [_comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", "janus-security")],
    }

    def fake_api(path: str):
        if path.startswith("/pulls/"):
            return {
                "user": {"login": AUTHOR},
                "head": {"sha": HEAD},
                "labels": [{"name": "security-block"}],
            }
        if "/timeline" in path:
            return [_labelled("security-block", "2026-11-29T00:00:00Z")]
        if "/comments" in path:
            page = int(path.rsplit("&page=", 1)[1]) if "&page=" in path else 1
            return _paged(pages, page)
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_comment_claiming_both_does_not_count_as_clearance(monkeypatch) -> None:
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    # First line clear, second line block: ambiguous, so it is not clearance.
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"),
            _comment(
                "Security-clear: " + HEAD + "\nSecurity-block: " + HEAD,
                "2026-11-29T00:20:00Z",
                "janus-security",
            ),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_empty_allowlist_ignores_clearance_from_another_identity(monkeypatch) -> None:
    # Empty allowlist is fail-closed, not "no clearance at all": the author
    # channel still lifts a label-derived block and the author's own comment
    # block (pinned by the two `test_empty_allowlist_still_lets_the_author_*`
    # cases below). What it does not do is admit a third identity's clearance,
    # which is what this case pins — and since a non-author comment block has
    # no label to remove, the recovery is to set SECURITY_LOGINS.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset())
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", "janus-security")
        ],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_empty_allowlist_still_lets_the_author_lift_a_label_block(monkeypatch) -> None:
    # A label-derived block carries no posting login, so `cleared_after` is
    # called with `block_login=None`; the author channel — the only one left
    # with an empty allowlist — reaches it. This is the #47 recovery path (a
    # seat sets the label and cannot also post a comment block) and it has to
    # survive an unset or empty SECURITY_LOGINS.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset())
    _install(
        monkeypatch,
        labels=["security-block"],
        comments=[_comment("Security-clear: " + HEAD, "2026-11-29T00:10:00Z", AUTHOR)],
        timeline=[_labelled("security-block", "2026-11-29T00:00:00Z")],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_empty_allowlist_still_lets_the_author_lift_its_own_comment_block(
    monkeypatch,
) -> None:
    # A comment block records its posting login, so this call reaches
    # `cleared_after(blocking[0], blocking[2])` with `block_login == author`.
    # The author channel admits exactly that case even with the allowlist empty.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset())
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", AUTHOR),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is None


def test_empty_allowlist_denies_the_author_a_block_another_identity_posted(
    monkeypatch,
) -> None:
    # The author channel is bounded: `block_login` is neither None nor the
    # author and the allowlist is empty, so nothing is eligible and the block
    # stands. An outsider's comment block has no label to remove, which is why
    # the recovery is to set SECURITY_LOGINS rather than to post a clear.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset())
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment(
                "Security-block: " + HEAD, "2026-11-29T00:10:00Z", DISTINCT_SECURITY
            ),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


def test_author_cannot_retract_an_allowlisted_identitys_block(monkeypatch) -> None:
    # The author channel is bounded to its own block; it must not reach a block
    # posted by an allowlisted identity.
    monkeypatch.setattr(merge_gate, "SECURITY_LOGINS", frozenset({DISTINCT_SECURITY}))
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security-block: " + HEAD, "2026-11-29T00:10:00Z", DISTINCT_SECURITY),
            _comment("Security-clear: " + HEAD, "2026-11-29T00:20:00Z", AUTHOR),
        ],
        timeline=[],
    )
    assert merge_gate.security_veto("15", AUTHOR) is not None


# --- a capped paginated read must refuse, not read as "no block" ------------


def test_a_block_after_the_twentieth_comment_page_is_refused(monkeypatch) -> None:
    filler = [_comment("note", "2026-11-29T00:00:00Z", "HugoXK-bot") for _ in range(100)]
    late_block = _comment(
        "Security-block: " + HEAD, "2026-11-29T00:10:00Z", "HugoXK-bot"
    )

    def fake_api(path: str):
        if path.startswith("/pulls/"):
            return {"user": {"login": AUTHOR}, "head": {"sha": HEAD}, "labels": []}
        if "/timeline" in path:
            return []
        if "/comments" in path:
            page = int(path.rsplit("&page=", 1)[1])
            if page <= 20:
                return filler
            if page == 21:
                return [late_block]
            return []
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)

    veto = merge_gate.security_veto("15", AUTHOR)

    assert veto is not None
    assert "pagination cap exceeded; the complete list was not read" in veto


def test_a_label_event_after_the_twentieth_timeline_page_is_refused(monkeypatch) -> None:
    filler = [
        {"event": "commented", "created_at": "2026-11-29T00:00:00Z"}
        for _ in range(100)
    ]
    late_label = _labelled("security-block", "2026-11-29T01:00:00Z")

    def fake_api(path: str):
        if path.startswith("/pulls/"):
            return {
                "user": {"login": AUTHOR},
                "head": {"sha": HEAD},
                "labels": [{"name": "security-block"}],
            }
        if "/timeline" in path:
            page = int(path.rsplit("&page=", 1)[1])
            if page <= 20:
                return filler
            if page == 21:
                return [late_label]
            return []
        if "/comments" in path:
            return []
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)

    veto = merge_gate.security_veto("15", AUTHOR)

    assert veto is not None
    assert "pagination cap exceeded; the complete list was not read" in veto
