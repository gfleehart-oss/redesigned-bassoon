"""Application factory."""

from __future__ import annotations

import logging
import os
import time

import click
from flask import Flask, abort, g, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from integrations.driving import DrivingDistance
from integrations.priority1 import Priority1Client
from web import auth, calendar_sync, cigowebhook, customers, db, dispatch, quotes, skus, truckroutes
from web.config import Settings, load_settings
from web.display import event_text, local_time, plan_checks
from web.health import format_line, probe, public_report
from web.wbs import WbsSetup, load_wbs

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    log.addHandler(_handler)


def _driving_client():
    return DrivingDistance()


def _calendar(settings):
    """The shared calendar, or None when it is not set up. A bad credentials value turns it off, not the app."""

    if not (settings.calendar_id and (settings.calendar_credentials or settings.calendar_service_account)):
        return None
    try:
        import json

        from integrations.gcal import GoogleCalendar, keyless_token, service_account_token

        if settings.calendar_service_account:
            return GoogleCalendar(settings.calendar_id, keyless_token(settings.calendar_service_account))
        return GoogleCalendar(settings.calendar_id, service_account_token(json.loads(settings.calendar_credentials)))
    except Exception:
        logging.getLogger(__name__).error("calendar credentials could not be read; calendar sync is off")
        return None


def default_client_factory(settings: Settings):
    if not settings.p1_key:
        return None
    return Priority1Client(settings.p1_base_url, settings.p1_key)


def create_app(settings: Settings | None = None, client_factory=None, sleep=None) -> Flask:
    settings = settings or load_settings()
    if not str(settings.secret_key or "").strip():
        raise ValueError("WBS_SECRET_KEY is required.")
    wbs_on = settings.wbs_profile
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=settings.secret_key,
        DATABASE=settings.database_path,
        SETTINGS=settings,
        CLIENT_FACTORY=client_factory or default_client_factory,
        SLEEP=sleep if sleep is not None else time.sleep,
        WBS=load_wbs(settings.wbs_rates_file) if wbs_on else WbsSetup(found=False),
        DRIVING=_driving_client() if wbs_on and settings.driving else None,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=settings.secure_cookies,
        MAX_CONTENT_LENGTH=3 * 1024 * 1024,
    )
    if os.environ.get("K_SERVICE"):
        # Cloud Run terminates TLS. One proxy, so the Google redirect URI stays https.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    if not settings.database_url:
        # SQLite only. Postgres is migrated out of band, including on Cloud Run.
        os.makedirs(os.path.dirname(os.path.abspath(settings.database_path)) or ".", exist_ok=True)
        db.init_db(settings.database_path)
    app.teardown_appcontext(db.close_db)
    auth.init_oauth(app, settings)
    app.register_blueprint(auth.bp)
    app.register_blueprint(quotes.bp)
    app.register_blueprint(dispatch.bp)
    if wbs_on:
        app.register_blueprint(cigowebhook.bp)
        app.config["CALENDAR"] = _calendar(settings)
        app.config["ROUTES"] = truckroutes.FileRoutes(settings.routes_file)
    else:
        app.config["CALENDAR"] = None
        app.config["ROUTES"] = lambda: ((), "")
    app.register_blueprint(skus.bp)
    app.register_blueprint(customers.bp)

    app.add_template_filter(local_time)
    app.add_template_filter(plan_checks)
    app.add_template_filter(event_text)

    @app.context_processor
    def inject():
        return {
            "csrf_token": auth.csrf_token,
            "money": money,
            "product_name": "PalletQuote",
            "wbs_profile": settings.wbs_profile,
        }

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; script-src 'self'; img-src 'self' data:; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'self'"
        )
        return response

    @app.get("/favicon.ico")
    def favicon():
        return app.send_static_file("favicon.svg")

    @app.get("/healthz")
    def healthz():
        if request.args.get("deep") != "1":
            return "ok", 200
        user = getattr(g, "user", None)
        if user is None or not user["is_admin"]:
            abort(403)
        # CRM is reported beside quoting. A CRM failure does not change the process.
        return jsonify(public_report(probe(settings)))

    log.info("connections %s", format_line(probe(settings)))

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def problem(error):
        return render_template("error.html", error=error), error.code

    @app.cli.command("create-user")
    @click.argument("email")
    @click.argument("name")
    @click.option("--admin", is_flag=True, help="Let this person add and disable accounts.")
    @click.password_option()
    def create_user_command(email, name, admin, password):
        """Add a sign-in. The password is asked for, never passed on the command line."""

        conn = db.open_configured(settings)
        try:
            auth.create_user(conn, email, name, password, admin)
        except auth.UserError as error:
            raise click.ClickException(str(error)) from None
        finally:
            conn.close()
        click.echo(f"Created {email}.")

    @app.cli.command("sync-calendar")
    def sync_calendar_command():
        """Retry calendar events that failed or became ready while the calendar was off."""

        calendar = app.config["CALENDAR"]
        if calendar is None:
            raise click.ClickException("The calendar is not set up (WBS_CALENDAR_ID and WBS_CALENDAR_CREDENTIALS).")
        conn = db.open_configured(settings)
        try:
            click.echo(str(calendar_sync.sync_all_pending(conn, calendar)))
        finally:
            conn.close()

    @app.cli.command("migrate")
    def migrate_command():
        """Apply claude/migrations to a local or test Postgres. Refuses on Cloud Run."""

        from web.migrate import MigrationRefused, apply_migrations

        try:
            names = apply_migrations(settings.database_url)
        except MigrationRefused as error:
            raise click.ClickException(str(error)) from None
        click.echo("Applied " + ", ".join(names))

    return app


def money(value) -> str:
    return "n/a" if value is None else f"${value:,.2f}"
