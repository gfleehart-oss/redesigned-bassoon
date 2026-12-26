"""SQLite storage, or Postgres when DATABASE_URL is set. Every query uses bound parameters."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL,
    password_hash TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    failed_logins INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    created_at TEXT NOT NULL,
    google_sub TEXT UNIQUE,
    last_login_at TEXT,
    can_price INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS skus (
    sku TEXT PRIMARY KEY COLLATE NOCASE,
    name TEXT NOT NULL DEFAULT '',
    length_in REAL,
    width_in REAL,
    height_in REAL,
    weight_lb REAL,
    units_per_case INTEGER,
    cases_per_pallet INTEGER,
    cases_per_layer INTEGER,
    nmfc_class TEXT,
    fragile INTEGER NOT NULL DEFAULT 0,
    stackable INTEGER NOT NULL DEFAULT 1,
    upright_only INTEGER NOT NULL DEFAULT 0,
    orientation TEXT NOT NULL DEFAULT 'yaw_only',
    pallet_length_in REAL,
    pallet_width_in REAL,
    layer_count INTEGER,
    family TEXT,
    cold_chain INTEGER,
    ship_mode TEXT,
    source TEXT,
    source_url TEXT,
    confidence TEXT,
    note TEXT,
    order_by TEXT,
    unit_name TEXT,
    pack_type TEXT,
    min_order_qty INTEGER,
    order_multiple INTEGER,
    partial_pack_ok INTEGER NOT NULL DEFAULT 0,
    updated_by INTEGER REFERENCES users(id),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    company TEXT NOT NULL DEFAULT '',
    contact_name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    line1 TEXT NOT NULL DEFAULT '',
    line2 TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    zip TEXT NOT NULL DEFAULT '',
    accessorials_json TEXT NOT NULL DEFAULT '[]',
    updated_by INTEGER REFERENCES users(id),
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quotes (
    id INTEGER PRIMARY KEY,
    order_number TEXT NOT NULL,
    order_kind TEXT NOT NULL,
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    origin_zip TEXT NOT NULL,
    dest_zip TEXT NOT NULL,
    lines_json TEXT NOT NULL,
    plan_choice TEXT,
    plan_json TEXT,
    accessorials_json TEXT,
    pickup_date TEXT,
    rates_json TEXT,
    selected_json TEXT,
    booking_json TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    version INTEGER NOT NULL DEFAULT 0,
    customer_id INTEGER,
    reefer INTEGER NOT NULL DEFAULT 0,
    wbs_region TEXT,
    pallet_edits_json TEXT,
    versions_json TEXT,
    can_split_json TEXT
);
CREATE TABLE IF NOT EXISTS cigo_links (
    job_id TEXT PRIMARY KEY,
    quote_id INTEGER NOT NULL REFERENCES quotes(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cigo_route_state (
    quote_id INTEGER PRIMARY KEY REFERENCES quotes(id),
    itinerary_id TEXT,
    route_date TEXT,
    truck TEXT,
    position INTEGER,
    stop_count INTEGER,
    removed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cigo_webhook_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    body TEXT NOT NULL,
    matched INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cigo_webhook_seen (
    signature TEXT PRIMARY KEY,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calendar_events (
    quote_id INTEGER PRIMARY KEY REFERENCES quotes(id),
    event_id TEXT NOT NULL,
    body_hash TEXT,
    state TEXT NOT NULL,
    note TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    quote_id INTEGER REFERENCES quotes(id),
    user_id INTEGER REFERENCES users(id),
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def open_configured(settings):
    """SQLite path, or Postgres when ``DATABASE_URL`` is set. Never migrates."""

    if settings.database_url:
        from web.health import classify_db_error
        from web.pg import connect_postgres

        try:
            return connect_postgres(settings.database_url)
        except Exception as exc:
            kind = classify_db_error(exc)
            raise ConnectionError(kind) from None
    return connect(settings.database_path)


def get_db():
    if "db" not in g:
        settings = current_app.config["SETTINGS"]
        if settings.database_url:
            try:
                g.db = open_configured(settings)
            except ConnectionError as exc:
                current_app.logger.error("quoting connection failed: %s", exc)
                raise
        else:
            g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_error=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(quotes)")}
        if "version" not in columns:
            conn.execute("ALTER TABLE quotes ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
        if "customer_id" not in columns:
            conn.execute("ALTER TABLE quotes ADD COLUMN customer_id INTEGER")
        if "reefer" not in columns:
            conn.execute("ALTER TABLE quotes ADD COLUMN reefer INTEGER NOT NULL DEFAULT 0")
        if "wbs_region" not in columns:
            conn.execute("ALTER TABLE quotes ADD COLUMN wbs_region TEXT")
        for name, ddl in (("odoo_confirmed_at", "TEXT"), ("odoo_confirmed_by", "TEXT"), ("bonded", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                conn.execute(f"ALTER TABLE quotes ADD COLUMN {name} {ddl}")
        if "rush" not in columns:
            conn.execute("ALTER TABLE quotes ADD COLUMN rush INTEGER NOT NULL DEFAULT 0")
        for name in ("needed_by", "route_json", "pallet_edits_json", "versions_json", "can_split_json"):
            if name not in columns:
                conn.execute(f"ALTER TABLE quotes ADD COLUMN {name} TEXT")
        sku_columns = {row[1] for row in conn.execute("PRAGMA table_info(skus)")}
        for name, ddl in (
            ("pallet_length_in", "pallet_length_in REAL"),
            ("pallet_width_in", "pallet_width_in REAL"),
            ("layer_count", "layer_count INTEGER"),
            ("family", "family TEXT"),
            ("cold_chain", "cold_chain INTEGER"),
            ("ship_mode", "ship_mode TEXT"),
            ("source", "source TEXT"),
            ("source_url", "source_url TEXT"),
            ("confidence", "confidence TEXT"),
            ("note", "note TEXT"),
            ("order_by", "order_by TEXT"),
            ("unit_name", "unit_name TEXT"),
            ("pack_type", "pack_type TEXT"),
            ("min_order_qty", "min_order_qty INTEGER"),
            ("order_multiple", "order_multiple INTEGER"),
            ("partial_pack_ok", "partial_pack_ok INTEGER NOT NULL DEFAULT 0"),
            ("pallet_share", "pallet_share INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in sku_columns:
                conn.execute(f"ALTER TABLE skus ADD COLUMN {ddl}")
        weight = next(row for row in conn.execute("PRAGMA table_info(skus)") if row[1] == "weight_lb")
        empty = conn.execute("SELECT COUNT(*) FROM skus").fetchone()[0] == 0
        if weight[3] and empty:
            # An older empty table required a case size. The master keeps blanks.
            conn.execute("DROP TABLE skus")
            conn.executescript(SCHEMA)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS skus_family_layer "
            "ON skus(family COLLATE NOCASE, layer_count) "
            "WHERE family IS NOT NULL AND layer_count IS NOT NULL"
        )
        user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "can_price" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN can_price INTEGER NOT NULL DEFAULT 0")
        if "can_dispatch" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN can_dispatch INTEGER NOT NULL DEFAULT 0")
        if "google_sub" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
        if "last_login_at" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub "
            "ON users(google_sub) WHERE google_sub IS NOT NULL"
        )
        conn.commit()
    finally:
        conn.close()
