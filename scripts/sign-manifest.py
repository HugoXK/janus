#!/usr/bin/env python3
"""Sign and verify the release manifest in the key-holding job.

The workflow job that declares ``environment: release`` must not run a package
manager or any third-party dependency code: this script imports the standard
library and :mod:`janus.release_sign` only, and that module is itself stdlib-only
(``janus/__init__.py`` carries no imports). The HMAC envelope and the
dist-vs-manifest comparison are therefore the same implementation
``janus release manifest --sign`` and ``janus release verify`` use — the
signature is not reimplemented in YAML.

Exit codes match the CLI: ``2`` for bad input or a missing key (fail closed),
``1`` for a verdict that disagrees with the bytes, ``0`` when the signature
verifies.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from janus.release_sign import (  # noqa: E402  (path set up above)
    ReleaseError,
    read_signing_key,
    validate_expected_tag,
    verify_dist,
    write_signature,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--sig", type=Path, required=True)
    parser.add_argument("--expect-tag", default=None)
    parser.add_argument("--sign", action="store_true")
    args = parser.parse_args(argv)

    if args.expect_tag is not None:
        try:
            validate_expected_tag(args.expect_tag)
        except ReleaseError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    try:
        key = read_signing_key()
        if args.sign:
            write_signature(args.manifest, args.sig, key=key)
        report = verify_dist(
            args.dist,
            args.manifest,
            expect_tag=args.expect_tag,
            signature_path=args.sig,
            key=key,
        )
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not report["ok"]:
        for error in report["errors"]:
            print(f"error: {error}", file=sys.stderr)
        return 1
    print(
        f"ok: {args.sig.name} signs {args.manifest.name} over "
        f"{len(report['artifacts'])} artifacts"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
