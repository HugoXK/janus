#!/usr/bin/env python3
"""Offline check of a published GitHub Release's asset set (#987).

The script reads the JSON payload of ``gh api repos/HugoXK/janus/releases/tags/<tag>``
from ``--file`` or stdin and compares its asset names against the six assets
expected for the tag. It is standard-library only and never calls the network:
the caller fetches the release, the script checks it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TAG = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")


def _version_from_tag(tag: str) -> str:
    if not isinstance(tag, str) or not TAG.match(tag):
        raise ValueError(f"invalid release tag {tag!r}: expected v<semantic version>")
    return tag[1:]


def expected_assets(tag: str) -> tuple[str, ...]:
    """The six asset names a published release for ``tag`` must carry."""

    version = _version_from_tag(tag)
    return (
        f"janus_market-{version}-py3-none-any.whl",
        f"janus_market-{version}.tar.gz",
        f"hugoxk-janus-dsh-{version}.tgz",
        "MANIFEST.json",
        "MANIFEST.sig",
        "SBOM.json",
    )


@dataclass(frozen=True)
class ReleaseCheck:
    ok: bool
    tag: str | None
    missing: tuple[str, ...]
    unexpected: tuple[str, ...]
    errors: tuple[str, ...]
    exit_code: int

    def as_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tag": self.tag,
            "missing": list(self.missing),
            "unexpected": list(self.unexpected),
            "errors": list(self.errors),
        }


def _input_error(tag: str | None, message: str) -> ReleaseCheck:
    return ReleaseCheck(
        ok=False,
        tag=tag,
        missing=(),
        unexpected=(),
        errors=(message,),
        exit_code=2,
    )


def _body_problems(body: str, tag: str, expected: tuple[str, ...], digests: dict[str, str]) -> list[str]:
    lines, problems = body.splitlines(), []
    version = tag.removeprefix("v")
    if not any(line.startswith(f"## [{version}]") for line in lines):
        problems.append(f"release notes lack a ## [{version}] heading at line start")
    header = next((i for i, line in enumerate(lines) if line.strip() == "| artifact | sha256 |"), None)
    if header is None:
        return problems + ["release notes lack the | artifact | sha256 | header line"]
    rows: list[tuple[str, str]] = []
    for line in lines[header + 1 :]:
        stripped = line.strip()
        if not stripped:
            break
        if stripped.startswith("|") and stripped != "| --- | --- |":
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) != 2:
                problems.append(f"malformed digest row: {stripped}")
            else:
                rows.append((cells[0], cells[1]))
    if not rows:
        problems.append("release notes have no digest rows")
    names = [name for name, _ in rows]
    for name, digest in rows:
        if name not in expected:
            problems.append(f"digest row names an unexpected artifact: {name}")
        elif digest != digests[name]:
            problems.append(f"digest mismatch for {name}: body has {digest}, dist has {digests[name]}")
    for name in expected:
        if names.count(name) != 1:
            problems.append(f"expected exactly one digest row for {name}, found {names.count(name)}")
    return problems


def check_release(payload: Any, tag: str | None = None, dist: Path | None = None) -> ReleaseCheck:
    """Check one release JSON payload; return the verdict and exit code.

    ``tag`` overrides the payload's ``tag_name``. With ``dist``, exit 1 also
    covers body/digest-row problems; exit 2 marks invalid payload/tag/dist.
    """

    raw_tag = tag if tag is not None else (
        payload.get("tag_name") if isinstance(payload, dict) else None
    )
    tag_value = raw_tag if isinstance(raw_tag, str) else None

    if not isinstance(payload, dict):
        return _input_error(tag_value, "release payload must be a JSON object")

    assets = payload.get("assets")
    if not isinstance(assets, list):
        return _input_error(tag_value, "release payload has no assets list")

    names: list[str] = []
    for index, asset in enumerate(assets):
        if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
            return _input_error(
                tag_value, f"release asset {index} has no string name"
            )
        names.append(asset["name"])

    try:
        expected = expected_assets(tag_value or "")
    except ValueError as exc:
        return _input_error(tag_value, str(exc))

    missing = tuple(sorted(set(expected) - set(names)))
    unexpected = tuple(sorted(set(names) - set(expected)))
    errors: list[str] = []
    if payload.get("draft"):
        errors.append("release is a draft")
    published_at = payload.get("published_at")
    if not isinstance(published_at, str) or not published_at.strip():
        errors.append("release is not published (published_at is missing or empty)")

    if dist is not None:
        if dist.is_symlink() or not dist.is_dir():
            return _input_error(tag_value, f"--dist is not a plain directory: {dist}")
        digests: dict[str, str] = {}
        for name in expected:
            path = dist / ("python" if name in expected[:2] else "") / name
            if path.is_symlink() or not path.is_file():
                return _input_error(tag_value, f"--dist asset is not a regular file: {path}")
            try:
                digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError as exc:
                return _input_error(tag_value, f"cannot read {path}: {exc}")
        body = payload.get("body")
        errors.extend(
            _body_problems(body if isinstance(body, str) else "", tag_value or "", expected, digests)
        )

    ok = not (missing or unexpected or errors)
    return ReleaseCheck(
        ok=ok,
        tag=tag_value,
        missing=missing,
        unexpected=unexpected,
        errors=tuple(errors),
        exit_code=0 if ok else 1,
    )


def format_text(result: ReleaseCheck) -> str:
    if result.ok:
        return f"ok: release {result.tag} matches the expected asset set"
    lines = [f"::error::{message}" for message in result.errors]
    lines.extend(f"::error::missing: {name}" for name in result.missing)
    lines.extend(f"::error::unexpected: {name}" for name in result.unexpected)
    return "\n".join(lines)


def _print(result: ReleaseCheck, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result.as_json(), sort_keys=True))
    else:
        print(format_text(result))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--file",
        metavar="PATH",
        help="read the release JSON payload from PATH instead of stdin",
    )
    parser.add_argument(
        "--tag",
        default=None,
        metavar="vX.Y.Z",
        help="the release tag; default: the payload's tag_name",
    )
    parser.add_argument("--dist", type=Path, default=None, help="dist directory for body and digest checks")
    parser.add_argument(
        "--json", action="store_true", help="print the verdict as JSON"
    )
    args = parser.parse_args(argv)

    try:
        if args.file is None:
            text = sys.stdin.read()
        else:
            text = Path(args.file).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        result = _input_error(args.tag, f"cannot read release payload: {exc}")
        _print(result, as_json=args.json)
        return result.exit_code

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        result = _input_error(args.tag, f"invalid JSON: {exc}")
        _print(result, as_json=args.json)
        return result.exit_code

    result = check_release(payload, args.tag, args.dist)
    _print(result, as_json=args.json)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
