"""Settings from environment variables and an optional origin file. Secrets are never logged."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from integrations.priority1 import DEFAULT_BASE_URL

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    secret_key: str
    database_path: str
    origin_zip: str = ""
    origin: dict = field(default_factory=dict)  # {"address": {...}, "contact": {...}, "emergency": {...}}
    p1_base_url: str = DEFAULT_BASE_URL
    p1_key: str = ""
    confirm_delays: tuple[float, ...] = (15.0,)
    allow_production_booking: bool = False
    secure_cookies: bool = False
    generated_secret: bool = False
    wbs_rates_file: str = ""
    database_url: str = ""
    crm_database_url: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    allowed_email_domains: tuple[str, ...] = ()
    local_login: bool = False
    driving: bool = False
    routes_file: str = ""
    cigo_webhook_id: str = ""
    cigo_webhook_secret: str = ""
    calendar_id: str = ""
    calendar_credentials: str = ""
    calendar_service_account: str = ""
    company_profile: str = "generic"

    def __repr__(self) -> str:  # never print secrets or connection strings
        database = "postgres" if self.database_url else self.database_path
        return f"Settings(database={database!r}, p1_base_url={self.p1_base_url!r})"

    @property
    def wbs_profile(self) -> bool:
        return self.company_profile == "wbs"


def _delays(text: str | None) -> tuple[float, ...]:
    if not text:
        return (15.0,)
    values = tuple(float(part) for part in text.split(",") if part.strip())
    if any(v < 0 for v in values):
        raise ValueError("WBS_CONFIRM_DELAYS must not be negative")
    return values or (15.0,)


def _profile(env) -> str:
    raw = str(env.get("COMPANY_PROFILE") or "generic").strip().lower()
    return "wbs" if raw == "wbs" else "generic"


def _rates_file(env, profile: str) -> str:
    """A company supplies its own rate file. The shipped JSON is an example, not a default."""

    chosen = env.get("WBS_RATES_FILE")
    if chosen:
        return chosen
    if profile != "wbs":
        return ""
    instance = ROOT / "instance" / "wbs_rates.json"
    if instance.is_file():
        return str(instance)
    return ""


def _origin(env) -> dict:
    raw = env.get("ORIGIN_JSON")
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("ORIGIN_JSON is not valid JSON") from None
        if not isinstance(parsed, dict):
            raise ValueError("ORIGIN_JSON must be a JSON object")
        return parsed
    origin_path = Path(env.get("WBS_ORIGIN_FILE") or ROOT / "instance" / "origin.json")
    if origin_path.is_file():
        return json.loads(origin_path.read_text())
    return {}


def _domains(env) -> tuple[str, ...]:
    raw = env.get("ALLOWED_EMAIL_DOMAINS")
    if raw is None or not str(raw).strip():
        return ()
    return tuple(part.strip().lower().lstrip("@") for part in str(raw).split(",") if part.strip())


def secret_key_required(env, overrides=None) -> bool:
    """Cloud Run and Secure cookies must not start with a generated session secret."""

    overrides = overrides or {}
    cookies = overrides["secure_cookies"] if "secure_cookies" in overrides else env.get("WBS_SECURE_COOKIES") == "1"
    cloud_run = bool(str(env.get("K_SERVICE") or os.environ.get("K_SERVICE") or "").strip())
    return bool(cookies) or cloud_run


def load_settings(env=None, **overrides) -> Settings:
    env = os.environ if env is None else env
    secret = str(overrides.get("secret_key") or env.get("WBS_SECRET_KEY") or "").strip()
    generated = False
    if not secret:
        if secret_key_required(env, overrides):
            raise ValueError(
                "WBS_SECRET_KEY is required when running on Cloud Run or when WBS_SECURE_COOKIES=1."
            )
        secret, generated = secrets.token_hex(32), True  # sessions end when the app restarts
    origin = overrides["origin"] if "origin" in overrides else _origin(env)
    profile = str(overrides.get("company_profile") or _profile(env)).strip().lower()
    if profile != "wbs":
        profile = "generic"
    wbs = profile == "wbs"
    origin_zip = str(
        overrides.get("origin_zip")
        or env.get("WBS_ORIGIN_ZIP")
        or (origin.get("address") or {}).get("postal_code")
        or ""
    ).strip()
    values = dict(
        secret_key=secret,
        database_path=env.get("WBS_DB") or str(ROOT / "instance" / "palletquote.sqlite3"),
        origin_zip=origin_zip,
        origin=origin,
        p1_base_url=env.get("P1_BASE_URL") or DEFAULT_BASE_URL,
        p1_key=env.get("P1_API_KEY", ""),
        confirm_delays=_delays(env.get("WBS_CONFIRM_DELAYS")),
        allow_production_booking=env.get("WBS_ALLOW_PRODUCTION_BOOKING") == "1",
        secure_cookies=env.get("WBS_SECURE_COOKIES") == "1",
        generated_secret=generated,
        wbs_rates_file=_rates_file(env, profile),
        database_url=(env.get("DATABASE_URL") or "").strip(),
        crm_database_url=((env.get("CRM_DATABASE_URL") or "").strip() if wbs else ""),
        google_client_id=(env.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip(),
        google_client_secret=env.get("GOOGLE_OAUTH_CLIENT_SECRET") or "",
        allowed_email_domains=_domains(env),
        local_login=env.get("WBS_LOCAL_LOGIN") == "1",
        driving=(env.get("WBS_DRIVING", "1" if wbs else "0") != "0"),
        cigo_webhook_id=((env.get("CIGO_WEBHOOK_ID") or env.get("CIGO_ACCOUNT_ID") or "").strip() if wbs else ""),
        cigo_webhook_secret=((env.get("CIGO_WEBHOOK_SECRET") or env.get("CIGO_AUTH_KEY") or "").strip() if wbs else ""),
        calendar_id=((env.get("WBS_CALENDAR_ID") or "").strip() if wbs else ""),
        calendar_credentials=((env.get("WBS_CALENDAR_CREDENTIALS") or "") if wbs else ""),
        calendar_service_account=((env.get("WBS_CALENDAR_SERVICE_ACCOUNT") or "").strip() if wbs else ""),
        routes_file=(
            (env.get("WBS_ROUTES_FILE") or str(ROOT / "instance" / "cigo_routes.json")) if wbs else ""
        ),
        company_profile=profile,
    )
    values.update(overrides)
    if values.get("company_profile") != "wbs":
        values["company_profile"] = "generic"
        if "crm_database_url" not in overrides:
            values["crm_database_url"] = ""
        if "cigo_webhook_id" not in overrides:
            values["cigo_webhook_id"] = ""
        if "cigo_webhook_secret" not in overrides:
            values["cigo_webhook_secret"] = ""
        if "calendar_id" not in overrides:
            values["calendar_id"] = ""
        if "calendar_credentials" not in overrides:
            values["calendar_credentials"] = ""
        if "calendar_service_account" not in overrides:
            values["calendar_service_account"] = ""
        if "routes_file" not in overrides:
            values["routes_file"] = ""
        if "wbs_rates_file" not in overrides:
            values["wbs_rates_file"] = ""
        if "driving" not in overrides and env.get("WBS_DRIVING") is None:
            values["driving"] = False
    return Settings(**values)
