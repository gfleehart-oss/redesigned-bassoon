"""Receive Cigo webhooks. Public address, so every request is signature-checked first.

Cigo signs ``account_id:body:timestamp`` with HMAC-SHA256, where the body is
canonical JSON (RFC 8785). The payload shapes below are read defensively from
the API file and have NOT been checked against a live Cigo message. Run the
sandbox test and compare before relying on them.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from flask import Blueprint, current_app, jsonify, request

from web import calendar_sync
from web.db import get_db, now

bp = Blueprint("cigowebhook", __name__)
MAX_AGE_SECONDS = 300


def canonical(value) -> str:
    """JSON with sorted keys and no spaces. Matches RFC 8785 for the strings and whole numbers Cigo sends."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sign(account_id: str, secret: str, body, timestamp) -> str:
    message = f"{account_id}:{canonical(body)}:{timestamp}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify(settings, body, timestamp: str, signature: str, clock=time.time) -> str:
    """An empty string when the message is genuine and fresh, otherwise the reason it was refused."""

    account, secret = settings.cigo_webhook_id, settings.cigo_webhook_secret
    if not account or not secret:
        return "not set up"
    try:
        sent = float(timestamp)
    except (TypeError, ValueError):
        return "bad timestamp"
    sent = sent / 1000 if sent > 1e11 else sent
    if abs(clock() - sent) > MAX_AGE_SECONDS:
        return "stale"
    expected = sign(account, secret, body, timestamp)
    candidates = {signature or ""}
    try:
        candidates.add(base64.b64decode(signature or "", validate=True).hex())
    except ValueError:
        pass
    if not any(hmac.compare_digest(expected, c.lower()) for c in candidates):
        return "bad signature"
    return ""


def link_job(db, job_id: str, quote_id: int) -> None:
    db.execute(
        "INSERT INTO cigo_links (job_id, quote_id, created_at) VALUES (?, ?, ?) ON CONFLICT(job_id) DO NOTHING",
        (str(job_id), quote_id, now()),
    )


def _itinerary(payload: dict) -> dict | None:
    for key in ("itinerary", "data", "payload"):
        inner = payload.get(key)
        if isinstance(inner, dict) and ("stops" in inner or "itinerary_id" in inner):
            return inner
    return payload if "stops" in payload or "itinerary_id" in payload else None


def _truck(vehicle) -> str:
    """Cigo's sample sends a list of {id, plate, type}; the API model has a single object with a name."""

    if isinstance(vehicle, list):
        vehicle = vehicle[0] if vehicle else {}
    if not isinstance(vehicle, dict):
        return ""
    return str(vehicle.get("name") or vehicle.get("plate") or vehicle.get("license_plate") or vehicle.get("id") or "")


def _removed(payload: dict) -> bool:
    kind = str(payload.get("event") or payload.get("event_type") or payload.get("type") or payload.get("action") or "")
    status = str(payload.get("status") or "")
    return any("delet" in text.lower() and "itinerar" in text.lower() for text in (kind, status))


def apply_itinerary(db, payload: dict) -> list[int]:
    """Record the route against each of our orders on it. Returns the order ids touched."""

    it = _itinerary(payload)
    if it is None:
        return []
    removed = _removed(payload)
    itinerary_id = str(payload.get("itinerary_id") or it.get("itinerary_id") or "")
    truck = _truck(it.get("vehicle"))
    stops = [s for s in (it.get("stops") or []) if isinstance(s, dict)]
    touched = []
    for index, stop in enumerate(stops, 1):
        job = str(stop.get("job_id") or stop.get("stop_id") or "")
        link = db.execute("SELECT quote_id FROM cigo_links WHERE job_id = ?", (job,)).fetchone() if job else None
        if link is None:
            continue
        quote_id = link["quote_id"]
        db.execute(
            "INSERT INTO cigo_route_state (quote_id, itinerary_id, route_date, truck, position, stop_count, removed, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(quote_id) DO UPDATE SET itinerary_id = excluded.itinerary_id, "
            "route_date = excluded.route_date, truck = excluded.truck, position = excluded.position, "
            "stop_count = excluded.stop_count, removed = excluded.removed, updated_at = excluded.updated_at",
            (quote_id, itinerary_id, str(it.get("date") or "")[:10] or None,
             truck, stop.get("position") or index, len(stops), 1 if removed else 0, now()),
        )
        touched.append(quote_id)
    return touched


@bp.route("/webhooks/cigo", methods=["POST"])
def receive():
    settings = current_app.config["SETTINGS"]
    try:
        body = json.loads(request.get_data(cache=False) or b"")
    except ValueError:
        return jsonify(error="not json"), 400
    if not isinstance(body, dict):
        return jsonify(error="not an object"), 400
    problem = verify(
        settings, body, request.headers.get("X-Cigo-Tracker-Timestamp", ""),
        request.headers.get("X-Cigo-Tracker-Signature", ""),
    )
    if problem:
        current_app.logger.warning("cigo webhook refused: %s", problem)
        return jsonify(error="refused"), 401
    db = get_db()
    signature = request.headers.get("X-Cigo-Tracker-Signature", "")
    seen = db.execute("SELECT 1 FROM cigo_webhook_seen WHERE signature = ?", (signature,)).fetchone()
    if seen:
        return jsonify(status="repeat"), 200
    db.execute("INSERT INTO cigo_webhook_seen (signature, at) VALUES (?, ?)", (signature, now()))
    db.execute("DELETE FROM cigo_webhook_seen WHERE at < ?", (_day_ago(),))
    touched = apply_itinerary(db, body)
    # Keep the last 50 raw bodies so the real payload shape can be checked against the parser.
    db.execute("INSERT INTO cigo_webhook_log (at, body, matched) VALUES (?, ?, ?)", (now(), canonical(body)[:20000], len(touched)))
    db.execute("DELETE FROM cigo_webhook_log WHERE id NOT IN (SELECT id FROM cigo_webhook_log ORDER BY id DESC LIMIT 50)")
    db.commit()
    from web.quotes import log_event

    results = {}
    calendar = current_app.config.get("CALENDAR")
    for quote_id in touched:
        log_event(db, quote_id, "cigo_route", **{k: v for k, v in _summary(db, quote_id).items()})
        results[quote_id] = calendar_sync.sync_quote(db, quote_id, calendar)
    db.commit()
    return jsonify(status="ok", orders=len(touched)), 200


def _summary(db, quote_id: int) -> dict:
    row = db.execute("SELECT * FROM cigo_route_state WHERE quote_id = ?", (quote_id,)).fetchone()
    return {"date": row["route_date"], "truck": row["truck"], "removed": bool(row["removed"])}


def _day_ago() -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
