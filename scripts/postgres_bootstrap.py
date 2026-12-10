#!/usr/bin/env python3
"""Emit or apply the v1 Janus schema to Postgres.

The store backend is SQLite, and this card does not change that: it makes the
first migration's DDL runnable on Postgres so an operator can bootstrap a schema
without waiting for the engine work. Only ``MIGRATIONS[0]`` is covered; later
migrations carry SQLite-only ``AUTOINCREMENT``, pragmas and triggers.

Usage::

    python scripts/postgres_bootstrap.py --emit
    python scripts/postgres_bootstrap.py --dsn postgresql://user:pass@host/janus --apply

``--emit`` needs no driver and no network: it writes the statements to stdout.
``--apply`` needs ``psycopg`` and runs every statement in one transaction, so a
failure leaves the database unchanged. The script never prints the DSN.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

from janus.memory.migrations import MIGRATIONS, MIGRATIONS_TABLE  # noqa: E402

#: Only the first migration is portable: v2+ uses SQLite-specific syntax.
PORTABLE_VERSION = 1


def statements() -> list[str]:
    """The v1 DDL as individual statements, without trailing semicolons."""

    migration = MIGRATIONS[0]
    if migration.version != PORTABLE_VERSION:
        raise SystemExit(
            f"error: expected migration {PORTABLE_VERSION}, found {migration.version}"
        )
    body = migration.sql + "\n" + MIGRATIONS_TABLE
    # A bare ";" split is valid only because v1 has no semicolon inside a
    # literal or a comment. A later default value that contains one would be
    # cut in half and fail as a syntax error, so that migration needs a real
    # splitter rather than this one.
    parts = [part.strip() for part in body.split(";")]
    return [part for part in parts if part]


def render() -> str:
    return ";\n".join(statements()) + ";\n"


_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")


def _named_scheme(dsn: str) -> str:
    """The scheme alone: a wrong DSN must never echo its userinfo or password."""

    match = _SCHEME.match(dsn)
    return repr(match.group(1).lower()) if match else "no scheme"


def _apply(dsn: str) -> int:
    if not dsn.startswith("postgresql://"):
        print(
            f"error: unsupported dsn scheme {_named_scheme(dsn)}; "
            "expected postgresql://...",
            file=sys.stderr,
        )
        return 2
    try:
        import psycopg  # type: ignore[import-not-found]
    except ImportError:
        print(
            "error: postgres driver not installed (pip install psycopg); "
            "--emit needs no driver",
            file=sys.stderr,
        )
        return 2

    batch = statements()
    try:
        with psycopg.connect(dsn) as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    for statement in batch:
                        cursor.execute(statement)
    except Exception as exc:  # psycopg's error hierarchy is driver-specific
        # Name the failure but never echo the DSN, which may carry a password.
        print(f"error: postgres apply failed: {exc}", file=sys.stderr)
        return 2
    print(f"applied {len(batch)} statements")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--emit", action="store_true", help="print the SQL and exit")
    mode.add_argument("--apply", action="store_true", help="apply to --dsn")
    parser.add_argument("--dsn", help="postgresql://... DSN, required with --apply")
    args = parser.parse_args(argv)

    if args.emit:
        if args.dsn:
            print("error: --dsn only applies with --apply", file=sys.stderr)
            return 2
        sys.stdout.write(render())
        return 0

    if not args.dsn:
        print("error: --apply requires --dsn", file=sys.stderr)
        return 2
    return _apply(args.dsn)


if __name__ == "__main__":
    raise SystemExit(main())
