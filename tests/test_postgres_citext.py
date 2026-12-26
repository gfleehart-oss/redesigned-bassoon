"""Case-insensitive lookups as quoter_app.

Skipped when DATABASE_URL is unset. This file does not invent a URL and does
not set search_path. Citext operators live in the extensions schema; if the
role's search_path omits that schema, equality becomes case-sensitive (or the
operator is missing) and these assertions fail instead of passing quietly.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytest.importorskip("flask")

_URL = (os.environ.get("DATABASE_URL") or "").strip()

pytestmark = pytest.mark.skipif(
    not _URL,
    reason="DATABASE_URL is not set; Postgres citext lookups were not run",
)


def test_email_customer_and_sku_lookups_ignore_case_as_quoter_app():
    psycopg = pytest.importorskip("psycopg")
    from web.pg import connect_postgres

    del psycopg  # the importorskip is the point; the app connection is what we use
    token = uuid.uuid4().hex
    email = f"Case.User.{token}@WineAndBeerSupply.com"
    customer = f"Acme Wine {token}"
    sku = f"AbC-{token}"
    conn = connect_postgres(_URL)
    try:
        assert conn._raw.prepare_threshold is None
        who = conn.execute("select current_user").fetchone()
        assert who["current_user"] == "quoter_app"
        path = conn.execute("show search_path").fetchone()["search_path"]
        conn.execute(
            "INSERT INTO users (email, name, password_hash, is_admin, created_at) VALUES (?, ?, NULL, 0, ?)",
            (email, "Case User", "t"),
        )
        conn.execute(
            "INSERT INTO customers (name, updated_at, created_at) VALUES (?, ?, ?)",
            (customer, "t", "t"),
        )
        conn.execute(
            "INSERT INTO skus (sku, length_in, width_in, height_in, weight_lb, updated_at) VALUES (?, 1, 1, 1, 1, ?)",
            (sku, "t"),
        )
        found_email = conn.execute("SELECT email FROM users WHERE email = ?", (email.lower(),)).fetchone()
        found_customer = conn.execute(
            "SELECT name FROM customers WHERE name = ?", (customer.lower(),)
        ).fetchone()
        found_sku = conn.execute("SELECT sku FROM skus WHERE sku = ?", (sku.lower(),)).fetchone()
        assert found_email is not None, f"email lookup was case-sensitive; search_path={path!r}"
        assert found_customer is not None, f"customer lookup was case-sensitive; search_path={path!r}"
        assert found_sku is not None, f"SKU lookup was case-sensitive; search_path={path!r}"
        # Same connection, same rows. Dropping extensions from the path must miss.
        # If this lookup still hits, a wrong role search_path would pass the assertions above quietly.
        conn.execute("set search_path to public")
        assert conn.execute("SELECT email FROM users WHERE email = ?", (email.lower(),)).fetchone() is None
        assert conn.execute("SELECT name FROM customers WHERE name = ?", (customer.lower(),)).fetchone() is None
        assert conn.execute("SELECT sku FROM skus WHERE sku = ?", (sku.lower(),)).fetchone() is None
    finally:
        conn.rollback()
        conn.close()
