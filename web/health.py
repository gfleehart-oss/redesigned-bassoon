"""Startup and deep health checks. Error text is a class name, never a URL or password."""

from __future__ import annotations

_ERROR_CLASSES = (
    "auth failed",
    "tenant or user not found",
    "permission denied",
    "timeout",
    "other",
    "unset",
)
_QUOTING_OK_USER = "quoter_app"


def classify_db_error(exc: BaseException) -> str:
    """Map a driver error to a fixed class. The message itself is never returned."""

    text = f"{type(exc).__name__} {exc}".lower()
    if "tenant or user not found" in text:
        return "tenant or user not found"
    if (
        "timeout" in text
        or "timed out" in text
        or type(exc).__name__ in {"QueryCanceled", "CancelingError", "TimeoutError"}
    ):
        return "timeout"
    if "authentication failed" in text or "password authentication failed" in text or "auth failed" in text:
        return "auth failed"
    if "permission denied" in text or type(exc).__name__ == "InsufficientPrivilege":
        return "permission denied"
    return "other"


def _safe_error(value: str | None) -> str:
    if value in _ERROR_CLASSES:
        return value
    return "other"


def quoting_status(database_url: str) -> dict:
    if not database_url:
        return {"ok": True, "backend": "sqlite"}
    try:
        import psycopg
    except ImportError:
        return {"ok": False, "error": "other"}
    try:
        with psycopg.connect(database_url, prepare_threshold=None, connect_timeout=5) as conn:
            row = conn.execute("select current_user").fetchone()
        user = row[0]
        if user == _QUOTING_OK_USER:
            return {"ok": True, "user": user}
        return {"ok": False, "user": str(user), "error": "other"}
    except Exception as exc:
        return {"ok": False, "error": classify_db_error(exc)}


def crm_status(crm_database_url: str) -> dict:
    """CRM is optional. A failure here must not stop quoting."""

    if not crm_database_url:
        return {"ok": False, "error": "unset"}
    try:
        import psycopg
    except ImportError:
        return {"ok": False, "error": "other"}
    try:
        with psycopg.connect(crm_database_url, prepare_threshold=None, connect_timeout=5) as conn:
            conn.execute(
                "select count(*) from quoter_api.lookup_customer(p_name := 'test')"
            ).fetchone()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": classify_db_error(exc)}


def probe(settings) -> dict:
    crm_url = settings.crm_database_url if getattr(settings, "wbs_profile", False) else ""
    return {
        "quoting": quoting_status(settings.database_url),
        "crm": crm_status(crm_url),
    }


def format_line(report: dict) -> str:
    """One log line. Only fixed tokens and the quoting role name."""

    return f"{_piece('quoting', report.get('quoting') or {})} {_piece('crm', report.get('crm') or {})}"


def _piece(name: str, item: dict) -> str:
    if item.get("backend") == "sqlite":
        return "quoting=sqlite"
    if item.get("ok") and name == "quoting" and item.get("user"):
        user = str(item["user"])
        if user.replace("_", "").isalnum():
            return f"quoting=ok user={user}"
        return "quoting=ok"
    if item.get("ok"):
        return f"{name}=ok"
    return f"{name}={_safe_error(item.get('error'))}"


def public_report(report: dict) -> dict:
    """JSON for an admin. Drops anything that is not a status field."""

    out = {}
    for name in ("quoting", "crm"):
        item = report.get(name) or {}
        cleaned: dict = {"ok": bool(item.get("ok"))}
        if item.get("backend") == "sqlite":
            cleaned["backend"] = "sqlite"
        user = item.get("user")
        if user and str(user).replace("_", "").isalnum():
            cleaned["user"] = str(user)
        if not item.get("ok"):
            cleaned["error"] = _safe_error(item.get("error"))
        out[name] = cleaned
    return out
