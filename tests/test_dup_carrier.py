"""Contract tests for ``scripts/check_dup_carrier.py`` (#515).

Every test injects a fetcher, so nothing here touches the network or the real
repository: the five rows of the card's test matrix are fixtures shaped like
the two collisions that motivated the card. The default fetcher is exercised
through a monkeypatched ``urlopen``: the HTTPError, timeout, truncated-body,
non-UTF-8 and missing-token paths all have to end at exit 2.
"""

from __future__ import annotations

import http.client
import json
import urllib.error

import pytest

from scripts import check_dup_carrier
from scripts.check_dup_carrier import collisions, main, parse_fixes


def _pull(number: int, body: str) -> dict:
    return {"number": number, "body": body}


def _fetch(*pulls: dict):
    def fetch(repo: str) -> list[dict]:
        assert repo == "HugoXK/janus"
        return list(pulls)

    return fetch


class _FakeResponse:
    """The slice of a ``urlopen`` response ``_get_json`` uses: ``with`` and ``read``."""

    def __init__(self, payload: bytes = b"", error: BaseException | None = None) -> None:
        self._payload = payload
        self._error = error

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def read(self) -> bytes:
        if self._error is not None:
            raise self._error
        return self._payload


def _serve(monkeypatch, *, payload: bytes = b"", read_error: BaseException | None = None):
    """Make ``urlopen`` return a body that is *payload* or raises *read_error* on read."""
    monkeypatch.setenv("GH_TOKEN", "not-used")
    monkeypatch.setattr(
        check_dup_carrier.urllib.request,
        "urlopen",
        lambda request, timeout=None: _FakeResponse(payload, read_error),
    )


_UNSET = object()


def _run(
    capsys, *pulls: dict, extra: tuple[str, ...] = (), fetch=_UNSET
) -> tuple[int, str, str]:
    """Run ``main``; without ``fetch`` the fixtures are served, with it passed through."""
    argv = ["--repo", "HugoXK/janus", *extra]
    status = main(argv, fetch=_fetch(*pulls) if fetch is _UNSET else fetch)
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_one_card_in_two_open_prs_exits_one_with_one_line(capsys) -> None:
    # The #480/#482 shape: two PRs opened 94s apart, both claiming #454.
    status, out, err = _run(
        capsys,
        _pull(480, "Fixes #454\n\nsecurity row"),
        _pull(482, "Fixes #454"),
    )

    assert status == 1
    assert out == "n=480 n=482 fixes=#454\n"
    assert err == ""


def test_clean_set_exits_zero_with_no_output(capsys) -> None:
    status, out, err = _run(
        capsys,
        _pull(1, "Fixes #10"),
        _pull(2, "Fixes #11"),
        _pull(3, "Refs #10"),  # a stacked slice is not a carrier
    )

    assert status == 0
    assert out == ""
    assert err == ""


def test_same_pr_listing_a_card_twice_does_not_collide_with_itself(capsys) -> None:
    status, out, _ = _run(capsys, _pull(7, "Fixes #7 and Fixes #7\n"))

    assert status == 0
    assert out == ""


def test_fixes_is_matched_case_insensitively(capsys) -> None:
    status, out, _ = _run(
        capsys,
        _pull(20, "fixes #42"),
        _pull(21, "FIXES #42"),
        _pull(22, "Fixes #42"),
    )

    assert status == 1
    assert out == "n=20 n=21 n=22 fixes=#42\n"


def test_collisions_are_ordered_by_card_number(capsys) -> None:
    status, out, _ = _run(
        capsys,
        _pull(31, "Fixes #300"),
        _pull(32, "Fixes #300"),
        _pull(41, "Fixes #12"),
        _pull(42, "Fixes #12"),
    )

    assert status == 1
    assert out == "n=41 n=42 fixes=#12\nn=31 n=32 fixes=#300\n"


def test_api_failure_exits_two_and_names_the_status_code(capsys) -> None:
    def failing(repo: str) -> list[dict]:
        raise check_dup_carrier.ApiError("GitHub API 403: Forbidden")

    status, out, err = _run(capsys, fetch=failing)

    assert status == 2
    assert out == ""
    assert "403" in err


def test_unparsable_payload_exits_two(capsys) -> None:
    def broken(repo: str) -> list[dict]:
        raise check_dup_carrier.ApiError("unexpected payload: no 'number' in item 0")

    status, _, err = _run(capsys, fetch=broken)

    assert status == 2
    assert "unexpected payload" in err


def test_empty_repository_exits_zero_with_no_output(capsys) -> None:
    status, out, err = _run(capsys)

    assert status == 0
    assert out == ""
    assert err == ""


def test_json_mode_reports_every_collision(capsys) -> None:
    status, out, _ = _run(
        capsys,
        _pull(480, "Fixes #454"),
        _pull(482, "Fixes #454"),
        _pull(10, "Fixes #9"),
        _pull(11, "Fixes #9"),
        extra=("--json",),
    )

    assert status == 1
    assert json.loads(out) == {
        "collisions": [
            {"cards": [10, 11], "fixes": 9},
            {"cards": [480, 482], "fixes": 454},
        ],
        "prs": 4,
    }


def test_json_mode_on_a_clean_set_is_an_empty_collision_list(capsys) -> None:
    status, out, _ = _run(capsys, _pull(1, "Fixes #1"), extra=("--json",))

    assert status == 0
    assert json.loads(out) == {"collisions": [], "prs": 1}


def test_json_mode_on_api_failure_still_exits_two(capsys) -> None:
    def failing(repo: str) -> list[dict]:
        raise check_dup_carrier.ApiError("GitHub API 500: Server Error")

    status, out, err = _run(capsys, fetch=failing, extra=("--json",))

    assert status == 2
    assert out == ""
    assert "500" in err


def test_help_says_it_is_not_a_gate(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])

    assert excinfo.value.code == 0
    help_text = capsys.readouterr().out
    assert "not" in help_text.lower()
    assert "merge-pr.sh" in help_text
    assert "CI" in help_text


def test_parse_fixes_ignores_refs_and_non_numeric_mentions() -> None:
    body = "Fixes #12\nRefs #13\nsee #14\nFixes #15, #16 and #17\n"

    assert parse_fixes(body) == {12, 15, 16, 17}


def test_parse_fixes_does_not_swallow_a_bare_mention_after_the_run() -> None:
    # The pack format joins cards with commas; "see #99" is prose, not a claim.
    body = "Fixes #12, #13, see #99 for the residual\n"

    assert parse_fixes(body) == {12, 13}


def test_parse_fixes_ignores_fenced_indented_and_commented_examples() -> None:
    # F1: a template or a quoted example must not read as a claim.
    body = (
        "Fixes #1\n"
        "```\nFixes #2\n```\n"
        "~~~markdown\nFixes #3\n~~~\n"
        "    Fixes #4\n"
        "<!-- Fixes #5 -->\n"
        "Fixes #6\n"
    )

    assert parse_fixes(body) == {1, 6}


def test_parse_fixes_reads_the_serial_comma_pack_form() -> None:
    # F2: "Fixes #1, #2, and #3" lost #3 because "and" did not admit a comma.
    assert parse_fixes("Fixes #1, #2, and #3\n") == {1, 2, 3}
    assert parse_fixes("Fixes #1 and #2, and #3\n") == {1, 2, 3}


def test_collisions_helper_accepts_missing_bodies() -> None:
    assert collisions([{"number": 1, "body": None}, {"number": 2}]) == []


def test_collisions_refuses_a_payload_it_cannot_read() -> None:
    with pytest.raises(check_dup_carrier.ApiError):
        collisions([{"number": 1, "body": 42}])
    with pytest.raises(check_dup_carrier.ApiError):
        collisions(["not-an-object"])


def test_default_fetcher_maps_an_http_error_to_exit_two(monkeypatch, capsys) -> None:
    def forbidden(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setenv("GH_TOKEN", "not-used")
    monkeypatch.setattr(check_dup_carrier.urllib.request, "urlopen", forbidden)

    status, out, err = _run(capsys, fetch=None)

    assert status == 2
    assert out == ""
    assert "403" in err


def test_default_fetcher_maps_a_slow_header_to_exit_two(monkeypatch, capsys) -> None:
    # B1: urlopen waiting for headers raises a bare TimeoutError, not URLError.
    def slow_headers(request, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setenv("GH_TOKEN", "not-used")
    monkeypatch.setattr(check_dup_carrier.urllib.request, "urlopen", slow_headers)

    status, out, err = _run(capsys, fetch=None)

    assert status == 2
    assert out == ""
    assert "timed out" in err


def test_default_fetcher_maps_a_slow_body_to_exit_two(monkeypatch, capsys) -> None:
    # B1: the read happens outside urlopen, so its TimeoutError escaped both handlers.
    _serve(monkeypatch, read_error=TimeoutError("timed out"))

    status, out, err = _run(capsys, fetch=None)

    assert status == 2
    assert out == ""
    assert "timed out" in err


def test_default_fetcher_maps_a_truncated_body_to_exit_two(monkeypatch, capsys) -> None:
    # B1b: IncompleteRead is not an OSError, so it needs its own handler.
    _serve(monkeypatch, read_error=http.client.IncompleteRead(b"[]", 10))

    status, out, err = _run(capsys, fetch=None)

    assert status == 2
    assert out == ""
    assert "truncated" in err


def test_default_fetcher_maps_an_invalid_utf8_body_to_exit_two(monkeypatch, capsys) -> None:
    # B1b: .decode() sat outside the JSONDecodeError handler and exited 1.
    _serve(monkeypatch, payload=b"\xff\xfe[]")

    status, out, err = _run(capsys, fetch=None)

    assert status == 2
    assert out == ""
    assert "UTF-8" in err


def test_default_fetcher_refuses_a_missing_token(monkeypatch, capsys) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    status, _, err = _run(capsys, fetch=None)

    assert status == 2
    assert "GH_TOKEN" in err


def test_fetcher_reads_every_page(monkeypatch) -> None:
    first = [{"number": n, "body": ""} for n in range(1, 101)]
    second = [{"number": 101, "body": ""}]

    def fake_get_json(url: str, token: str) -> list[dict]:
        assert token == "not-used"
        return second if "page=2" in url else first

    monkeypatch.setenv("GH_TOKEN", "not-used")
    monkeypatch.setattr(check_dup_carrier, "_get_json", fake_get_json)

    assert len(check_dup_carrier.fetch_open_pulls("HugoXK/janus")) == 101
