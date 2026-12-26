"""Local accounts: hashed passwords, signed session cookie, CSRF tokens, login lockout."""

from __future__ import annotations

import functools
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from web.db import get_db, now

bp = Blueprint("auth", __name__)

MIN_PASSWORD = 10
MAX_FAILED = 5
LOCK_MINUTES = 10
_DUMMY_HASH = generate_password_hash("not-a-real-password")


class UserError(ValueError):
    pass


def create_user(db, email: str, name: str, password: str, is_admin: bool = False) -> int:
    email = (email or "").strip().lower()
    if "@" not in email or len(email) > 254:
        raise UserError("Enter a valid email address.")
    if not (name or "").strip():
        raise UserError("Enter the person's name.")
    if len(password or "") < MIN_PASSWORD:
        raise UserError(f"Use a password of at least {MIN_PASSWORD} characters.")
    if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise UserError("That email already has an account.")
    cur = db.execute(
        "INSERT INTO users (email, name, password_hash, is_admin, created_at) VALUES (?, ?, ?, ?, ?)",
        (email, name.strip(), generate_password_hash(password), int(is_admin), now()),
    )
    db.commit()
    return cur.lastrowid


def _locked(user) -> bool:
    if not user["locked_until"]:
        return False
    return datetime.fromisoformat(user["locked_until"]) > datetime.now(timezone.utc)


def authenticate(db, email: str, password: str):
    """Return the user row, or None. Same work and same answer for unknown users, wrong passwords, and locks."""

    user = db.execute("SELECT * FROM users WHERE email = ?", ((email or "").strip().lower(),)).fetchone()
    stored = user["password_hash"] if user and user["password_hash"] else _DUMMY_HASH
    good = check_password_hash(stored, password or "")
    if user is None or not user["active"] or _locked(user):
        return None
    if not good:
        failed = user["failed_logins"] + 1
        until = None
        if failed >= MAX_FAILED:
            until = (datetime.now(timezone.utc) + timedelta(minutes=LOCK_MINUTES)).isoformat(timespec="seconds")
            failed = 0
        db.execute("UPDATE users SET failed_logins = ?, locked_until = ? WHERE id = ?", (failed, until, user["id"]))
        db.commit()
        return None
    db.execute(
        "UPDATE users SET failed_logins = 0, locked_until = NULL, last_login_at = ? WHERE id = ?",
        (now(), user["id"]),
    )
    db.commit()
    return user


def csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = session["_csrf"] = secrets.token_urlsafe(32)
    return token


def check_csrf() -> None:
    sent = request.form.get("_csrf", "") or request.headers.get("X-CSRF-Token", "")
    if not hmac.compare_digest(sent, session.get("_csrf", "")) or not sent:
        abort(400, "The form expired. Reload the page and try again.")


def safe_next(target: str | None) -> str:
    """Only same-site relative paths are allowed as a post-login destination."""

    if not target:
        return url_for("quotes.home")
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return url_for("quotes.home")
    return target


def _email_verified(value) -> bool:
    return value is True or value == "true"


def _domain_allowed(email: str, domains: tuple[str, ...]) -> bool:
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1].lower()
    return domain in {item.lower() for item in domains}


def google_identity_accepted(claims: dict, domains: tuple[str, ...]) -> str | None:
    """Return an error message, or None when these Google claims may sign in."""

    email = str((claims or {}).get("email") or "").strip().lower()
    if not _email_verified((claims or {}).get("email_verified")):
        return "Google did not confirm that email address."
    if not _domain_allowed(email, domains):
        return "That Google account is not on an allowed domain."
    if not str((claims or {}).get("sub") or "").strip():
        return "Google did not return an account id."
    return None


def link_google_user(db, email: str, name: str, sub: str):
    """Create a non-admin user, or attach ``google_sub`` to the same email. Returns ``(id, problem)``."""

    email = (email or "").strip().lower()
    sub = (sub or "").strip()
    row = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    stamp = now()
    if row is None:
        display = (name or "").strip()[:200] or email
        cur = db.execute(
            "INSERT INTO users (email, name, password_hash, is_admin, active, google_sub, last_login_at, created_at) "
            "VALUES (?, ?, NULL, 0, 1, ?, ?, ?)",
            (email, display, sub, stamp, stamp),
        )
        db.commit()
        return cur.lastrowid, None
    if not row["active"]:
        return None, "disabled"
    current = row["google_sub"]
    if current and current != sub:
        return None, "mismatch"
    db.execute(
        "UPDATE users SET google_sub = ?, last_login_at = ? WHERE id = ?",
        (sub, stamp, row["id"]),
    )
    db.commit()
    return row["id"], None


def init_oauth(app, settings) -> None:
    if not settings.google_client_id or not settings.google_client_secret:
        return
    from authlib.integrations.flask_client import OAuth

    oauth = OAuth(app)
    oauth.register(
        name="google",
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
    app.extensions["wbs_oauth"] = oauth


def _google_ready() -> bool:
    settings = current_app.config["SETTINGS"]
    return current_app.extensions.get("wbs_oauth") is not None and bool(settings.allowed_email_domains)


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
        if not g.user["is_admin"]:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


@bp.before_app_request
def load_user():
    g.user = None
    if request.path == "/healthz" and request.args.get("deep") != "1":
        return
    user_id = session.get("user_id")
    if user_id is not None:
        user = get_db().execute("SELECT * FROM users WHERE id = ? AND active = 1", (user_id,)).fetchone()
        if user is None:
            session.clear()
        g.user = user


@bp.before_app_request
def protect_posts():
    if request.method != "POST":
        return
    if request.path == "/login" and not current_app.config["SETTINGS"].local_login:
        return
    if request.path == "/webhooks/cigo":
        return  # signed by Cigo, checked in web/cigowebhook.py
    check_csrf()


@bp.route("/login", methods=["GET", "POST"])
def login():
    settings = current_app.config["SETTINGS"]
    if not settings.local_login:
        if request.method == "POST":
            abort(404)
        return render_template("login.html", local_login=False, google_login=_google_ready())
    if request.method == "POST":
        user = authenticate(get_db(), request.form.get("email", ""), request.form.get("password", ""))
        if user is None:
            flash("That email and password do not match, or the account is locked for a few minutes.", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            session.permanent = False
            return redirect(safe_next(request.args.get("next")))
    return render_template("login.html", local_login=True, google_login=_google_ready())


@bp.route("/auth/google")
def google_start():
    if not _google_ready():
        flash("Google sign-in is not configured.", "error")
        return redirect(url_for("auth.login"))
    nxt = request.args.get("next")
    if nxt:
        session["next"] = nxt
    redirect_uri = url_for("auth.google_callback", _external=True)
    # Always show Google's account chooser, so signing out here is not undone
    # silently by the Google session the browser still holds.
    return current_app.extensions["wbs_oauth"].google.authorize_redirect(redirect_uri, prompt="select_account")


@bp.route("/auth/google/callback")
def google_callback():
    if not _google_ready():
        flash("Google sign-in is not configured.", "error")
        return redirect(url_for("auth.login"))
    oauth = current_app.extensions["wbs_oauth"]
    try:
        token = oauth.google.authorize_access_token()
    except Exception:
        current_app.logger.error("google sign-in failed: other")
        flash("Google sign-in did not complete. Try again.", "error")
        return redirect(url_for("auth.login"))
    claims = token.get("userinfo") or {}
    if not claims.get("email") or not claims.get("sub"):
        try:
            parsed = oauth.google.parse_id_token(token)
        except Exception:
            parsed = None
        if parsed:
            claims = parsed
    settings = current_app.config["SETTINGS"]
    problem = google_identity_accepted(claims, settings.allowed_email_domains)
    if problem:
        flash(problem, "error")
        return redirect(url_for("auth.login"))
    user_id, link_problem = link_google_user(
        get_db(), str(claims.get("email") or ""), str(claims.get("name") or ""), str(claims.get("sub") or ""),
    )
    if link_problem == "disabled":
        flash("That account is disabled.", "error")
        return redirect(url_for("auth.login"))
    if link_problem or user_id is None:
        flash("That email is already linked to a different Google account.", "error")
        return redirect(url_for("auth.login"))
    nxt = session.pop("next", None)
    session.clear()
    session["user_id"] = user_id
    session.permanent = False
    return redirect(safe_next(nxt))


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/users", methods=["GET", "POST"])
@admin_required
def users():
    db = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            try:
                create_user(db, request.form.get("email", ""), request.form.get("name", ""),
                            request.form.get("password", ""), request.form.get("is_admin") == "1")
                flash("Account created.", "ok")
            except UserError as error:
                flash(str(error), "error")
        elif action in ("disable", "enable"):
            target = request.form.get("user_id", type=int)
            if target == g.user["id"]:
                flash("You cannot disable your own account.", "error")
            else:
                db.execute("UPDATE users SET active = ? WHERE id = ?", (1 if action == "enable" else 0, target))
                db.commit()
                flash("Account updated.", "ok")
        return redirect(url_for("auth.users"))
    rows = db.execute("SELECT id, email, name, is_admin, active, created_at FROM users ORDER BY email").fetchall()
    return render_template("users.html", users=rows)
