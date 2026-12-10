#!/usr/bin/env python3
"""Emit or apply the v1 Janus schema to Postgres.

``--emit`` prints the DDL with no driver or network. ``--apply`` needs
``psycopg`` and runs every statement in one transaction. Only ``MIGRATIONS[0]``
is portable: v2+ uses SQLite-only ``AUTOINCREMENT``, pragmas and triggers. The
script never prints the DSN or its password, not even when the driver rejects it.
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

from janus.memory.migrations import MIGRATIONS, MIGRATIONS_TABLE  # noqa: E402

PORTABLE_VERSION = 1


def statements() -> list[str]:
    """The v1 DDL as individual statements, without trailing semicolons."""

    migration = MIGRATIONS[0]
    if migration.version != PORTABLE_VERSION:
        raise SystemExit(f"error: expected migration 1, found {migration.version}")
    # A ";" split is valid only because v1 has no ";" inside a literal or comment.
    body = migration.sql + "\n" + MIGRATIONS_TABLE
    return [part.strip() for part in body.split(";") if part.strip()]


def render() -> str:
    return ";\n".join(statements()) + ";\n"


_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S*")


def _redacted(message: str, dsn: str = "") -> str:
    """Mask the DSN itself, then any quoted or URI-shaped token the driver echoed."""

    text = message.replace(dsn, "<redacted-dsn>") if dsn else message
    text = re.sub(r'"[^"\n]*"', "<redacted>", text)
    return " ".join(_URI.sub("<redacted-uri>", text).split()) or "no detail"


def _apply(dsn: str) -> int:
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

    batch = statements()
    try:
        with psycopg.connect(dsn) as connection, connection.transaction():
            with connection.cursor() as cursor:
                for statement in batch:
                    cursor.execute(statement)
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
