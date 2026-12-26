"""Apply ``claude/migrations`` to a local or test Postgres.

Cloud Run must not run this. The hosted databases are migrated out of band.
The SQL files are idempotent, so applying them again is safe on a local database.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = ROOT / "claude" / "migrations"


class MigrationRefused(RuntimeError):
    pass


def split_sql(script: str) -> list[str]:
    """Split a script on semicolons, keeping dollar-quoted bodies intact."""

    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(script)
    in_single = False
    dollar: str | None = None
    while i < n:
        if dollar is not None:
            if script.startswith(dollar, i):
                buf.append(dollar)
                i += len(dollar)
                dollar = None
                continue
            buf.append(script[i])
            i += 1
            continue
        if in_single:
            buf.append(script[i])
            if script[i] == "'":
                if i + 1 < n and script[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if script.startswith("--", i):
            nl = script.find("\n", i)
            i = n if nl < 0 else nl + 1
            buf.append("\n")
            continue
        if script[i] == "'":
            in_single = True
            buf.append(script[i])
            i += 1
            continue
        if script[i] == "$":
            tag = re.match(r"\$[A-Za-z0-9_]*\$", script[i:])
            if tag:
                dollar = tag.group(0)
                buf.append(dollar)
                i += len(dollar)
                continue
        if script[i] == ";":
            text = "".join(buf).strip()
            if text:
                statements.append(text)
            buf = []
            i += 1
            continue
        buf.append(script[i])
        i += 1
    text = "".join(buf).strip()
    if text:
        statements.append(text)
    return statements


def apply_migrations(url: str) -> list[str]:
    """Apply every SQL file in order. Refuses on Cloud Run and on non-Postgres URLs."""

    if os.environ.get("K_SERVICE"):
        raise MigrationRefused("Refusing to run migrations on Cloud Run.")
    scheme = (url or "").split(":", 1)[0].lower()
    if scheme not in {"postgres", "postgresql"}:
        raise MigrationRefused("Migrations run only against a Postgres URL.")
    paths = sorted(MIGRATIONS.glob("*.sql"))
    if not paths:
        raise MigrationRefused("No migration files found.")
    import psycopg

    applied: list[str] = []
    with psycopg.connect(url, prepare_threshold=None, autocommit=True) as conn:
        for path in paths:
            for statement in split_sql(path.read_text(encoding="utf-8")):
                conn.execute(statement)
            applied.append(path.name)
    return applied


def _public_error(exc: BaseException) -> str:
    """A failure a person can read. Connection strings and passwords stay out of it."""

    from web.health import classify_db_error

    text = str(exc)
    lowered = text.lower()
    if "://" in text or "password" in lowered or "@" in text:
        return classify_db_error(exc)
    return f"{type(exc).__name__}: {text}"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    url = args[0] if args else os.environ.get("DATABASE_URL", "")
    try:
        names = apply_migrations(url)
    except MigrationRefused as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as exc:
        print(_public_error(exc), file=sys.stderr)
        return 1
    print("Applied " + ", ".join(names))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
