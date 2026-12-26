"""Translate the app's SQLite-shaped SQL for Postgres. No connection strings here."""

from __future__ import annotations

import re

# Tables whose insert id the app reads back. skus is keyed by sku, not id.
_ID_TABLES = {"users", "customers", "quotes", "events"}
_INSERT = re.compile(r"^insert\s+into\s+([a-z_]+)\b", re.IGNORECASE)


def adapt_sql(sql: str) -> str:
    """Placeholders, case-folding, and functions. Does not set search_path."""

    text = re.sub(r"\s+COLLATE\s+NOCASE\b", "", sql, flags=re.IGNORECASE)
    text = re.sub(r"\bIFNULL\s*\(", "COALESCE(", text, flags=re.IGNORECASE)
    text = re.sub(r"\bLIKE\b", "ILIKE", text)
    return text.replace("?", "%s")


def with_returning_id(sql: str) -> str:
    """Append ``RETURNING id`` for inserts the app reads with ``lastrowid``."""

    text = sql.strip().rstrip(";").strip()
    match = _INSERT.match(text)
    if match is None or match.group(1).lower() not in _ID_TABLES:
        return text
    if re.search(r"\breturning\b", text, flags=re.IGNORECASE):
        return text
    return text + " RETURNING id"
