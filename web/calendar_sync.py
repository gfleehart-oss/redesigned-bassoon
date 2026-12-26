"""Turn a WBS truck order into one all-day event on the shared calendar.

An order reaches the calendar only when all of these are true: the WBS truck
price is chosen, Cigo has put it on a route, and Logistics has marked the Odoo
order confirmed. After that the app updates the same event when Cigo changes
the route. It keeps whatever L, P and PR markers the warehouse typed at the
front of the title, never deletes an event, and never recreates one that was
deleted from the calendar.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta

from integrations.gcal import CalendarError, event_id_for
from web.db import now

# L = Loaded, P = Picked, PR = Printed. Typed by the warehouse after the event exists.
_MARKERS = re.compile(r"^((?:L - )?(?:P - )?(?:PR - )?)")


def markers_of(summary: str) -> str:
    return _MARKERS.match(summary or "").group(1)


def _snapshot(quote) -> dict:
    return json.loads(quote["plan_json"]) if quote["plan_json"] else {}


def load_of(snap: dict) -> tuple[int, float, list[str]]:
    pallets = snap.get("pallets") or snap.get("handoff") or []
    skus: dict[str, int] = {}
    for pallet in pallets:
        for item in pallet.get("items") or []:
            skus[item["sku"]] = skus.get(item["sku"], 0) + int(item.get("case_count") or 0)
    ordered = [sku for sku, _ in sorted(skus.items(), key=lambda kv: (-kv[1], kv[0]))]
    return len(pallets), sum(float(p.get("weight_lb") or 0) for p in pallets), ordered


def title_rest(quote, customer: str, route: dict, snap: dict) -> str:
    count, _weight, skus = load_of(snap)
    product = skus[0] + (f" +{len(skus) - 1}" if len(skus) > 1 else "") if skus else "pallets"
    parts = [(route.get("truck") or "TRUCK TBD").upper(), customer or "customer", product, f"{count}P"]
    if (route.get("stop_count") or 0) > 1 and route.get("position"):
        parts.append(f"[stop {route['position']}]")
    if quote["bonded"]:
        parts.append("bonded")
    parts.append(quote["order_number"])
    return " - ".join(parts)


def missing(db, quote) -> list[str]:
    """What an order still waits for before it can go on the calendar. Empty means ready."""

    waiting = []
    if quote["status"] not in ("confirmed", "booked") or not quote["plan_json"]:
        waiting.append("the WBS truck price")
    route = db.execute("SELECT * FROM cigo_route_state WHERE quote_id = ?", (quote["id"],)).fetchone()
    if route is None or not route["route_date"]:
        waiting.append("a Cigo route")
    if not quote["odoo_confirmed_at"]:
        waiting.append("Odoo order confirmed")
    return waiting


def _body(db, quote, route, summary: str) -> dict:
    snap = _snapshot(quote)
    count, weight, _ = load_of(snap)
    day = date.fromisoformat(route["route_date"])
    notes = [
        f"Order {quote['order_number']} for ship-to ZIP {quote['dest_zip']}",
        f"{count} pallet{'s' if count != 1 else ''}, {weight:,.0f} lb",
        f"Cigo route {route['itinerary_id']}, truck {route['truck'] or 'not set'}",
        f"Needed by {quote['needed_by']}" if quote["needed_by"] else "",
        "RUSH" if quote["rush"] else "",
        "BONDED" if quote["bonded"] else "",
        "Added by the WBS quoting app. L, P and PR at the front of the title belong to the warehouse; "
        "the app keeps them when it updates this event.",
    ]
    return {
        "summary": summary,
        "description": "\n".join(line for line in notes if line),
        "start": {"date": day.isoformat()},
        "end": {"date": (day + timedelta(days=1)).isoformat()},
        "extendedProperties": {"private": {"wbs_quote": str(quote["id"])}},
    }


def _record(db, quote_id: int, event_id: str, digest: str, state: str, note: str = "") -> None:
    db.execute(
        "INSERT INTO calendar_events (quote_id, event_id, body_hash, state, note, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(quote_id) DO UPDATE SET event_id = excluded.event_id, body_hash = excluded.body_hash, "
        "state = excluded.state, note = excluded.note, updated_at = excluded.updated_at",
        (quote_id, event_id, digest, state, note, now()),
    )


def sync_quote(db, quote_id: int, calendar) -> str:
    """Bring this order's event up to date. Returns a short state word; never raises for a calendar fault."""

    if calendar is None:
        return "off"
    quote = db.execute(
        "SELECT q.*, COALESCE(c.company, c.name) AS customer FROM quotes q "
        "LEFT JOIN customers c ON c.id = q.customer_id WHERE q.id = ?", (quote_id,)
    ).fetchone()
    if quote is None:
        return "none"
    route = db.execute("SELECT * FROM cigo_route_state WHERE quote_id = ?", (quote_id,)).fetchone()
    row = db.execute("SELECT * FROM calendar_events WHERE quote_id = ?", (quote_id,)).fetchone()
    removed = quote["status"] == "cancelled" or (route is not None and route["removed"])
    if row is None and (removed or missing(db, quote)):
        return "waiting"
    if row is not None and row["state"] == "deleted_on_calendar":
        return "deleted_on_calendar"
    event_id = row["event_id"] if row else event_id_for(quote_id)
    try:
        written = row is not None and row["state"] in ("ok", "cancelled")
        existing = calendar.get(event_id) if row else None
        if written and existing is None:
            _record(db, quote_id, event_id, row["body_hash"] or "", "deleted_on_calendar",
                    "The event was deleted from the calendar, so the app did not recreate it.")
            db.commit()
            return "deleted_on_calendar"
        prefix = markers_of(existing.get("summary", "")) if existing else ""
        rest = title_rest(quote, quote["customer"] or "", dict(route) if route else {}, _snapshot(quote))
        if removed:
            rest = "CANCELLED - " + rest
        body = _body(db, quote, route, prefix + rest) if route is not None else None
        if body is None:
            return "waiting"
        digest = hashlib.sha1(json.dumps({**body, "summary": rest}, sort_keys=True).encode()).hexdigest()
        if row is not None and row["body_hash"] == digest and row["state"] == "ok":
            return "ok"
        if existing is None:
            if not calendar.insert(event_id, body):
                calendar.patch(event_id, body)
        else:
            calendar.patch(event_id, body)
        _record(db, quote_id, event_id, digest, "cancelled" if removed else "ok")
        db.commit()
        return "cancelled" if removed else "ok"
    except CalendarError as error:
        _record(db, quote_id, event_id, row["body_hash"] if row else "", "error", str(error)[:200])
        db.commit()
        return "error"


def sync_all_pending(db, calendar) -> dict:
    """Retry every order that failed, and any order that became ready while the calendar was off."""

    counts: dict[str, int] = {}
    ids = [r[0] for r in db.execute(
        "SELECT quote_id FROM cigo_route_state UNION SELECT quote_id FROM calendar_events").fetchall()]
    for quote_id in ids:
        state = sync_quote(db, quote_id, calendar)
        counts[state] = counts.get(state, 0) + 1
    return counts
