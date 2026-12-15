#!/usr/bin/env python3
"""Emit or apply the v1 Janus schema to Postgres.

``--emit`` prints the DDL with no driver or network. ``--apply`` needs
``psycopg`` and runs every statement in one transaction. ``--emit --manifest``
prints a deterministic digest manifest instead of SQL, and ``--verify``
compares the current statements with a checked-in or supplied manifest. Only
``MIGRATIONS[0]`` is portable: v2+ uses SQLite-only ``AUTOINCREMENT``, pragmas
and triggers. The script never prints the DSN or its password, not even when
the driver rejects it.
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

from janus.memory.migrations import MIGRATIONS, MIGRATIONS_TABLE  # noqa: E402

PORTABLE_VERSION = 1

# The statements carry no trailing semicolons; render() adds them.
VECTOR = "CREATE EXTENSION IF NOT EXISTS vector"
EXTENSION_MISSING = (
    "error: extension_missing: vector; run CREATE EXTENSION vector as a superuser"
)
MANIFEST_SCHEMA_VERSION = 1
MANIFEST_HEAD_CHARS = 60
DEFAULT_MANIFEST = Path(__file__).with_name("postgres_v1.manifest.json")


def statements() -> list[str]:
    """The v1 DDL as individual statements, without trailing semicolons."""

    migration = MIGRATIONS[0]
    if migration.version != PORTABLE_VERSION:
        raise SystemExit(f"error: expected migration 1, found {migration.version}")
    # A ";" split is valid only because v1 has no ";" inside a literal or comment.
    body = migration.sql + "\n" + MIGRATIONS_TABLE
    return [part.strip() for part in body.split(";") if part.strip()]


def render(with_vector: bool = False) -> str:
    plan = [VECTOR, *statements()] if with_vector else statements()
    return ";\n".join(plan) + ";\n"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _head(statement: str) -> str:
    """First 60 characters, with newlines collapsed to spaces."""

    return statement.replace("\r", " ").replace("\n", " ")[:MANIFEST_HEAD_CHARS]


def migration_manifest() -> dict:
    """Describe every statement by digest and a short, publishable head."""

    entries = [
        {"index": index, "sha256": _digest(text), "head": _head(text)}
        for index, text in enumerate(statements())
    ]
    body = {"schema_version": MANIFEST_SCHEMA_VERSION, "statements": entries}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return {**body, "manifest_sha256": _digest(canonical)}


def verify_manifest(path: Path) -> int:
    """Compare the current statements with a manifest and name the first drift."""

    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"error: cannot read {path}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(document, dict) or not isinstance(document.get("statements"), list):
        print(f"error: cannot read {path}: not a migration manifest", file=sys.stderr)
        return 2

    actual = migration_manifest()
    if document.get("schema_version") != actual["schema_version"]:
        print(
            "error: schema_version drifted: manifest "
            f"{document.get('schema_version')!r}, current {actual['schema_version']!r}",
            file=sys.stderr,
        )
        return 1
    recorded = document["statements"]
    for index, current in enumerate(actual["statements"]):
        if index >= len(recorded):
            print(f"error: statement {index} is missing: head {current['head']!r}",
                  file=sys.stderr)
            return 1
        entry = recorded[index]
        if not isinstance(entry, dict) or entry.get("sha256") != current["sha256"]:
            head = entry.get("head", "?") if isinstance(entry, dict) else "?"
            print(f"error: statement {index} drifted: head {head!r} != {current['head']!r}",
                  file=sys.stderr)
            return 1
    if len(recorded) > len(actual["statements"]):
        entry = recorded[len(actual["statements"])]
        head = entry.get("head", "?") if isinstance(entry, dict) else "?"
        print(f"error: statement {len(actual['statements'])} is not current: head {head!r}",
              file=sys.stderr)
        return 1
    if document.get("manifest_sha256") != actual["manifest_sha256"]:
        print("error: manifest_sha256 does not cover these statements", file=sys.stderr)
        return 1
    print(f"ok: {len(actual['statements'])} statements match {path}")
    return 0


_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S*")


def _redacted(message: str, dsn: str = "") -> str:
    """Mask the DSN itself, then any quoted or URI-shaped token the driver echoed."""

    text = message.replace(dsn, "<redacted-dsn>") if dsn else message
    text = re.sub(r'"[^"\n]*"', "<redacted>", text)
    return " ".join(_URI.sub("<redacted-uri>", text).split()) or "no detail"


def _apply(dsn: str, with_vector: bool = False) -> int:
    scheme = _SCHEME.match(dsn)
    if not scheme or scheme.group(1).lower() != "postgresql":
        named = repr(scheme.group(1).lower()) if scheme else "no scheme"
        print(
            f"error: unsupported dsn scheme {named}; expected postgresql://...",
            file=sys.stderr,
        )
        return 2
    try:
        import psycopg  # type: ignore[import-not-found]
    except ImportError:
        print("error: postgres driver not installed (pip install psycopg); "
              "--emit needs no driver", file=sys.stderr)
        return 2

    batch = [VECTOR, *statements()] if with_vector else statements()
    try:
        with psycopg.connect(dsn) as connection, connection.transaction():
            with connection.cursor() as cursor:
                for statement in batch:
                    try:
                        cursor.execute(statement)
                    except Exception:
                        # The extension is the one statement an operator's own
                        # privileges can refuse on a healthy server.
                        if statement != VECTOR:
                            raise
                        print(EXTENSION_MISSING, file=sys.stderr)
                        return 2
    except Exception as exc:  # psycopg's error hierarchy is driver-specific
        # Never echo the driver's message raw: it quotes the DSN or the password.
        print(f"error: postgres apply failed: {_redacted(str(exc), dsn)}", file=sys.stderr)
        return 2
    print(f"applied {len(batch)} statements")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--emit", action="store_true", help="print the SQL and exit")
    mode.add_argument("--apply", action="store_true", help="apply to --dsn")
    mode.add_argument(
        "--verify",
        nargs="?",
        const=str(DEFAULT_MANIFEST),
        metavar="MANIFEST",
        help="compare against a manifest (default: the checked-in one)",
    )
    parser.add_argument("--dsn", help="postgresql://... DSN, required with --apply")
    parser.add_argument(
        "--manifest", action="store_true", help="with --emit, print the manifest JSON"
    )
    parser.add_argument(
        "--with-vector", action="store_true", help="prepend CREATE EXTENSION vector"
    )
    args = parser.parse_args(argv)
    if args.manifest and not args.emit:
        print("error: --manifest only applies with --emit", file=sys.stderr)
        return 2
    if args.verify is not None:
        return verify_manifest(Path(args.verify))
    if args.emit:
        if args.dsn:
            print("error: --dsn only applies with --apply", file=sys.stderr)
            return 2
        if args.manifest:
            print(json.dumps(migration_manifest(), separators=(",", ":")))
        else:
            sys.stdout.write(render(args.with_vector))
        return 0
    if not args.dsn:
        print("error: --apply requires --dsn", file=sys.stderr)
        return 2
    return _apply(args.dsn, args.with_vector)


if __name__ == "__main__":
    raise SystemExit(main())
