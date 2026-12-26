"""Cloud Run config: health, Google sign-in, migrations, and Postgres SQL shape.

The citext lookup test lives in test_postgres_citext.py. It runs only when
DATABASE_URL is set, and it is not faked here.
"""

from __future__ import annotations

import logging
import os
import uuid

import pytest

pytest.importorskip("flask")

from web.app import create_app  # noqa: E402
from web.auth import create_user, google_identity_accepted, link_google_user  # noqa: E402
from web.config import load_settings  # noqa: E402
from web.db import connect, init_db  # noqa: E402
from web.health import classify_db_error, format_line  # noqa: E402
from web.migrate import MigrationRefused, apply_migrations  # noqa: E402
from web.sqlcompat import adapt_sql, with_returning_id  # noqa: E402

DOMAINS = ("wineandbeersupply.com",)


def _app(tmp_path, **overrides):
    values = dict(
        secret_key="test-secret", database_path=str(tmp_path / "t.sqlite3"), local_login=True,
        allowed_email_domains=DOMAINS,
    )
    values.update(overrides)
    settings = load_settings(env={}, **values)
    app = create_app(settings)
    app.config["TESTING"] = True
    return app


class _Google:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def authorize_access_token(self):
        return {"userinfo": self.userinfo}


class _OAuth:
    def __init__(self, userinfo):
        self.google = _Google(userinfo)


def test_healthz_returns_200_without_a_database_call(tmp_path, monkeypatch):
    app = _app(tmp_path)

    def boom(*_args, **_kwargs):
        raise AssertionError("database used")

    monkeypatch.setattr("web.db.get_db", boom)
    monkeypatch.setattr("web.auth.get_db", boom)
    response = app.test_client().get("/healthz")
    assert response.status_code == 200
    assert response.get_data(as_text=True) == "ok"
    assert app.test_client().get("/healthz?deep=1").status_code == 403


def _login(client, email):
    page = client.get("/login").get_data(as_text=True)
    token = page.split('name="_csrf" value="', 1)[1].split('"', 1)[0]
    return client.post("/login", data={"_csrf": token, "email": email, "password": "correct horse battery"})


def test_deep_health_is_admin_only_and_reports_the_two_connections(tmp_path):
    app = _app(tmp_path)
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", "correct horse battery")
    create_user(conn, "boss@example.com", "Boss", "correct horse battery", is_admin=True)
    conn.close()
    rep = app.test_client()
    _login(rep, "rep@example.com")
    assert rep.get("/healthz?deep=1").status_code == 403
    boss = app.test_client()
    _login(boss, "boss@example.com")
    body = boss.get("/healthz?deep=1").get_json()
    assert body["quoting"]["backend"] == "sqlite"
    assert body["crm"]["error"] == "unset"
    assert "postgresql" not in boss.get("/healthz?deep=1").get_data(as_text=True)


def test_startup_does_not_migrate_or_log_connection_strings(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("K_SERVICE", "wbs-ltl-quoter")
    caplog.set_level(logging.INFO, logger="web.app")
    settings = load_settings(
        env={
            "DATABASE_URL": "postgresql://quoter_app:supersecret@127.0.0.1:1/quoter",
            "CRM_DATABASE_URL": "postgresql://quoter_crm_reader:crmsecret@127.0.0.1:1/crm",
            "WBS_SECRET_KEY": "k",
        },
        database_path=str(tmp_path / "unused.sqlite3"),
    )
    app = create_app(settings)
    assert app.test_client().get("/healthz").status_code == 200
    assert "supersecret" not in caplog.text
    assert "crmsecret" not in caplog.text
    assert "postgresql://" not in caplog.text
    assert "quoting=" in caplog.text and "crm=" in caplog.text


def test_migrations_refuse_on_cloud_run_without_connecting(monkeypatch):
    monkeypatch.setenv("K_SERVICE", "wbs-ltl-quoter")
    with pytest.raises(MigrationRefused) as raised:
        apply_migrations("postgresql://quoter_app:supersecret@localhost/db")
    assert "supersecret" not in str(raised.value)
    assert "localhost" not in str(raised.value)


_TABLES = ("users", "skus", "customers", "quotes", "events")
_CATALOG = """
select kind, item from (
    select 'table' as kind,
           n.nspname || '.' || c.relname || ' rls=' || c.relrowsecurity::text as item
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind = 'r'
    union all
    select 'policy', schemaname || '.' || tablename || '.' || policyname
    from pg_policies
    where schemaname = 'public'
    union all
    select 'table-grant', grantee || ' ' || table_name || ' ' || privilege_type
    from information_schema.role_table_grants
    where table_schema = 'public' and grantee in ('anon', 'authenticated', 'quoter_app')
    union all
    select 'sequence-grant', r.rolname || ' ' || c.relname || ' ' || p.priv
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    join pg_roles r on r.rolname in ('anon', 'authenticated', 'quoter_app')
    cross join (values ('USAGE'), ('SELECT'), ('UPDATE')) as p(priv)
    where n.nspname = 'public' and c.relkind = 'S'
      and has_sequence_privilege(r.oid, c.oid, p.priv)
    union all
    select 'search-path', coalesce(array_to_string(rolconfig, ','), '')
    from pg_roles
    where rolname = 'quoter_app'
    union all
    select 'column',
           table_name || '.' || column_name || ' ' || data_type
           || ' null=' || is_nullable
           || ' default=' || coalesce(column_default, '')
    from information_schema.columns
    where table_schema = 'public'
      and (
        (table_name = 'quotes' and column_name in ('reefer', 'wbs_region'))
        or (
          table_name = 'skus'
          and column_name in ('ship_mode', 'source', 'source_url', 'confidence', 'note')
        )
      )
) catalog
order by 1, 2
"""


def _admin_postgres():
    """A local superuser connection, or a skip when this machine has no such Postgres."""

    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect("dbname=postgres", autocommit=True, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("No local Postgres, so the migration was not applied")
    row = conn.execute("select rolsuper from pg_roles where rolname = current_user").fetchone()
    if row is None or not row[0]:
        conn.close()
        pytest.skip("The local Postgres role cannot create a database")
    return conn


def _ensure_login_role(conn, name: str) -> None:
    exists = conn.execute("select 1 from pg_roles where rolname = %s", (name,)).fetchone()
    if exists is None:
        conn.execute(f"create role {name} nologin")


def test_migration_0001_is_idempotent_and_keeps_the_role_block_whole():
    """Apply every quoting migration twice and read what the database actually has.

    The SQL files are not inspected. A second apply of both migrations must
    leave the catalog and an existing row unchanged. quotes.reefer and the
    SKU master columns must exist afterward. quoter_app must see a
    case-insensitive citext comparison, which only happens when its
    search_path includes extensions.
    """

    admin = _admin_postgres()
    name = "mig_" + uuid.uuid4().hex[:12]
    url = f"postgresql:///{name}?host=/var/run/postgresql"
    migrated = None
    quoter = None
    try:
        _ensure_login_role(admin, "anon")
        _ensure_login_role(admin, "authenticated")
        admin.execute(f'create database "{name}"')
        import psycopg

        migrated = psycopg.connect(url, autocommit=True)
        apply_migrations(url)
        before = [tuple(row) for row in migrated.execute(_CATALOG).fetchall()]
        migrated.execute(
            "insert into public.users (email, name, created_at) values ('keep@example.com', 'Keep', 't')"
        )
        apply_migrations(url)
        after = [tuple(row) for row in migrated.execute(_CATALOG).fetchall()]
        assert after == before
        assert migrated.execute(
            "select count(*) from public.users where email = 'keep@example.com'"
        ).fetchone()[0] == 1
        columns = {
            (row[0], row[1])
            for row in migrated.execute(
                """
                select table_name, column_name
                from information_schema.columns
                where table_schema = 'public'
                  and (
                    (table_name = 'quotes' and column_name in ('reefer', 'wbs_region'))
                    or (
                      table_name = 'skus'
                      and column_name in ('ship_mode', 'source', 'source_url', 'confidence', 'note')
                    )
                  )
                """
            ).fetchall()
        }
        assert columns == {
            ("quotes", "reefer"),
            ("quotes", "wbs_region"),
            ("skus", "ship_mode"),
            ("skus", "source"),
            ("skus", "source_url"),
            ("skus", "confidence"),
            ("skus", "note"),
        }

        tables = {
            row[0]
            for row in migrated.execute(
                "select relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = 'public' and c.relkind = 'r'"
            ).fetchall()
        }
        assert set(_TABLES) <= tables
        locked = migrated.execute(
            "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'public' and c.relkind = 'r' and c.relrowsecurity "
            "and c.relname = any(%s)",
            (list(_TABLES),),
        ).fetchall()
        assert {row[0] for row in locked} == set(_TABLES)
        policies = migrated.execute(
            "select tablename from pg_policies where schemaname = 'public' and policyname = 'quoter_app_all'"
        ).fetchall()
        assert {row[0] for row in policies} == set(_TABLES)

        for role in ("anon", "authenticated"):
            for table in _TABLES:
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    allowed = migrated.execute(
                        "select has_table_privilege(%s, %s, %s)",
                        (role, f"public.{table}", privilege),
                    ).fetchone()[0]
                    assert allowed is False
            sequences = migrated.execute(
                "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = 'public' and c.relkind = 'S'"
            ).fetchall()
            assert sequences
            for (sequence,) in sequences:
                for privilege in ("USAGE", "SELECT", "UPDATE"):
                    allowed = migrated.execute(
                        "select has_sequence_privilege(%s, %s, %s)",
                        (role, f"public.{sequence}", privilege),
                    ).fetchone()[0]
                    assert allowed is False

        for table in _TABLES:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                allowed = migrated.execute(
                    "select has_table_privilege('quoter_app', %s, %s)",
                    (f"public.{table}", privilege),
                ).fetchone()[0]
                assert allowed is True

        password = "migration-test-" + uuid.uuid4().hex
        from psycopg import sql

        migrated.execute(
            sql.SQL("alter role quoter_app with login password {}").format(sql.Literal(password))
        )
        quoter = psycopg.connect(
            f"postgresql://quoter_app:{password}@127.0.0.1/{name}",
            autocommit=True,
            connect_timeout=3,
        )
        path = quoter.execute("show search_path").fetchone()[0]
        assert "extensions" in [part.strip().strip('"') for part in path.split(",")]
        quoter.execute(
            "insert into users (email, name, created_at) values ('AbC@Example.com', 'Case', 't')"
        )
        found = quoter.execute(
            "select email from users where email = 'abc@example.com'"
        ).fetchone()
        assert found is not None
    finally:
        if quoter is not None:
            quoter.close()
        if migrated is not None:
            migrated.close()
        admin.execute(
            "select pg_terminate_backend(pid) from pg_stat_activity where datname = %s and pid <> pg_backend_pid()",
            (name,),
        )
        admin.execute(f'drop database if exists "{name}"')
        admin.close()


def test_postgres_sql_drops_sqlite_only_syntax_and_returns_ids():
    adapted = adapt_sql(
        "SELECT sku FROM skus WHERE family = ? COLLATE NOCASE AND sku != ? COLLATE NOCASE"
    )
    assert "COLLATE" not in adapted and adapted.count("%s") == 2
    listed = adapt_sql("SELECT COALESCE(c.name, '') FROM customers WHERE name LIKE ? ESCAPE '\\'")
    assert "ILIKE" in listed and "LIKE" not in listed.replace("ILIKE", "")
    folded = adapt_sql("SELECT IFNULL(c.name, '') LIKE ?")
    assert folded.startswith("SELECT COALESCE")
    assert with_returning_id("INSERT INTO quotes (order_number) VALUES (?)").endswith("RETURNING id")
    assert "RETURNING" not in with_returning_id("INSERT INTO skus (sku) VALUES (?)")
    once = with_returning_id("INSERT INTO users (email) VALUES (?) RETURNING id")
    assert once.upper().count("RETURNING") == 1


def test_settings_hide_urls_and_local_login_is_off_by_default():
    secret_url = "postgresql://quoter_app:supersecret@db.example:6543/postgres"
    settings = load_settings(
        env={
            "DATABASE_URL": secret_url,
            "CRM_DATABASE_URL": "postgresql://quoter_crm_reader:crmsecret@crm.example:6543/postgres",
            "GOOGLE_OAUTH_CLIENT_SECRET": "googlesecret",
            "P1_API_KEY": "sekret",
            "WBS_SECRET_KEY": "alsosekret",
            "ORIGIN_JSON": '{"address":{"postal_code":"10001"}}',
        }
    )
    text = repr(settings)
    assert "supersecret" not in text and "crmsecret" not in text and "googlesecret" not in text
    assert "postgresql" not in text
    assert settings.origin_zip == "10001"
    assert settings.local_login is False
    assert settings.allow_production_booking is False
    assert settings.allowed_email_domains == ()
    assert settings.origin_zip == "10001"
    assert settings.company_profile == "generic"
    assert load_settings(env={"WBS_LOCAL_LOGIN": "1"}).local_login is True
    assert load_settings(env={"ALLOWED_EMAIL_DOMAINS": "WineAndBeerSupply.com, Example.com"}).allowed_email_domains == (
        "wineandbeersupply.com",
        "example.com",
    )
    with pytest.raises(ValueError, match="not valid JSON") as raised:
        load_settings(env={"ORIGIN_JSON": '{"address": "supersecret"'})
    assert "supersecret" not in str(raised.value)


def test_password_login_is_absent_unless_local_login_is_on(tmp_path):
    app = _app(tmp_path, local_login=False)
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    assert "Password" not in page
    assert client.post("/login", data={"email": "a@wineandbeersupply.com", "password": "whatever-it-is"}).status_code == 404


def test_google_claims_require_a_verified_company_domain():
    ok = {"email": "a@wineandbeersupply.com", "email_verified": True, "sub": "1"}
    assert google_identity_accepted(ok, DOMAINS) is None
    assert google_identity_accepted({**ok, "email_verified": False}, DOMAINS)
    assert google_identity_accepted({**ok, "email_verified": "true"}, DOMAINS) is None
    assert google_identity_accepted({**ok, "email": "a@gmail.com"}, DOMAINS)
    assert google_identity_accepted({**ok, "email": "a@evilwineandbeersupply.com"}, DOMAINS)
    assert google_identity_accepted({**ok, "email": "a@sub.wineandbeersupply.com"}, DOMAINS)


def test_google_sign_in_creates_a_non_admin_and_keeps_an_existing_admin(tmp_path):
    path = tmp_path / "t.sqlite3"
    init_db(str(path))
    conn = connect(str(path))
    create_user(conn, "boss@wineandbeersupply.com", "Boss", "correct horse battery", is_admin=True)
    user_id, problem = link_google_user(conn, "Boss@WineAndBeerSupply.com", "Boss", "sub-boss")
    assert problem is None and user_id
    row = conn.execute("SELECT is_admin, google_sub FROM users WHERE id = ?", (user_id,)).fetchone()
    assert row["is_admin"] == 1 and row["google_sub"] == "sub-boss"
    _again, mismatch = link_google_user(conn, "boss@wineandbeersupply.com", "Boss", "other-sub")
    assert mismatch == "mismatch"
    new_id, problem = link_google_user(conn, "new.rep@wineandbeersupply.com", "New Rep", "sub-new")
    assert problem is None
    created = conn.execute(
        "SELECT is_admin, password_hash, google_sub FROM users WHERE id = ?", (new_id,)
    ).fetchone()
    assert created["is_admin"] == 0 and created["password_hash"] is None and created["google_sub"] == "sub-new"
    conn.close()

    app = _app(tmp_path)
    app.extensions["wbs_oauth"] = _OAuth(
        {"email": "new.rep@wineandbeersupply.com", "email_verified": False, "sub": "sub-new", "name": "New Rep"}
    )
    client = app.test_client()
    denied = client.get("/auth/google/callback", follow_redirects=True)
    assert "did not confirm" in denied.get_data(as_text=True)
    app.extensions["wbs_oauth"] = _OAuth(
        {"email": "Other@WineAndBeerSupply.com", "email_verified": True, "sub": "sub-other", "name": "Other"}
    )
    client.get("/auth/google/callback")
    conn = connect(str(path))
    other = conn.execute("SELECT is_admin FROM users WHERE email = ?", ("other@wineandbeersupply.com",)).fetchone()
    conn.close()
    assert other["is_admin"] == 0


def test_google_sign_in_always_asks_which_account(tmp_path):
    asked = {}

    class _Chooser:
        def authorize_redirect(self, redirect_uri, **params):
            asked.update(params)
            return "", 302

    app = _app(tmp_path)
    oauth = _OAuth({})
    oauth.google = _Chooser()
    app.extensions["wbs_oauth"] = oauth
    assert app.test_client().get("/auth/google").status_code == 302
    assert asked == {"prompt": "select_account"}


def test_db_error_class_never_returns_the_message():
    message = 'password authentication failed for user "quoter_app" at postgresql://quoter_app:secret@host:6543/db'
    assert classify_db_error(RuntimeError(message)) == "auth failed"
    assert classify_db_error(RuntimeError("FATAL: Tenant or user not found")) == "tenant or user not found"
    assert classify_db_error(RuntimeError("permission denied for table users")) == "permission denied"
    assert classify_db_error(TimeoutError("connection timed out")) == "timeout"
    assert "secret" not in classify_db_error(RuntimeError(message))
    line = format_line(
        {
            "quoting": {"ok": False, "error": message},
            "crm": {"ok": False, "error": "timeout"},
        }
    )
    assert line == "quoting=other crm=timeout"
    assert "secret" not in line and "postgresql" not in line


def test_postgres_connect_disables_prepared_statements_and_does_not_set_search_path(monkeypatch):
    pytest.importorskip("psycopg")
    captured = {}

    class _Raw:
        prepare_threshold = None

        def execute(self, *_args, **_kwargs):
            return self

        def close(self):
            pass

    def fake_connect(url, **kwargs):
        captured["kwargs"] = kwargs
        captured["saw_url"] = bool(url)
        return _Raw()

    monkeypatch.setattr("psycopg.connect", fake_connect)
    from web.pg import connect_postgres

    connect_postgres("postgresql://quoter_app:secret@localhost/db")
    assert captured["kwargs"]["prepare_threshold"] is None
    assert "search_path" not in (captured["kwargs"].get("options") or "")
    assert "secret" not in repr(captured["kwargs"])


def test_sqlite_fallback_still_opens_when_database_url_is_unset(tmp_path):
    app = _app(tmp_path)
    assert app.config["SETTINGS"].database_url == ""
    conn = connect(app.config["DATABASE"])
    conn.execute("SELECT 1 FROM users").fetchone()
    conn.close()
    assert not os.environ.get("K_SERVICE")
