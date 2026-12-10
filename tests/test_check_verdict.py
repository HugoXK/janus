"""The repo-local verdict checker (#413).

The refusals are table-driven over faked API payloads (no network): each test
names one way a verdict can fail to bind the head it was written for, and the
seat counts come from ``seat_token``/``review_gate`` rather than from a second
implementation.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_checker():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_verdict", ROOT / "scripts" / "check-verdict.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_checker = _load_checker()
seat_token = _checker.seat_token
evaluate = _checker.evaluate
security_row_failures = _checker.security_row_failures
HEAD = "a" * 40
OTHER = "b" * 40
# `Seat-token:` must be 32 hex (`.github/scripts/seat_token.py`), but a 16-hex
# literal anywhere near a key-like identifier is what the secret scanner reads
# as a generic API key; the seeds carry no key-ish name and the tokens are
# concatenated at run time.
_SEED_A = "0123456789abcdef"
_SEED_B = "fedcba9876543210"
TOKEN = _SEED_A + _SEED_A
TOKEN2 = _SEED_B + _SEED_B
assert len(TOKEN) == len(TOKEN2) == 32
REVIEWER = "HugoXK-bot"


def _body(token: str = TOKEN, head: str = HEAD, extra: str = "") -> str:
    return (
        f"Verdict: PASS at {head}\n"
        f"Seat-token: {token}\n"
        "Summary: read the whole diff, ran the five gates on the tip.\n"
        "Diff review:\n"
        "- scripts/check-verdict.py:120 binds the verdict to the head.\n"
        "- tests/test_check_verdict.py:80 covers the refusal.\n"
        "Correctness: no counterexample found in the refusal table.\n"
        "Risk: T1, one file, no schema change.\n"
        "Ran: `uv run pytest -q tests/test_check_verdict.py` -> 20 passed.\n"
        "Not run: the full suite, on CI.\n"
        f"{extra}"
        "Written-by: Janus Reviewer 1\n" + "Detail line.\n" * 45
    )


PASS_BODY = _body()


def _pr(labels: list[str] | None = None, author: str = "HugoXK") -> dict[str, Any]:
    return {
        "user": {"login": author},
        "labels": [{"name": label} for label in labels or []],
        "head": {"sha": HEAD},
    }


def _review(
    body: str = PASS_BODY,
    state: str = "APPROVED",
    login: str = REVIEWER,
    review_id: int = 1,
    submitted_at: str = "2026-12-05T01:00:00Z",
) -> dict[str, Any]:
    return {
        "id": review_id,
        "state": state,
        "body": body,
        "submitted_at": submitted_at,
        "user": {"login": login},
    }


def _claim(
    seat: str = "Janus Reviewer 1",
    head: str = HEAD,
    token: str = TOKEN,
    login: str = "HugoXK",
    created_at: str | None = "2026-12-05T00:59:00Z",
) -> dict[str, Any]:
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    row: dict[str, Any] = {
        "body": f"claim: {seat} at {head}\nSeat-token-sha256: {digest}",
        "user": {"login": login},
    }
    if created_at is not None:
        row["created_at"] = created_at
        row["updated_at"] = created_at
    return row


def _publication(
    seat: str = "Janus Reviewer 1",
    head: str = HEAD,
    token: str = TOKEN,
    login: str = REVIEWER,
    created_at: str = "2026-12-05T00:58:00Z",
) -> dict[str, Any]:
    """A review-account publication of *token*'s digest at *head* (#656).

    Prose first, the digest on a bare line, exactly the shape #652 used.
    """

    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    return {
        "body": (
            f"Seat digest for {seat} at {head} — this is not a claim and binds "
            f"nothing.\nSeat-token-sha256: {digest}"
        ),
        "user": {"login": login},
        "created_at": created_at,
    }


def test_a_bound_pass_is_mergeable() -> None:
    assert (
        evaluate(_pr(["risk:T1"]), [_review()], [_claim(), _publication()], ["risk:T1"], HEAD)
        == []
    )


def test_only_the_reviewer_account_counts() -> None:
    reasons = evaluate(_pr(), [_review(login="someone-else")], [_claim()], [], HEAD)
    assert any("no review by HugoXK-bot" in reason for reason in reasons)


def test_the_newest_review_must_be_approved() -> None:
    reviews = [
        _review(),
        _review(state="COMMENTED", review_id=2, submitted_at="2026-12-05T02:00:00Z"),
    ]
    reasons = evaluate(_pr(), reviews, [_claim()], [], HEAD)
    assert any("not APPROVED" in reason for reason in reasons)


def test_a_verdict_line_is_required() -> None:
    reasons = evaluate(_pr(), [_review(body="LGTM")], [_claim()], [], HEAD)
    assert any("Verdict: PASS" in reason for reason in reasons)


def test_a_short_sha_beside_the_verdict_does_not_bind() -> None:
    """``review_gate.bound_verdict`` accepts only the adjacent full 40-hex."""

    body = _body(head=HEAD[:12])
    reasons = evaluate(_pr(), [_review(body=body)], [_claim()], [], HEAD)
    assert any("Verdict: PASS" in reason for reason in reasons)


def test_the_verdict_sha_must_be_the_current_head() -> None:
    reasons = evaluate(_pr(), [_review(body=_body(head=OTHER))], [_claim()], [], HEAD)
    assert any("Verdict: PASS" in reason for reason in reasons)


def test_a_short_verdict_is_refused() -> None:
    body = f"Verdict: PASS at {HEAD}\nSeat-token: {TOKEN}\nDiff review: x"
    reasons = evaluate(_pr(), [_review(body=body)], [_claim()], [], HEAD)
    assert any("too short" in reason for reason in reasons)


def test_a_verdict_without_a_claimed_token_is_refused() -> None:
    """No claim means no seat: a PASS line alone does not bind a reviewer."""

    reasons = evaluate(_pr(["risk:T1"]), [_review()], [], ["risk:T1"], HEAD)
    assert any("needs 1 distinct claimed seat(s)" in reason for reason in reasons)


def test_a_token_claimed_for_another_head_does_not_count() -> None:
    reasons = evaluate(
        _pr(["risk:T1"]), [_review()], [_claim(head=OTHER)], ["risk:T1"], HEAD
    )
    assert any("needs 1 distinct claimed seat(s)" in reason for reason in reasons)


def test_a_claim_from_a_non_dispatcher_is_ignored() -> None:
    reasons = evaluate(
        _pr(["risk:T1"]),
        [_review()],
        [_claim(login="some-random-user")],
        ["risk:T1"],
        HEAD,
    )
    assert any("needs 1 distinct claimed seat(s)" in reason for reason in reasons)


def test_t3_needs_two_distinct_claimed_seats() -> None:
    one = evaluate(
        _pr(["risk:T3"]), [_review()], [_claim(), _publication()], ["risk:T3"], HEAD
    )
    assert any("risk:t3 needs 2 distinct claimed seat(s)" in reason for reason in one)

    two = evaluate(
        _pr(["risk:T3"]),
        [_review(), _review(body=_body(token=TOKEN2), review_id=2)],
        [
            _claim(),
            _publication(),
            _claim(seat="Janus Reviewer 2", token=TOKEN2),
            _publication(seat="Janus Reviewer 2", token=TOKEN2),
        ],
        ["risk:T3"],
        HEAD,
    )
    assert two == []


def test_the_same_seat_writing_two_verdicts_is_one_seat() -> None:
    """A seat counts once however many verdicts it posts at the head."""

    reasons = evaluate(
        _pr(["risk:T3"]),
        [_review(), _review(review_id=2)],
        [_claim(), _claim(), _publication()],
        ["risk:T3"],
        HEAD,
    )
    assert any("found 1" in reason for reason in reasons)


def test_t2_and_t1_need_one_seat() -> None:
    """``docs/REVIEW-CHECKLIST.md``: T2 needs one compliant PASS, not two."""

    for tier in ("risk:T2", "risk:T1"):
        assert (
            evaluate(_pr([tier]), [_review()], [_claim(), _publication()], [tier], HEAD)
            == []
        )


def test_an_untiered_pr_still_needs_a_claimed_seat() -> None:
    """#709: no tier means no minimum count, not no verification.

    The count block used to be the only caller of ``seat_token.verify()``, so a
    PR without a ``risk:`` label skipped it and this PASS with no claim merged.
    """

    reasons = evaluate(_pr(), [_review()], [], [], HEAD)
    assert any("no seat-published digest" in reason or "no claim" in reason for reason in reasons)


def test_an_untiered_pr_with_a_bound_claim_is_mergeable() -> None:
    assert evaluate(_pr(), [_review()], [_claim(), _publication()], [], HEAD) == []


def test_the_newest_review_is_chosen_by_submitted_at() -> None:
    """The API's list order is not the contract; the timestamp is."""

    older = _review(submitted_at="2026-12-05T01:00:00Z")
    newer = _review(
        body=_body(head=OTHER), review_id=2, submitted_at="2026-12-05T02:00:00Z"
    )
    reasons = evaluate(_pr(), [newer, older], [_claim()], [], HEAD)
    assert any("Verdict: PASS" in reason for reason in reasons)


def test_the_row_failures_are_part_of_the_refusal() -> None:
    reasons = evaluate(
        _pr(["risk:T2"]),
        [_review()],
        [_claim(), _publication()],
        ["risk:T2"],
        HEAD,
        ["security row: stale clearance"],
    )
    assert reasons == ["security row: stale clearance"]


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_the_security_row_is_delegated_to_merge_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(list(argv))
        assert kwargs["env"]["GH_REPO"] == "owner/repo"
        return _completed(0, f"security row: comment 7 at {HEAD}\nmerge veto: clear\n")

    monkeypatch.setattr(_checker.subprocess, "run", fake_run)
    assert security_row_failures("owner/repo", 12) == []
    assert "--veto-only" in calls[0]
    assert "--require-security-row" in calls[0]
    assert calls[0][-2:] == ["--pr", "12"]


def test_a_refused_row_is_reported_by_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate's own wording is used as-is: no second ``security row:`` label."""

    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        return _completed(1, "security row at e62f4eff, head is 2ee56576: stale clearance\n")

    monkeypatch.setattr(_checker.subprocess, "run", fake_run)
    reasons = security_row_failures("owner/repo", 12)
    assert reasons == ["security row at e62f4eff, head is 2ee56576: stale clearance"]


def test_an_unrunnable_gate_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("exec format error")

    monkeypatch.setattr(_checker.subprocess, "run", fake_run)
    reasons = security_row_failures("owner/repo", 12)
    assert reasons and "cannot run" in reasons[0]


def _paged_payloads() -> dict[str, list[dict[str, Any]]]:
    """A T3 PR whose second seat's claim *and* verdict live on page two.

    Page one is full (100 rows) in both collections, so an unpaginated read
    sees one seat and refuses a correctly bound T3 PASS.
    """

    filler_comments = [
        {"body": f"filler comment {index}", "user": {"login": "passer-by"}}
        for index in range(99)
    ]
    filler_reviews = [
        _review(
            body="Reviewed, nothing to add.",
            state="COMMENTED",
            login="passer-by",
            review_id=1000 + index,
            submitted_at="2026-12-05T00:00:00Z",
        )
        for index in range(99)
    ]
    second_seat = _review(
        body=_body(token=TOKEN2), review_id=2000, submitted_at="2026-12-05T01:30:00Z"
    )
    return {
        "comments": {
            "1": [*filler_comments, _publication(), _claim()],
            "2": [
                _publication(seat="Janus Reviewer 2", token=TOKEN2),
                _claim(seat="Janus Reviewer 2", token=TOKEN2),
            ],
        },
        "reviews": {
            "1": [*filler_reviews, _review()],
            "2": [second_seat],
        },
    }


def test_a_claim_and_verdict_on_page_two_still_bind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``?per_page=100`` alone hides page two as "no seat" (#413 F3).

    Past the first page, a second dispatcher token is invisible, so the
    ``seat_token`` refusal never fires and a correctly bound T3 PASS is refused.
    The fix reuses the paginated helpers the required gates already own.
    """

    import merge_gate
    import review_gate

    payloads = _paged_payloads()

    def page_of(path: str) -> str:
        return "2" if "page=2" in path else "1"

    def serve(path: str) -> Any:
        if "/reviews" in path:
            return payloads["reviews"][page_of(path)]
        if "/comments" in path:
            return payloads["comments"][page_of(path)]
        raise AssertionError(f"unexpected API path: {path}")

    def fake_pr_api(repo: str, path: str) -> Any:
        assert repo == "owner/repo", path
        if path == "/pulls/1":
            return _pr(["risk:T3"])
        return serve(path)

    def fake_gate_api(path: str) -> Any:
        return serve(path)

    monkeypatch.setattr(_checker, "_api", fake_pr_api)
    monkeypatch.setattr(review_gate, "_api", fake_gate_api)
    monkeypatch.setattr(merge_gate, "_api", fake_gate_api)
    monkeypatch.setattr(_checker, "security_row_failures", lambda *a, **k: [])
    monkeypatch.setattr(
        _checker,
        "read_required_contexts",
        lambda *a, **k: (["tests-ok"], {"tests-ok"}),
    )
    monkeypatch.setattr(_checker, "read_fence_provenance", lambda *a, **k: ([], []))

    assert _checker.main(["owner/repo", "1"]) == 0, capsys.readouterr().out
    assert "MERGE OK" in capsys.readouterr().out


class _FakeResponse:
    """The one method ``_api`` uses: ``read()`` inside a ``with`` block."""

    def __init__(self, payload: Any) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _serve_over_http(seen: list[str]) -> Any:
    """A ``urlopen`` stand-in that records the repo the real ``_api`` asked for.

    The three ``_api`` functions stay real, so this exercises the ``GH_REPO``
    read inside ``merge_gate._reviews``/``review_gate._issue_comments`` — the
    part the other ``main()`` test stubs away.
    """

    def urlopen(request: Any, timeout: Any = None) -> _FakeResponse:
        url = request.full_url
        seen.append(url)
        assert url.startswith("https://api.github.com/repos/owner/repo/"), url
        path = url.split("/repos/owner/repo", 1)[1]
        if path == "/pulls/1":
            return _FakeResponse(_pr())
        if "/reviews" in path or "/comments" in path:
            return _FakeResponse([])
        raise AssertionError(f"unexpected API url: {url}")

    return urlopen


def test_main_sets_gh_repo_before_reading_anything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The documented hand run works in a clean environment (#413 B1).

    ``merge_gate._reviews`` and ``review_gate._issue_comments`` read ``GH_REPO``
    from the environment, so ``check-verdict.py owner/repo 1`` used to raise
    ``KeyError: 'GH_REPO'`` instead of a ``DO NOT MERGE`` line.
    """

    seen: list[str] = []
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.setenv("GH_TOKEN", "token-for-the-fake")
    monkeypatch.setattr(urllib.request, "urlopen", _serve_over_http(seen))
    monkeypatch.setattr(_checker, "security_row_failures", lambda *a, **k: [])
    monkeypatch.setattr(
        _checker,
        "read_required_contexts",
        lambda *a, **k: (["tests-ok"], {"tests-ok"}),
    )
    monkeypatch.setattr(_checker, "read_fence_provenance", lambda *a, **k: ([], []))

    assert _checker.main(["owner/repo", "1"]) == 1
    out = capsys.readouterr().out
    assert "DO NOT MERGE: no review by HugoXK-bot on this PR" in out, out
    assert os.environ["GH_REPO"] == "owner/repo"
    assert len(seen) == 3, seen  # the PR, then one empty page per collection


def test_main_overrides_a_stale_gh_repo_in_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leftover ``GH_REPO`` must not decide which repo is read (#413 B1).

    ``setdefault`` would keep a wrong value and silently check another
    repository's PR, so the argument has to win by assignment.
    """

    seen: list[str] = []
    monkeypatch.setenv("GH_REPO", "someone/else")
    monkeypatch.setenv("GH_TOKEN", "token-for-the-fake")
    monkeypatch.setattr(urllib.request, "urlopen", _serve_over_http(seen))
    monkeypatch.setattr(_checker, "security_row_failures", lambda *a, **k: [])
    monkeypatch.setattr(
        _checker,
        "read_required_contexts",
        lambda *a, **k: (["tests-ok"], {"tests-ok"}),
    )
    monkeypatch.setattr(_checker, "read_fence_provenance", lambda *a, **k: ([], []))

    assert _checker.main(["owner/repo", "1"]) == 1
    assert os.environ["GH_REPO"] == "owner/repo"
    assert seen and all("/repos/owner/repo/" in url for url in seen), seen


def _ruleset_payload(integration: Any) -> dict[str, Any]:
    """The real fence ruleset, with the ``integration_id`` under test.

    ``28843012`` is the live ruleset; its row carries no ``integration_id``
    today, which is the bug this card fixes rather than a fixture choice.
    """

    row: dict[str, Any] = {"context": "chief-merge-authorization"}
    if integration is not None:
        row["integration_id"] = integration
    else:
        row["integration_id"] = None
    return {
        "id": 28843012,
        "enforcement": "active",
        "target": "branch",
        "conditions": {"ref_name": {"include": ["~default_branch"]}},
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [row]},
            }
        ],
    }


def _fence_status(login: str, kind: str) -> dict[str, Any]:
    return {
        "statuses": [
            {
                "context": "chief-merge-authorization",
                "state": "success",
                "creator": {"login": login, "type": kind},
            }
        ]
    }


def _run_with_fence(
    monkeypatch: pytest.MonkeyPatch,
    ruleset: dict[str, Any],
    statuses: dict[str, Any],
) -> int:
    """Run ``main`` with a bound PASS and only the fence in question.

    Everything else the checker reads is stubbed to a mergeable answer, so the
    exit code is decided by the fence provenance alone.
    """

    import merge_gate
    import review_gate

    def fake_api(repo: str, path: str) -> Any:
        assert repo == "owner/repo", path
        if path == "/pulls/1":
            return _pr()
        if path == "/rulesets":
            return [ruleset]
        if path.startswith("/rulesets/"):
            return ruleset
        if path.startswith("/commits/"):
            return statuses
        raise AssertionError(f"unexpected API path: {path}")

    monkeypatch.setattr(_checker, "_api", fake_api)
    monkeypatch.setattr(merge_gate, "_reviews", lambda *a, **k: [_review()])
    monkeypatch.setattr(
        review_gate, "_issue_comments", lambda *a, **k: [_claim(), _publication()]
    )
    monkeypatch.setattr(_checker, "security_row_failures", lambda *a, **k: [])
    monkeypatch.setattr(
        _checker,
        "read_required_contexts",
        lambda *a, **k: (
            ["chief-merge-authorization"],
            {"chief-merge-authorization"},
        ),
    )
    return _checker.main(["owner/repo", "1"])


def test_fence_status_from_a_user_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC2: a success posted by a user account is "open the fence yourself" (#607).

    The context is present and green, so ``missing_contexts`` is satisfied. The
    only thing wrong with it is who posted it, and no existing check looks.
    """

    rc = _run_with_fence(
        monkeypatch,
        _ruleset_payload(3114938),
        _fence_status("HugoXK", "User"),
    )
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "chief-merge-authorization" in out, out
    assert "HugoXK" in out, out
    assert "not by the GitHub App integration 3114938" in out, out


def test_fence_status_from_the_authorizing_app_passes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC2, other half: a status from the ruleset's app still merges."""

    rc = _run_with_fence(
        monkeypatch,
        _ruleset_payload(3114938),
        _fence_status("chief-merge[bot]", "Bot"),
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "MERGE OK" in out, out


def test_fence_without_integration_id_warns_and_merges(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC3 (amended, #609 ``(b)``): an unbound fence warns and does not refuse.

    Today's live ruleset 28843012 is this shape, so refusing here would stop
    every merge on the repository while naming a repository setting the gate
    cannot fix. The warning still says what is not proven and names the ruleset,
    and it must not read like the missing-context refusal: the status *is* there.
    """

    rc = _run_with_fence(
        monkeypatch,
        _ruleset_payload(None),
        _fence_status("chief-merge[bot]", "Bot"),
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "MERGE OK" in out, out
    assert "WARNING" in out, out
    assert "28843012" in out, out
    assert "chief-merge-authorization" in out, out
    assert "provenance cannot be proven" in out, out
    assert "has no check run or status at" not in out, out
    assert "DO NOT MERGE" not in out, out


def test_an_unbound_fence_accepts_any_poster_because_it_cannot_tell(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The cost of the warning, pinned instead of implied.

    With no ``integration_id`` the payload carries no app id to compare against,
    so a user-posted success merges. This test exists so a later change cannot
    quietly read as "provenance is checked everywhere"; the warning is the only
    signal that it was not.
    """

    rc = _run_with_fence(
        monkeypatch,
        _ruleset_payload(None),
        _fence_status("HugoXK", "User"),
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "WARNING" in out and "28843012" in out, out


def test_a_token_that_matches_no_claim_quotes_the_reason() -> None:
    """The seat refusal carries ``seat_token.verify``'s detail (#413 F3).

    A bare "found 0" leaves the operator to guess whether the claim is missing,
    bound to another head, or hashed from a different token.
    """

    reasons = evaluate(
        _pr(["risk:T1"]),
        [_review()],
        [_claim(seat="Janus Reviewer 2", token=TOKEN2)],
        ["risk:T1"],
        HEAD,
    )
    assert any("Seat-token does not match" in reason for reason in reasons), reasons


# --- a claim taken after the verdict does not bind it (#545) ---------------
#
# A claim says "I am taking this seat", a verdict says "I am done". Until this
# card the gate compared hashes only, so a PASS whose claim was posted
# afterwards was byte-identical to one whose claim came first — the `#506`
# shape, where the claim landed 77 seconds after the review it authorized.


def test_a_claim_one_second_after_the_verdict_is_refused() -> None:
    reasons = evaluate(
        _pr(),
        [_review(submitted_at="2026-12-05T01:00:00Z")],
        [_claim(created_at="2026-12-05T01:00:01Z")],
        ["risk:T1"],
        HEAD,
    )
    joined = " ".join(reasons)
    assert "after the verdict" in joined, reasons
    # Both instants travel with the refusal: an operator has to know which
    # comment to re-post, not just that something is late.
    assert "2026-12-05T01:00:01Z" in joined, reasons
    assert "2026-12-05T01:00:00Z" in joined, reasons


def test_a_claim_in_the_same_second_as_the_verdict_binds() -> None:
    """GitHub timestamps are whole seconds; the tie rule is "not later"."""

    reasons = evaluate(
        _pr(),
        [_review(submitted_at="2026-12-05T01:00:00Z")],
        [_claim(created_at="2026-12-05T01:00:00Z"), _publication()],
        ["risk:T1"],
        HEAD,
    )
    assert reasons == [], reasons


def test_a_claim_one_second_before_the_verdict_binds() -> None:
    reasons = evaluate(
        _pr(),
        [_review(submitted_at="2026-12-05T01:00:00Z")],
        [_claim(created_at="2026-12-05T00:59:59Z"), _publication()],
        ["risk:T1"],
        HEAD,
    )
    assert reasons == [], reasons


def test_a_claim_without_a_time_from_a_real_login_is_refused() -> None:
    """Unknown is not "early enough": the API always reports created_at."""

    reasons = evaluate(
        _pr(),
        [_review(submitted_at="2026-12-05T01:00:00Z")],
        [_claim(created_at=None)],
        ["risk:T1"],
        HEAD,
    )
    joined = " ".join(reasons)
    assert "no created_at" in joined, reasons
    assert "cannot tell whether it predates" in joined, reasons


def test_the_operator_bare_body_path_still_binds() -> None:
    """Files have no comment time; that path is exempt and stays usable."""

    body = (
        f"claim: Janus Reviewer 1 at {HEAD}\n"
        f"Seat-token-sha256: {hashlib.sha256(TOKEN.encode('ascii')).hexdigest()}"
    )
    seat, detail = seat_token.verify([body], PASS_BODY, HEAD)
    assert seat == "Janus Reviewer 1", detail


# --- #557 AC4: the token/claim comparison, pinned in both directions -------


def test_a_planted_token_mismatch_names_both_digests_and_keeps_the_preimage_out() -> None:
    """The anchor is ``seat_token.verify`` (``hashlib.sha256`` over the token
    compared with the claim's ``Seat-token-sha256``), reached from
    ``check-verdict.py`` and from ``scripts/merge-pr.sh`` before ``gh pr merge``.

    The refusal has to be recomputable by the operator: it prints the digest the
    verdict hashes to and the digest the claim carries, while the 32-hex token
    itself never enters the output.
    """

    verdict_digest = hashlib.sha256(TOKEN.encode("ascii")).hexdigest()
    claim_digest = hashlib.sha256(TOKEN2.encode("ascii")).hexdigest()

    reasons = evaluate(
        _pr(["risk:T1"]), [_review()], [_claim(token=TOKEN2)], ["risk:T1"], HEAD
    )
    joined = " ".join(reasons)

    assert "Seat-token does not match" in joined, reasons
    assert verdict_digest in joined, reasons
    assert claim_digest in joined, reasons
    assert TOKEN not in joined, reasons
    assert TOKEN2 not in joined, reasons


def test_a_matching_token_and_claim_bind_the_pass() -> None:
    reasons = evaluate(
        _pr(["risk:T1"]),
        [_review()],
        [_claim(token=TOKEN), _publication()],
        ["risk:T1"],
        HEAD,
    )

    assert reasons == [], reasons


# --- #565: two live verdicts by one seat at the same head -----------------


def test_two_live_verdicts_by_one_seat_are_refused_naming_both() -> None:
    """#507's shape: the checker read only the newest and saw one PASS.

    Duplicate PASSes at a head are ambiguous (which one is the verdict the merge
    record cites?), so the refusal names every live review id and says how to
    dismiss the older one.
    """

    reviews = [
        _review(review_id=11, submitted_at="2026-12-05T01:00:00Z"),
        _review(review_id=12, submitted_at="2026-12-05T02:00:00Z"),
    ]
    reasons = evaluate(
        _pr(["risk:T1"]), reviews, [_claim(), _publication()], ["risk:T1"], HEAD
    )

    assert any(
        "2 live verdicts" in reason
        and "review 11" in reason
        and "review 12" in reason
        for reason in reasons
    ), reasons


def test_a_dismissed_older_verdict_does_not_count_against_the_new_one() -> None:
    """Dismissing the superseded PASS is the mechanical evidence it was replaced.

    Without this exemption a reviewer could never post a second PASS at the same
    head, and every PR re-reviewed after a dismissal would be stuck.
    """

    reviews = [
        _review(
            review_id=11,
            state="DISMISSED",
            submitted_at="2026-12-05T01:00:00Z",
        ),
        _review(review_id=12, submitted_at="2026-12-05T02:00:00Z"),
    ]

    assert (
        evaluate(
            _pr(["risk:T1"]), reviews, [_claim(), _publication()], ["risk:T1"], HEAD
        )
        == []
    )


# --- #567: protection and rulesets are a union ----------------------------


def _ruleset(context: str, *, enforcement: str = "active") -> dict[str, Any]:
    return {
        "id": 7,
        "target": "branch",
        "enforcement": enforcement,
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"]}},
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": context}]},
            }
        ],
    }


def test_a_ruleset_context_is_required_even_when_protection_is_read() -> None:
    """``chief-merge-authorization`` lives only in the ruleset (#567)."""

    protection = {"required_status_checks": {"contexts": ["tests-ok", "docs-ok"]}}
    required = _checker.required_contexts(protection, [_ruleset("chief-merge-authorization")])

    assert required == ["tests-ok", "docs-ok", "chief-merge-authorization"]
    assert _checker.missing_contexts(required, {"tests-ok", "docs-ok"}) == [
        "chief-merge-authorization"
    ]


def test_an_inactive_ruleset_context_is_not_required() -> None:
    required = _checker.required_contexts({}, [_ruleset("chief-merge-authorization", enforcement="disabled")])

    assert required == []


def test_read_required_contexts_fetches_a_ruleset_listed_without_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list endpoint omits ``rules``, so the detail must be fetched by id."""

    seen: list[str] = []

    def fake_api(repo: str, path: str) -> Any:
        seen.append(path)
        assert repo == "owner/repo", repo
        if path == "/branches/main/protection":
            return {"required_status_checks": {"contexts": ["tests-ok"]}}
        if path == "/rulesets":
            return [
                {
                    "id": 7,
                    "target": "branch",
                    "enforcement": "active",
                    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"]}},
                }
            ]
        if path == "/rulesets/7":
            return _ruleset("chief-merge-authorization")
        if path.startswith("/commits/") and "check-runs" in path:
            return {"check_runs": [{"name": "tests-ok"}]}
        if path.startswith("/commits/") and "/status" in path:
            return {"state": "success", "statuses": []}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(_checker, "_api", fake_api)
    required, present = _checker.read_required_contexts("owner/repo", HEAD)

    assert required == ["tests-ok", "chief-merge-authorization"]
    assert present == {"tests-ok"}
    assert "/rulesets/7" in seen


def test_a_context_reported_only_as_a_commit_status_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``chief-merge-authorization`` is a status, not a check run (#559 R1).

    At ``f291b2fe``/``892d15cd``/``83f3a477`` the context sits in
    ``/commits/<head>/status`` and has no check run. Reading ``/check-runs``
    alone called it missing, so ``merge-pr.sh`` would have refused every PR
    even after Chief signed.
    """

    def fake_api(repo: str, path: str) -> Any:
        assert repo == "owner/repo", repo
        if path == "/branches/main/protection":
            return {"required_status_checks": {"contexts": ["tests-ok"]}}
        if path == "/rulesets":
            return [_ruleset("chief-merge-authorization")]
        if path.endswith("/check-runs?per_page=100"):
            return {"check_runs": [{"name": "tests-ok"}]}
        if path.endswith("/status?per_page=100"):
            return {
                "state": "success",
                "statuses": [
                    {"context": "chief-merge-authorization", "state": "success"}
                ],
            }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(_checker, "_api", fake_api)
    required, present = _checker.read_required_contexts("owner/repo", HEAD)

    assert required == ["tests-ok", "chief-merge-authorization"]
    assert present == {"tests-ok", "chief-merge-authorization"}
    assert _checker.missing_contexts(required, present) == []


def _context_server(seen: list[str]) -> Any:
    """Serve the PR, the review, the claim and a ruleset-only missing context."""

    def urlopen(request: Any, timeout: Any = None) -> _FakeResponse:
        url = request.full_url
        seen.append(url)
        assert url.startswith("https://api.github.com/repos/owner/repo/"), url
        path = url.split("/repos/owner/repo", 1)[1]
        if path == "/pulls/1":
            return _FakeResponse(_pr(["risk:T1"]))
        if "/reviews" in path:
            return _FakeResponse([_review()])
        if "/comments" in path:
            return _FakeResponse([_claim()])
        if path.startswith("/branches/main/protection"):
            return _FakeResponse(
                {"required_status_checks": {"contexts": ["tests-ok"]}}
            )
        if path.startswith("/rulesets"):
            return _FakeResponse([_ruleset("chief-merge-authorization")])
        if "check-runs" in path:
            return _FakeResponse({"check_runs": [{"name": "tests-ok"}]})
        if path.endswith("/status?per_page=100"):
            return _FakeResponse({"state": "pending", "statuses": []})
        raise AssertionError(f"unexpected API url: {url}")

    return urlopen


def test_main_refuses_a_missing_required_context_by_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusal names the context, so the operator knows what did not run."""

    seen: list[str] = []
    monkeypatch.setenv("GH_REPO", "owner/repo")
    monkeypatch.setenv("GH_TOKEN", "token-for-the-fake")
    monkeypatch.setattr(urllib.request, "urlopen", _context_server(seen))
    monkeypatch.setattr(_checker, "security_row_failures", lambda *a, **k: [])

    assert _checker.main(["owner/repo", "1"]) == 1
    out = capsys.readouterr().out
    assert (
        f"required context 'chief-merge-authorization' has no check run or status at {HEAD}"
        in out
    ), out
    assert "MERGE OK" not in out


# --- #651: an empty REST bucket is not a permission failure -----------------

#: A fixed epoch so the rendered reset instant never depends on the run date.
RATE_LIMIT_RESET = 1765153607
RATE_LIMIT_RESET_ISO = datetime.fromtimestamp(
    RATE_LIMIT_RESET, timezone.utc
).strftime("%Y-%m-%dT%H:%M:%SZ")


def _http_error(
    url: str = "https://api.github.com/repos/owner/repo/pulls/1",
    *,
    code: int = 403,
    headers: dict[str, str] | None = None,
    message: str = "API rate limit exceeded for user ID 1234567.",
) -> urllib.error.HTTPError:
    import io

    return urllib.error.HTTPError(
        url,
        code,
        "Forbidden",
        headers or {},
        io.BytesIO(json.dumps({"message": message}).encode()),
    )


def test_api_rate_limit_is_named_as_quota(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A quota 403 names the rate limit and the reset, not ``403: Forbidden``."""

    def urlopen(request: Any, timeout: Any = None) -> Any:
        raise _http_error(
            request.full_url,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(RATE_LIMIT_RESET),
            },
        )

    monkeypatch.setenv("GH_TOKEN", "token-for-the-fake")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert _checker.main(["owner/repo", "1"]) == 1
    out = capsys.readouterr().out
    assert "rate limit" in out.lower(), out
    assert RATE_LIMIT_RESET_ISO in out, out
    assert "has no check run or status" not in out


def test_required_contexts_rate_limit_is_named_as_quota(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The context read reports the same quota, under its own refusal prefix."""

    def urlopen(request: Any, timeout: Any = None) -> Any:
        path = request.full_url.split("/repos/owner/repo", 1)[1]
        if path == "/pulls/1":
            return _FakeResponse(_pr(["risk:T1"]))
        if "check-runs" in path:
            raise _http_error(
                request.full_url,
                headers={
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(RATE_LIMIT_RESET),
                },
            )
        if path.startswith("/branches/main/protection") or path.startswith("/rulesets"):
            raise _http_error(request.full_url, code=404, message="Not Found")
        raise AssertionError(f"unexpected API url: {request.full_url}")

    monkeypatch.setenv("GH_TOKEN", "token-for-the-fake")
    monkeypatch.setenv("GH_REPO", "owner/repo")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(_checker.merge_gate, "_reviews", lambda *a, **k: [])
    monkeypatch.setattr(_checker.review_gate, "_issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(_checker, "security_row_failures", lambda *a, **k: [])

    assert _checker.main(["owner/repo", "1"]) == 1
    out = capsys.readouterr().out
    assert f"DO NOT MERGE: cannot read the required contexts for owner/repo@{HEAD[:12]}" in out
    assert "rate limit" in out.lower(), out
    assert RATE_LIMIT_RESET_ISO in out, out
    assert "403: Forbidden" not in out


def test_api_forbidden_names_the_api_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-quota 403 keeps the API's own words and is not called a quota."""

    def urlopen(request: Any, timeout: Any = None) -> Any:
        raise _http_error(
            request.full_url, message="Resource not accessible by integration"
        )

    monkeypatch.setenv("GH_TOKEN", "token-for-the-fake")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert _checker.main(["owner/repo", "1"]) == 1
    out = capsys.readouterr().out
    assert "Resource not accessible by integration" in out, out
    assert "rate limit" not in out.lower(), out

# --- #656: the mint point ----------------------------------------------------
# sha256 is not invertible, so a claim minted before a seat published its digest
# can never be satisfied; #652/#653's live digests are the fixtures.

MINT_HEAD = "958458e98e97a85d7bc272c7d522573022c8e915"  # #652's head
OLD_HEAD = "14015cfbd19555ab8255c64c374a04471bfbf75f"  # #653's head
DIGEST_652 = "e51b748d3381b2f0281b71899286296bfad25979933068bf4f29f30024877041"
DIGEST_653 = "7db0c8b4077baa2736df63995f13cdb7b836e2e94af3e687a700f274cbc8375b"
MINT_SEAT = "Janus Reviewer 1"


#: #652 comment 7469280566, verbatim in shape: prose first, the digest in a
#: fenced mint template and in prose, the head only in the fenced claim line, the
#: seat in the trailer. A publication is not a claim, and the old parser refused
#: exactly this comment.
REAL_652_PUBLICATION = (
    "**Seat digest for Janus Reviewer 1 — this is not a claim and binds nothing.** "
    "The live claim `7469191812` carries `Seat-token-sha256: ff25d238…`, a digest "
    "for which no seat published a preimage: sha256 cannot be inverted.\n\n"
    "Janus Lead: delete `7469191812`, then mint\n\n"
    "```\n"
    "claim: Janus Reviewer 1 at {head}\n"
    "Seat-token-sha256: {digest}\n"
    "```\n\n"
    "I hold the 32-hex token whose sha256 is `{digest}` and will submit the "
    "verdict carrying it as one bare `Seat-token:` line.\n\n"
    "Written-by: Janus Reviewer 1"
)


def _published(
    login="HugoXK-bot", head=MINT_HEAD, digest=DIGEST_652, cid=7469280566
):
    """The real #652 publication, with the account and head under test."""

    return [
        {
            "id": cid,
            "login": login,
            "created_at": "2026-12-07T01:52:31Z",
            "body": REAL_652_PUBLICATION.format(head=head, digest=digest),
        }
    ]


def _mint(tmp_path, comments, *, head=MINT_HEAD, digest=DIGEST_652, session=None):
    path = tmp_path / "mint-comments.json"
    path.write_text(json.dumps(comments), encoding="utf-8")
    argv = [sys.executable, str(ROOT / ".github" / "scripts" / "seat_token.py"), "mint",
            "--head", head, "--seat", MINT_SEAT, "--digest", digest, "--comments", str(path)]
    if session is not None:
        argv += ["--session", session]
    return subprocess.run(argv, capture_output=True, text=True, cwd=ROOT)


#: AC1/AC5/AC6: a seat-published digest or no claim, never a printed `claim:`
#: line. Only the review account publishes; the live claim comments are the
#: dispatcher's hand-typed rows.
MINT_REFUSALS = [
    ("empty", [], MINT_HEAD),
    ("dispatcher", _published(login="HugoXK"), MINT_HEAD),
    ("stranger", _published(login="passer-by"), MINT_HEAD),
    (
        "hand-typed-652",
        [{"id": 7467177925, "login": "HugoXK", "body": f"claim: {MINT_SEAT} at {MINT_HEAD}\nSeat-token-sha256: {DIGEST_652}\n"}],
        MINT_HEAD,
    ),
    (
        "hand-typed-653",
        [{"id": 7467190617, "login": "HugoXK", "body": f"claim: {MINT_SEAT} at {OLD_HEAD}\nSeat-token-sha256: {DIGEST_653}\n"}],
        OLD_HEAD,
    ),
]


@pytest.mark.parametrize(("label", "comments", "head"), MINT_REFUSALS)
def test_mint_refuses_without_a_seat_published_digest(tmp_path, label, comments, head):
    result = _mint(tmp_path, comments, head=head)
    assert result.returncode == 1, (label, result)
    assert "no seat-published digest at this head" in result.stderr, (label, result.stderr)
    assert head in result.stderr and not any(
        line.startswith("claim:") for line in result.stdout.splitlines()
    )


REAL_PUBLICATION = (
    "**Addressed** — re-reviewed at `{short}`, now **PASS**. Seat-token-sha256: `{digest}`\n\n"
    "```\n$ uv run pytest -q tests/test_asof_manifest.py\n43 passed\n```\n\n"
    "Written-by: Janus Reviewer 1\n"
)


def test_mint_reads_a_digest_the_way_a_seat_publishes_one(tmp_path):
    """The live #671 shape: prose first, short head, digest mid-line, trailer seat."""

    body = REAL_PUBLICATION.format(short=MINT_HEAD[:8], digest=DIGEST_652)
    result = _mint(tmp_path, [{"id": 7480560567, "login": "HugoXK-bot", "body": body}])
    assert result.returncode == 0, result.stderr
    claim, error = seat_token.parse_claim(result.stdout, author="HugoXK")
    assert error is None and claim.head == MINT_HEAD and claim.token_sha256 == DIGEST_652


def test_a_digest_that_names_no_head_publishes_nothing(tmp_path):
    """The digest is evidence only when the comment also names the head."""

    body = f"Seat-token-sha256: {DIGEST_652}\n\nWritten-by: Janus Reviewer 1\n"
    result = _mint(tmp_path, [{"id": 4, "login": "HugoXK-bot", "body": body}])
    assert result.returncode == 1, result
    assert "no seat-published digest" in result.stderr, result.stderr


def test_mint_accepts_a_prose_first_publication(tmp_path):
    """Prose first, digest on a bare line, head in the prose: accepted."""

    body = (
        f"Seat digest for {MINT_SEAT} — this is not a claim and binds nothing.\n"
        f"The head is {MINT_HEAD}.\n"
        f"Seat-token-sha256: {DIGEST_652}\n"
    )
    result = _mint(tmp_path, [{"id": 5, "login": "HugoXK-bot", "body": body}])
    assert result.returncode == 0, result.stderr
    claim, error = seat_token.parse_claim(result.stdout, author="HugoXK")
    assert error is None
    assert (claim.seat, claim.head, claim.token_sha256) == (
        MINT_SEAT,
        MINT_HEAD,
        DIGEST_652,
    ), result.stdout


def test_mint_accepts_the_live_652_publication(tmp_path):
    """The prose-first #652 shape, digest in a fence, head in its claim line."""

    result = _mint(tmp_path, _published())
    assert result.returncode == 0, result.stderr
    claim, error = seat_token.parse_claim(result.stdout, author="HugoXK")
    assert error is None
    assert (claim.seat, claim.head, claim.token_sha256) == (
        MINT_SEAT,
        MINT_HEAD,
        DIGEST_652,
    ), result.stdout


def test_mint_refuses_a_digest_published_by_the_dispatcher(tmp_path):
    """Only the review account publishes; the dispatcher's row is not evidence."""

    result = _mint(tmp_path, _published(login="HugoXK"))
    assert result.returncode == 1, result
    assert "no seat-published digest at this head" in result.stderr, result.stderr
    assert "review account (HugoXK-bot)" in result.stderr, result.stderr
    assert "HugoXK published a digest" in result.stderr, result.stderr


def test_mint_refuses_a_digest_published_for_another_head(tmp_path):
    result = _mint(
        tmp_path, _published(head=OLD_HEAD, digest=DIGEST_653), head=MINT_HEAD
    )
    assert result.returncode == 1, result
    assert MINT_HEAD in result.stderr and OLD_HEAD in result.stderr, result.stderr


def test_mint_refuses_two_publications_of_different_digests(tmp_path):
    """Duplicates are refused, not resolved by picking one."""

    comments = [
        *_published(),
        *_published(digest=DIGEST_653, cid=7469280567),
    ]
    result = _mint(tmp_path, comments)
    assert result.returncode == 1, result
    assert "duplicate publications" in result.stderr, result.stderr


def test_the_gate_refuses_a_claim_whose_digest_was_never_published() -> None:
    """The wiring proof: a hand-typed claim alone no longer binds a verdict."""

    reasons = evaluate(_pr(["risk:T1"]), [_review()], [_claim()], ["risk:T1"], HEAD)
    joined = " ".join(reasons)
    assert any(
        "was ever published by the review account" in reason for reason in reasons
    ), reasons
    assert "HugoXK-bot" in joined, reasons
    assert "cannot bind a verdict" in joined, reasons


def test_mint_prints_the_claim_the_gate_will_read(tmp_path):
    """AC2: the bytes mint prints are the bytes `parse_claim` accepts."""

    result = _mint(tmp_path, _published())
    assert result.returncode == 0, result
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines[:2] == [f"claim: {MINT_SEAT} at {MINT_HEAD}", f"Seat-token-sha256: {DIGEST_652}"], result.stdout
    claim, error = seat_token.parse_claim(result.stdout, author="HugoXK")
    assert error is None and (claim.seat, claim.head, claim.token_sha256) == (MINT_SEAT, MINT_HEAD, DIGEST_652)
    assert seat_token.parse_claim(_mint(tmp_path, _published(), session="s-1").stdout, author="HugoXK")[0].session == "s-1"


def test_mint_refuses_a_digest_that_is_not_the_one_published_at_this_head(tmp_path):
    """AC3/AC4: a digest is one head and one seat; neither can be swapped."""

    moved = _mint(tmp_path, _published(head=OLD_HEAD, digest=DIGEST_653), head=MINT_HEAD)
    assert moved.returncode == 1 and OLD_HEAD in moved.stderr and MINT_HEAD in moved.stderr
    swapped = _mint(tmp_path, _published(), digest="f" * 64)
    assert swapped.returncode == 1 and DIGEST_652 in swapped.stderr and "f" * 64 in swapped.stderr
    assert "Seat-token:" not in swapped.stdout
