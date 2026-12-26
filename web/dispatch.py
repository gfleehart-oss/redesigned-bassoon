"""Needed-by date, rush flag, and WBS route picks, vetoes, and new dates."""

from __future__ import annotations

import json
from datetime import date

from flask import Blueprint, abort, current_app, flash, g, redirect, request, url_for

from web import calendar_sync, sellrules, truckroutes
from web.auth import login_required
from web.db import get_db, now
from web.wbs import cold_chain_of

bp = Blueprint("dispatch", __name__)


def may_dispatch() -> bool:
    """Veto and reschedule. Granted to named users in the database, not by the admin flag."""

    return bool(sellrules.value(g.user, "can_dispatch"))


def state(quote) -> dict:
    raw = quote["route_json"]
    return json.loads(raw) if raw else {}


def parse_needed_by(text: str | None, today: date | None = None) -> tuple[str | None, str]:
    """``(ISO date or None, problem)``. A blank is allowed; a past date is not."""

    text = (text or "").strip()
    if not text:
        return None, ""
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return None, "Enter the needed-by date as a date."
    if day < (today or date.today()):
        return None, "The needed-by date has already passed."
    return day.isoformat(), ""


def view(quote, plan, order) -> dict:
    """Everything the route panel shows, read from the route list as it is now."""

    saved = state(quote)
    wbs_on = bool(getattr(current_app.config["SETTINGS"], "wbs_profile", False))
    routes, problem = current_app.config["ROUTES"]() if wbs_on else ((), "")
    by_id = {r.id: r for r in routes}
    needed = date.fromisoformat(quote["needed_by"]) if quote["needed_by"] else None
    pick = saved.get("pick")
    live = None
    if pick:
        route = by_id.get(pick["route_id"])
        if route is None:
            live = "gone"
        elif route.date.isoformat() != pick["date"]:
            live = route.date.isoformat()
    scheduled = (saved.get("scheduled") or {}).get("date")
    current = scheduled or (live if live not in (None, "gone") else (pick or {}).get("date"))
    suggestions = []
    if wbs_on and plan is not None and needed and not quote["rush"] and not pick and not scheduled:
        suggestions = truckroutes.suggest(
            routes, plan, quote["dest_zip"], needed, date.today(),
            cold=cold_chain_of(order, bool(quote["reefer"])), vetoed=saved.get("vetoed_ids", ()),
        )
    cigo = None
    on_calendar = None
    waiting = []
    if wbs_on:
        cigo = get_db().execute("SELECT * FROM cigo_route_state WHERE quote_id = ?", (quote["id"],)).fetchone()
        on_calendar = get_db().execute("SELECT state, note FROM calendar_events WHERE quote_id = ?", (quote["id"],)).fetchone()
        waiting = calendar_sync.missing(get_db(), quote)
    if cigo is not None and cigo["route_date"] and not cigo["removed"] and not scheduled:
        scheduled_cigo = {"date": cigo["route_date"], "by": "Cigo route"}
        saved = {**saved, "scheduled": scheduled_cigo}
        scheduled = cigo["route_date"]
        current = scheduled
        suggestions = []
    return {
        "cigo": cigo, "calendar_state": on_calendar["state"] if on_calendar else None,
        "calendar_note": on_calendar["note"] if on_calendar else "", "calendar_waiting": waiting,
        "calendar_on": current_app.config.get("CALENDAR") is not None,
        "odoo_confirmed_at": quote["odoo_confirmed_at"], "odoo_confirmed_by": quote["odoo_confirmed_by"],
        "bonded": bool(quote["bonded"]),
        "needed": needed, "rush": bool(quote["rush"]), "pick": pick, "moved_to": live,
        "scheduled": saved.get("scheduled"), "veto": saved.get("veto"), "suggestions": suggestions,
        "problem": problem, "late": bool(needed and current and current > needed.isoformat()),
        "may_dispatch": may_dispatch(), "editable": quote["status"] not in ("booking", "cancelled"),
    }


def attention(db) -> list[dict]:
    """Rush orders and route picks for the people who can veto them."""

    if not may_dispatch():
        return []
    rows = db.execute(
        "SELECT q.id, q.order_number, q.dest_zip, q.needed_by, q.rush, q.route_json, c.name AS customer "
        "FROM quotes q LEFT JOIN customers c ON c.id = q.customer_id "
        "WHERE q.status <> 'cancelled' AND (q.rush = 1 OR q.route_json IS NOT NULL) "
        "ORDER BY q.needed_by, q.id"
    ).fetchall()
    found = []
    for row in rows:
        saved = state(row)
        scheduled = (saved.get("scheduled") or {}).get("date")
        if row["needed_by"] and row["needed_by"] < date.today().isoformat():
            continue
        if scheduled:
            continue
        if row["rush"]:
            note = "Rush: needs a date"
        elif saved.get("pick"):
            note = f"Route picked for {saved['pick']['date']}"
        else:
            continue
        found.append({"id": row["id"], "order_number": row["order_number"], "customer": row["customer"],
                      "dest_zip": row["dest_zip"], "needed_by": row["needed_by"], "note": note})
    return found


def _quote(quote_id: int):
    from web.quotes import get_quote

    return get_quote(quote_id)


def _save(db, quote, saved: dict | None, kind: str, detail: dict, **columns) -> bool:
    from web.quotes import CHANGED, log_event, update_if_current

    if saved is not None:
        columns["route_json"] = json.dumps(saved)
    if not update_if_current(db, quote, **columns):
        db.rollback()
        flash(CHANGED, "error")
        return False
    log_event(db, quote["id"], kind, **detail)
    db.commit()
    return True


def _back(quote_id: int):
    return redirect(url_for("quotes.show", quote_id=quote_id) + "#delivery")


@bp.route("/quotes/<int:quote_id>/delivery", methods=["POST"])
@login_required
def set_delivery(quote_id: int):
    db = get_db()
    quote = _quote(quote_id)
    if quote["status"] in ("booking", "cancelled"):
        flash("This order can no longer change.", "error")
        return _back(quote_id)
    needed, problem = parse_needed_by(request.form.get("needed_by"))
    if problem:
        flash(problem, "error")
        return _back(quote_id)
    rush = 1 if request.form.get("rush") == "1" else 0
    bonded = 1 if request.form.get("bonded") == "1" else 0
    saved = state(quote)
    pick = saved.get("pick")
    if pick and (rush and not quote["rush"] or needed is None or pick["date"] > needed):
        del saved["pick"]
        flash("The picked route no longer fits this order, so it was taken off.", "error")
    _save(db, quote, saved if quote["route_json"] else None, "delivery",
          {"needed_by": needed, "rush": bool(rush), "bonded": bool(bonded)},
          needed_by=needed, rush=rush, bonded=bonded)
    calendar_sync.sync_quote(db, quote_id, current_app.config.get("CALENDAR"))
    return _back(quote_id)


@bp.route("/quotes/<int:quote_id>/route", methods=["POST"])
@login_required
def pick_route(quote_id: int):
    from web.quotes import adjusted_plan, display_plan, make_bundle, quote_lines, FROZEN_STATUSES

    db = get_db()
    quote = _quote(quote_id)
    if quote["status"] in FROZEN_STATUSES:
        plan = display_plan(json.loads(quote["plan_json"])) if quote["plan_json"] else None
    else:
        plan = adjusted_plan(make_bundle(db, quote)[0], quote)[0]
    order, _ = quote_lines(db, quote)
    shown = view(quote, plan, order)
    hit = next((s for s in shown["suggestions"] if s.route.id == request.form.get("route_id")), None)
    if hit is None or not shown["editable"]:
        flash("That route is not available for this order. Look at the list again.", "error")
        return _back(quote_id)
    saved = state(quote)
    saved.pop("veto", None)
    saved["pick"] = {"route_id": hit.route.id, "date": hit.route.date.isoformat(), "truck": hit.route.truck,
                     "miles": hit.miles, "room_known": hit.room_known, "by": g.user["name"], "at": now()}
    _save(db, quote, saved, "route_pick", {"date": hit.route.date.isoformat(), "truck": hit.route.truck})
    return _back(quote_id)


@bp.route("/quotes/<int:quote_id>/route/veto", methods=["POST"])
@login_required
def veto_route(quote_id: int):
    if not may_dispatch():
        abort(403)
    db = get_db()
    quote = _quote(quote_id)
    saved = state(quote)
    pick = saved.get("pick")
    reason = " ".join((request.form.get("reason") or "").split())[:200]
    if not pick or request.form.get("route_id") != pick["route_id"]:
        flash("The route on this order changed. Look at it again.", "error")
    elif not reason:
        flash("Say why the route is vetoed.", "error")
    else:
        del saved["pick"]
        saved.pop("scheduled", None)
        saved["veto"] = {"by": g.user["name"], "at": now(), "reason": reason, "date": pick["date"],
                         "truck": pick["truck"]}
        saved["vetoed_ids"] = sorted(set(saved.get("vetoed_ids", [])) | {pick["route_id"]})
        _save(db, quote, saved, "route_veto", {"date": pick["date"], "reason": reason})
    return _back(quote_id)


@bp.route("/quotes/<int:quote_id>/route/date", methods=["POST"])
@login_required
def reschedule(quote_id: int):
    if not may_dispatch():
        abort(403)
    db = get_db()
    quote = _quote(quote_id)
    try:
        day = date.fromisoformat(request.form.get("date", ""))
    except ValueError:
        day = None
    if day is None or day < date.today() or not truckroutes.is_business_day(day):
        flash("Pick a business day that is today or later.", "error")
        return _back(quote_id)
    saved = state(quote)
    saved["scheduled"] = {"date": day.isoformat(), "by": g.user["name"], "at": now()}
    _save(db, quote, saved, "route_date", {"date": day.isoformat()})
    return _back(quote_id)


@bp.route("/quotes/<int:quote_id>/odoo-confirmed", methods=["POST"])
@login_required
def odoo_confirmed(quote_id: int):
    """Logistics says the Odoo order is confirmed. This is what lets the order onto the calendar."""

    if not may_dispatch():
        abort(403)
    db = get_db()
    quote = _quote(quote_id)
    undo = request.form.get("undo") == "1"
    if undo:
        columns = {"odoo_confirmed_at": None, "odoo_confirmed_by": None}
    elif quote["odoo_confirmed_at"]:
        return _back(quote_id)
    else:
        columns = {"odoo_confirmed_at": now(), "odoo_confirmed_by": g.user["name"]}
    if _save(db, quote, None, "odoo_unconfirmed" if undo else "odoo_confirmed", {}, **columns):
        state = calendar_sync.sync_quote(db, quote_id, current_app.config.get("CALENDAR"))
        if state == "error":
            flash("The order is marked confirmed, but the calendar did not take it. It will be retried.", "error")
    return _back(quote_id)
