"""Postgres connections for the quoting database.

Uses psycopg with ``prepare_threshold=None`` so the Supabase transaction pooler
(port 6543) does not see prepared statements. Does not set ``search_path``:
citext comparison follows the role default, and a wrong path must stay visible.
"""

from __future__ import annotations

from web.sqlcompat import adapt_sql, with_returning_id


class PgConnection:
    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql: str, params=()):
        text = with_returning_id(adapt_sql(sql))
        if params is None:
            params = ()
        cursor = self._raw.execute(text, params)
        return PgResult(cursor, text)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()


class PgResult:
    def __init__(self, cursor, sql: str):
        self._cursor = cursor
        self.lastrowid = None
        self._pending = None
        if re_returning(sql):
            row = cursor.fetchone()
            if row is not None:
                self.lastrowid = row.get("id")
                self._pending = row

    def fetchone(self):
        if self._pending is not None:
            row, self._pending = self._pending, None
            return row
        return self._cursor.fetchone()

    def fetchall(self):
        rows = []
        if self._pending is not None:
            rows.append(self._pending)
            self._pending = None
        rows.extend(self._cursor.fetchall())
        return rows

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount


def re_returning(sql: str) -> bool:
    head = sql.lstrip().lower()
    return head.startswith("insert") and "returning" in head


def connect_postgres(url: str) -> PgConnection:
    import psycopg
    from psycopg.rows import dict_row

    raw = psycopg.connect(url, prepare_threshold=None, row_factory=dict_row)
    return PgConnection(raw)
