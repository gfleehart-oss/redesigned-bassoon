"""The quote screen: order, pallets, stacking, rates, price check, booking."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from integrations.priority1 import (
    COMMON_ACCESSORIALS,
    dispatch_request,
    next_business_day,
    parse_dispatch,
    short_reason,
)
from palletquote import HandoffRecord, OrderLine, build_plans
from palletquote.packing.layers import is_can_pallet
from palletquote.packing.units import is_can_ends
from palletquote.packing.classify import VALID_CLASSES
from web import adjust, cansplit, dispatch, pricing, sets
from web.auth import login_required
from web.customers import (
    CustomerError,
    accessorials_of,
    clean_name,
    create_stub,
    fill_empty_address,
    find_by_id,
    find_by_name,
    parse_profile,
    remember_ship_to,
    write_profile,
)
from web import sellrules
from web.odoo_pdf import PdfReadError, parse_order_pdf
from web.db import get_db, now
from web.orders import OrderError, parse_lines, parse_order_number, parse_zip
from web.skus import load_skus, resolve_line, row_to_sku, versions_for
from web.wbs import matching_piggyback, piggyback_choice, price_plan, region_prices, truck_decision

bp = Blueprint("quotes", __name__)

ACCESSORIAL_CODES = {code for code, _ in COMMON_ACCESSORIALS}
PLAN_LABELS = {"compact": "Keep together", "safe": "Lighter items on top", "split": "Split into more pallets"}
STATUS_TEXT = {
    "new": "Started", "quoted": "Rates in", "confirmed": "Price confirmed", "booking": "Booking",
    "booked": "Booked", "book_unknown": "Booking needs a check", "cancelled": "Booking cancelled",
}
# A quote in one of these states keeps the pallet list that was priced. Later SKU edits must not redraw it.
FROZEN_STATUSES = ("booking", "booked", "book_unknown", "cancelled")
CHANGED = "This order changed while that was running. Look at it again before continuing."


# --- storage helpers ----------------------------------------------------------


def _json(raw):
    return json.loads(raw) if raw else None


def log_event(db, quote_id: int, kind: str, **detail) -> None:
    db.execute(
        "INSERT INTO events (quote_id, user_id, at, kind, detail_json) VALUES (?, ?, ?, ?, ?)",
        (quote_id, g.user["id"] if g.user else None, now(), kind, json.dumps(detail, default=str)),
    )


def may_work_quote(user) -> bool:
    """This deployment is one company quote desk.

    Any active signed-in user may list, open, and work any quote, including a
    quote another person started. That is the live WBS sales workflow: a
    colleague can finish an order, pull rates, and book. Role flags still gate
    the privileged actions: ``can_price`` to change a confirmed customer price,
    ``can_dispatch`` to veto a route, set a delivery date, or mark Odoo
    confirmed, and ``is_admin`` to manage accounts and the deep health report.
    """

    return user is not None


def get_quote(quote_id: int):
    if not may_work_quote(g.user):
        abort(403)
    row = get_db().execute(
        "SELECT q.*, u.name AS creator FROM quotes q JOIN users u ON u.id = q.created_by WHERE q.id = ?", (quote_id,)
    ).fetchone()
    if row is None:
        abort(404)
    return row


def update(db, quote_id: int, **columns) -> None:
    sets = ", ".join(f"{name} = ?" for name in columns)
    db.execute(f"UPDATE quotes SET {sets}, version = version + 1 WHERE id = ?", (*columns.values(), quote_id))
    db.commit()


def update_if_current(db, quote, *, commit_first: bool = True, **columns) -> bool:
    """Write only when the quote is still the version and status read before this work.

    A slow request must not land on top of a booking that finished while it was running.
    The version always moves, so a second writer with the same status still loses.
    ``commit_first`` ends the read snapshot before the write. A caller that already
    wrote in this transaction passes False so a rejected quote change rolls that
    write back too.
    """

    sets = ", ".join(f"{name} = ?" for name in columns)
    if commit_first:
        db.commit()  # end any read snapshot so this sees a booking that landed during the work
    cur = db.execute(
        f"UPDATE quotes SET {sets}, version = version + 1 WHERE id = ? AND version = ? AND status = ?",
        (*columns.values(), quote["id"], quote["version"], quote["status"]),
    )
    return cur.rowcount == 1


def client():
    """The Priority1 client, or None when no key is set."""

    return current_app.config["CLIENT_FACTORY"](current_app.config["SETTINGS"])


# --- planning -----------------------------------------------------------------


def _stored_lines(quote) -> list[tuple[str, int, int | None, str]]:
    """Order lines as ``(code, quantity, layer or None, "cases" or "units")``.

    A layer is only 10 or 11. ``units`` keeps a printed unit count until the SKU's
    units per case is known. It is not a case count.
    """

    raw = _json(quote["lines_json"]) or []
    lines = []
    for item in raw:
        extra = item[2] if len(item) > 2 and item[2] not in (None, "") else None
        if extra in ("units", "unit"):
            lines.append((str(item[0]), int(item[1]), None, "units"))
        elif extra == "packs":
            lines.append((str(item[0]), int(item[1]), None, "packs"))
        elif extra is not None:
            lines.append((str(item[0]), int(item[1]), int(extra), "cases"))
        else:
            lines.append((str(item[0]), int(item[1]), None, "cases"))
    return lines


def _layer_choice(row) -> dict:
    return {
        "sku": row["sku"], "layer_count": row["layer_count"], "height_in": row["height_in"],
        "weight_lb": row["weight_lb"], "units_per_case": row["units_per_case"],
    }


def _wbs_rules() -> bool:
    return bool(current_app.config["SETTINGS"].wbs_profile)


def read_order(db, quote):
    """Each line resolved to a version SKU, or a reason the pallet cannot be built yet."""

    views = []
    concrete: list[tuple[str, int]] = []
    missing: list[str] = []
    needs_layer = needs_split = blocked = False
    splits = _json(sellrules.value(quote, "can_split_json")) or {}
    wbs_rules = _wbs_rules()
    for index, (code, qty, layer, measure) in enumerate(_stored_lines(quote)):
        found = resolve_line(db, code, layer)
        if wbs_rules and found.get("missing") and sets.parts(code):
            view, pieces, absent = _set_view(db, index, code, qty)
            views.append(view)
            concrete.extend(pieces)
            missing.extend(name for name in absent if name not in missing)
            blocked = blocked or not pieces
            continue
        row = found.get("row")
        base = (row["family"] or row["sku"]) if row is not None else (code if found.get("options") else None)
        chosen = splits.get(str(index))
        ask = None
        if wbs_rules and base:
            typed = "units" if measure == "units" else measure
            ask = cansplit.question(db, base, qty, typed)
            if row is not None and (row["layer_count"] in (10, 11) or cansplit.is_full_height(row_to_sku(row))):
                ask = None  # the order already names which pallet
        if ask and chosen and chosen.get("code") == code:
            view, pieces = _split_view(db, index, code, qty, ask, chosen)
            if pieces:
                views.append(view)
                concrete.extend(pieces)
                continue
        if ask:
            needs_split = blocked = True
            views.append({
                "sku": code, "qty": qty, "index": index, "missing": False, "options": [], "layer": None,
                "problem": None, "version": None, "units": ask["cans"], "note": "", "noun": "can pallet",
                "unit": "can", "split": ask, "chosen": None,
                "ships": "Waiting for the split",
            })
            continue
        before = len(concrete)
        order_by = sellrules.value(row, "order_by") if row is not None else None
        typed_packs = measure == "packs"
        if typed_packs:
            measure = "cases"
        elif measure == "cases" and row is not None:
            if order_by == "units" or (not order_by and _is_can_count(db, row, qty)):
                measure = "units"
        view = {
            "sku": code, "qty": qty, "index": index, "missing": bool(found.get("missing")),
            "options": [_layer_choice(item) for item in found.get("options") or []],
            "layer": row["layer_count"] if row is not None else None,
            "problem": found.get("error"),
            "version": row["sku"] if row is not None else None,
            "units": qty if measure == "units" else None,
            "note": "", "ships": "", "noun": "case", "unit": "",
        }
        if view["missing"]:
            view["sku"] = found["missing"]
            missing.append(found["missing"])
        elif row is not None:
            per = sellrules.count(row, "units_per_case")
            view["noun"], view["unit"] = _unit_names(db, row)
            if measure == "units":
                units, view["note"] = sellrules.round_order(row, qty)
                partial = bool(per and units % per and _may_split(db, row))
                if partial:
                    cases, problem = units // per, ""
                    view["note"] = f"{view['note']} Partial pack: confirm the box size.".strip()
                else:
                    cases, problem = _cases_from_units(code, units, row["units_per_case"])
                view["units"] = units
            else:
                units = qty * (per or 1)
                rounded, view["note"] = sellrules.round_order(row, units)
                if per and rounded % per and not _may_split(db, row):
                    rounded = -(-rounded // per) * per
                units, cases, problem = rounded, rounded // (per or 1), ""
                if view["note"]:
                    view["units"] = units
            if problem:
                view["problem"] = problem
            else:
                concrete.append((row["sku"], units))
                view["qty"] = cases
                view["ships"] = sellrules.pack_text(row, units)
                if view["noun"] != "case" and not str(sellrules.value(row, "pack_type") or "").strip():
                    view["ships"] = f"{cases:,} {view['noun']}{'' if cases == 1 else 's'}" if per != 1 else ""
        elif view["options"] and view["layer"] is None:
            needs_layer = True
        blocked = blocked or len(concrete) == before
        views.append(view)
    return SimpleNamespace(views=views, concrete=concrete, missing=missing, blocked=blocked,
                           needs_layer=needs_layer, needs_split=needs_split)


def _set_view(db, index, code, qty):
    """One set line as its box and inserts, or the parts that still need a SKU."""

    wanted = sets.parts(code)
    rows = {sku: resolve_line(db, sku, None).get("row") for sku, _each in wanted}
    absent = [sku for sku, row in rows.items() if row is None]
    pieces = [] if absent else [(rows[sku]["sku"], qty * each) for sku, each in wanted]
    view = {
        "sku": absent[0] if absent else code, "qty": qty, "index": index, "missing": bool(absent),
        "options": [], "layer": None, "problem": None, "version": None, "units": None, "note": "",
        "noun": "set", "unit": "",
        "ships": "" if absent else " + ".join(f"{units:,} x {sku}" for sku, units in pieces),
    }
    return view, pieces, absent


def _split_view(db, index, code, qty, ask, chosen):
    """The line once someone has said which can pallets go. Empty pieces if a row is gone."""

    rows = {row["sku"]: row for row in ask["rows"]}
    counts = chosen.get("counts") or {}
    if not counts or any(sku not in rows for sku in counts):
        return None, []
    pieces = [(sku, n * rows[sku]["units_per_case"]) for sku, n in counts.items()]
    cans = sum(units for _sku, units in pieces)
    note = ""
    if ask["cans"] is not None and cans != ask["cans"]:
        gap = cans - ask["cans"]
        note = (f"Shipping {cans:,} cans, {abs(gap):,} {'more' if gap > 0 else 'fewer'} than the "
                f"{ask['cans']:,} ordered. Update the order to match.")
    view = {
        "sku": code, "qty": sum(counts.values()), "index": index, "missing": False, "options": [], "layer": None,
        "problem": None, "version": None, "units": ask["cans"], "note": note, "noun": "can pallet", "unit": "can",
        "ships": cansplit.describe(rows, counts), "split": ask, "chosen": chosen, "skus": list(counts),
    }
    return view, pieces


def full_height_order(db, quote) -> bool:
    """True when the order holds a full-height can pallet, which only our own truck takes."""

    if not _wbs_rules():
        return False
    prepared = read_order(db, quote)
    skus, _missing = load_skus(db, [name for name, _ in prepared.concrete])
    return any(cansplit.is_full_height(sku) for sku in skus.values())


def _unit_names(db, row) -> tuple[str, str]:
    """What one shipping piece and one ordered unit of this SKU are called."""

    named = str(sellrules.value(row, "unit_name") or "").strip()
    pack = str(sellrules.value(row, "pack_type") or "").strip().lower()
    sku = load_skus(db, [row["sku"]])[0].get(row["sku"])
    if sku is not None and sku.pallet_share:
        return named or "piece", ""
    if sku is not None and is_can_pallet(sku):
        return "can pallet", named or "can"
    if is_can_ends(row["sku"]):
        return pack or "sleeve", named or "end"
    return pack or "case", named


def _may_split(db, row) -> bool:
    """A partial pack ships only when the SKU says so. A can pallet never splits."""

    if not sellrules.count(row, "partial_pack_ok"):
        return False
    sku = load_skus(db, [row["sku"]])[0].get(row["sku"])
    return sku is not None and not is_can_pallet(sku)


def _is_can_count(db, row, qty: int) -> bool:
    """A bare number this large is cans or ends, not that many pallets or sleeves.

    Cans are invoiced by the can. No order has as many can pallets as one pallet
    has cans, so 1200 on a 1,200-can half pallet is one half pallet. Ends are the
    same: 3120 on a 624 sleeve is five sleeves.
    """

    per = row["units_per_case"]
    if not per or per <= 1 or qty < per:
        return False
    if is_can_ends(row["sku"]):
        return True
    sku = load_skus(db, [row["sku"]])[0].get(row["sku"])
    return sku is not None and is_can_pallet(sku)


def _cases_from_units(code: str, units: int, per_case) -> tuple[int, str]:
    """Cases from a preserved unit count. An unknown or uneven size is not priced."""

    try:
        per = int(per_case)
    except (TypeError, ValueError):
        per = 0
    if per <= 0:
        return 0, (
            f"{code}: {units} units stay units until units per case is saved, so the line is not priced."
        )
    cases, leftover = divmod(units, per)
    if leftover or cases <= 0:
        return 0, (
            f"{code}: {units} units are not an even number of {per}-unit cases, so the line is not priced."
        )
    return cases, ""


def quote_lines(db, quote) -> tuple[list[OrderLine] | None, list]:
    """The order as planner lines, or ``(None, missing)`` while a SKU or layer is open."""

    prepared = read_order(db, quote)
    if prepared.blocked:
        return None, prepared.missing
    skus, missing = load_skus(db, [name for name, _ in prepared.concrete])
    if missing:
        return None, missing
    order = []
    for name, qty in prepared.concrete:
        sku = skus[name]
        # ``qty`` is already sellable units, which is what the planner counts.
        order.append(OrderLine(sku=sku, quantity=qty))
    return order, []


def make_bundle(db, quote, accessorials=()):
    """``(bundle, missing SKU names)``. No bundle while a SKU or a 12oz layer is still open."""

    order, missing = quote_lines(db, quote)
    if order is None:
        return None, missing
    return build_plans(order, accessorials=tuple(accessorials)), []


def fingerprint(handoff) -> str:
    rows = [[r.length_in, r.width_in, r.height_in, r.weight_lb, r.freight_class, r.handling_unit] for r in handoff]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]


def adjusted_plan(bundle, quote):
    """``(plan to price, pallet rows on screen, calculated plan, stale edits)``."""

    calculated = resolved_plan(bundle, quote["plan_choice"])
    if calculated is None:
        return None, [], None, False
    plan, rows, stale = adjust.apply_edits(
        calculated, _json(quote["pallet_edits_json"]), fingerprint(calculated.handoff))
    return plan, rows, calculated, stale


def snapshot(plan, choice, rows=(), editor="") -> dict:
    edited = [editor if row["edited"] else "" for row in rows] or [""] * len(plan.pallets)
    return {
        "name": plan.name,
        "choice": choice,
        "fingerprint": fingerprint(plan.handoff),
        "handoff": [
            {"length_in": r.length_in, "width_in": r.width_in, "height_in": r.height_in, "weight_lb": r.weight_lb,
             "freight_class": r.freight_class, "handling_unit": r.handling_unit, "accessorials": list(r.accessorials)}
            for r in plan.handoff
        ],
        "pallets": [
            {
                "length_in": pallet.length_in, "width_in": pallet.width_in, "height_in": pallet.height_in,
                "weight_lb": pallet.weight_lb, "freight_class": pallet.freight_class,
                "pallet_type": pallet.pallet_type,
                "edited_by": by,
                "items": [
                    {"sku": item.sku, "case_count": item.case_count, "kind": item.kind, "units": item.units}
                    for item in pallet.items
                ],
            }
            for pallet, by in zip(plan.pallets, edited)
        ],
        "warnings": list(plan.warnings),
        "violations": list(plan.violations),
    }


def _pallet_view(raw: dict, items: list, items_known: bool):
    return SimpleNamespace(
        length_in=raw["length_in"], width_in=raw["width_in"], height_in=raw["height_in"],
        weight_lb=raw["weight_lb"], freight_class=raw.get("freight_class"),
        pallet_type=raw.get("pallet_type"), items=items, items_known=items_known,
        edited_by=raw.get("edited_by") or "",
    )


def display_plan(snap: dict | None):
    """The priced pallet list, shaped so the quote page can render it without today's SKU data.

    Snapshots saved before case lists were stored still have the rated handoff. Those dimensions
    are what was sent to the carrier, so the page uses them and leaves the case list blank.
    """

    if not snap:
        return None
    warnings = list(snap.get("warnings") or [])
    if snap.get("pallets"):
        pallets = [
            _pallet_view(raw, [SimpleNamespace(**item) for item in raw.get("items") or []], True)
            for raw in snap["pallets"]
        ]
        return SimpleNamespace(pallets=pallets, warnings=warnings)
    if not snap.get("handoff"):
        return None
    return SimpleNamespace(
        pallets=[_pallet_view(raw, [], False) for raw in snap["handoff"]],
        warnings=warnings,
    )


def handoff_from(snap: dict) -> tuple[HandoffRecord, ...]:
    return tuple(HandoffRecord(**{**row, "accessorials": tuple(row["accessorials"])}) for row in snap["handoff"])


def resolved_plan(bundle, choice):
    """The plan to price, or None while a stacking decision is still owed."""

    if bundle is None or bundle.rejected:
        return None
    if bundle.needs_stacking_decision and choice not in {o.plan for o in bundle.stacking_review.options}:
        return None
    return bundle.plan_for(choice if bundle.needs_stacking_decision else None)


def _wbs_view(plan, quote, order):
    return price_plan(
        current_app.config.get("WBS"), plan, quote["dest_zip"], order,
        measure=current_app.config.get("DRIVING"), destination=quote["dest_zip"],
        reefer=bool(quote["reefer"]), region=quote["wbs_region"] or "",
    )


def origin_problems(settings) -> list[str]:
    origin = settings.origin or {}
    address, contact, emergency = origin.get("address", {}), origin.get("contact", {}), origin.get("emergency", {})
    missing = []
    if not str(settings.origin_zip or "").strip():
        missing.append("origin ZIP")
    for label, value in (
        ("origin address line", address.get("line1")), ("origin city", address.get("city")),
        ("origin state", address.get("state")), ("origin ZIP", address.get("postal_code") or settings.origin_zip),
        ("origin company", contact.get("company")), ("origin contact name", contact.get("name")),
        ("origin contact phone", contact.get("phone")), ("emergency contact name", emergency.get("name")),
        ("emergency contact phone", emergency.get("phone")),
    ):
        if not str(value or "").strip():
            missing.append(label)
    return missing


def lines_text(quote) -> str:
    """The order lines in the same shape the paste box accepts."""

    rows = []
    for code, qty, layer, measure in _stored_lines(quote):
        if measure == "units":
            rows.append(f"{code} {qty} units")
        elif measure == "packs":
            rows.append(f"{code} {qty} packs")
        elif layer:
            rows.append(f"{code} {layer} {qty}")
        else:
            rows.append(f"{code} {qty}")
    return "\n".join(rows)


def _closed(quote) -> bool:
    return quote["status"] in FROZEN_STATUSES


def _closed_message(quote) -> str:
    if quote["status"] == "cancelled":
        return "This order is cancelled, so the SKUs and the stacking choice can no longer change."
    if quote["status"] == "book_unknown":
        return _refuse_locked(quote)
    if quote["status"] == "booking":
        return "This order is being booked, so the SKUs and the stacking choice can no longer change."
    return "This order is booked, so the SKUs and the stacking choice can no longer change."


_QUOTE_LIST = (
    "SELECT q.id, q.order_number, q.order_kind, q.status, q.dest_zip, q.created_at, "
    "u.name AS creator, c.name AS customer, c.city AS city "
    "FROM quotes q JOIN users u ON u.id = q.created_by "
    "LEFT JOIN customers c ON c.id = q.customer_id "
)


def list_quotes(db, term: str):
    """Recent quotes, or every quote matching an order, customer, ZIP, status, or booking.

    The list is the company desk, not only the signed-in user's own quotes.
    See ``may_work_quote``.
    """

    if not may_work_quote(g.user):
        abort(403)
    term = (term or "").strip()
    if not term:
        return db.execute(_QUOTE_LIST + "ORDER BY q.id DESC LIMIT 25").fetchall()
    like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return db.execute(
        _QUOTE_LIST + "WHERE q.order_number LIKE ? ESCAPE '\\' OR q.dest_zip LIKE ? ESCAPE '\\' "
        "OR q.order_kind LIKE ? ESCAPE '\\' OR q.status LIKE ? ESCAPE '\\' "
        "OR IFNULL(c.name, '') LIKE ? ESCAPE '\\' OR IFNULL(c.company, '') LIKE ? ESCAPE '\\' "
        "OR IFNULL(q.booking_json, '') LIKE ? ESCAPE '\\' OR IFNULL(q.selected_json, '') LIKE ? ESCAPE '\\' "
        "ORDER BY q.id DESC LIMIT 100",
        (like, like, like, like, like, like, like, like),
    ).fetchall()


def _customer_names(db):
    return db.execute("SELECT id, name, zip FROM customers ORDER BY name").fetchall()


_CUSTOMER_LABELS = {
    "name": "name", "company": "company", "contact_name": "contact", "phone": "phone", "email": "email",
    "line1": "street", "line2": "suite or dock", "city": "city", "state": "state", "zip": "ZIP",
}


def _quote_accessorials(quote, customer) -> list[str]:
    rates = _json(quote["rates_json"])
    if rates and rates.get("accessorials") is not None:
        return list(rates["accessorials"])
    stored = _json(quote["accessorials_json"])
    if stored is not None:
        return list(stored)
    return accessorials_of(customer)


# --- screens ------------------------------------------------------------------


def _render_home(form, search=""):
    db = get_db()
    return render_template(
        "home.html", recent=list_quotes(db, search), customers=_customer_names(db), search=search,
        status_text=STATUS_TEXT, form=form, attention=dispatch.attention(db),
    )


def _form_values() -> dict:
    keys = ("order_number", "customer_name", "dest_zip", "street", "city", "state", "lines", "needed_by", "rush")
    return {key: request.form.get(key, "") for key in keys}


def _units_lookup(db):
    def lookup(sku: str):
        row = db.execute(
            "SELECT units_per_case FROM skus WHERE sku = ? COLLATE NOCASE", (sku,)
        ).fetchone()
        return None if row is None else row["units_per_case"]

    return lookup


def _pdf_bytes() -> bytes:
    upload = request.files.get("order_pdf")
    if upload is None or not upload.filename:
        raise PdfReadError("Choose an order PDF. The form was left as it was.")
    return upload.read()


def _ordered_by_unit(db):
    def lookup(sku: str) -> bool:
        row = db.execute("SELECT * FROM skus WHERE sku = ? COLLATE NOCASE", (sku,)).fetchone()
        return row is not None and sellrules.value(row, "order_by") == "units"

    return lookup


def _read_order_pdf(db):
    try:
        return parse_order_pdf(_pdf_bytes(), _units_lookup(db), _ordered_by_unit(db))
    except PdfReadError:
        raise
    except Exception as error:
        raise PdfReadError("That PDF could not be read, so the form was left as it was.") from error


def _flash_skipped(db, parsed, saved: bool) -> None:
    for skip in parsed.skipped:
        if skip.reason == "not a product line":
            flash(f"Not a product line, left out of the order: {skip.text}", "warn")
        elif skip.reason == "dunnage":
            flash(f"Dunnage ignored; it is already in the can pallet: {skip.text}", "warn")
        else:
            flash(f"Shipping left out: {skip.text}", "warn")
    for note in parsed.warnings:
        flash(note, "warn")
    _flash_unknown_skus(db, parsed)
    if saved:
        flash("The PDF filled the lines. Update order lines to keep them.", "ok")
    else:
        flash("The PDF filled the form. Build pallets when it looks right.", "ok")


def _flash_unknown_skus(db, parsed) -> None:
    """A product SKU that is not on file stays a line and asks for its measurements."""

    already = " ".join(parsed.warnings)
    for line in parsed.lines:
        sku = line[0]
        if sku in already and "SKU master" in already:
            continue
        row = db.execute("SELECT 1 FROM skus WHERE sku = ? COLLATE NOCASE", (sku,)).fetchone()
        if row is not None or (_wbs_rules() and sets.parts(sku)):
            continue
        flash(
            f"{sku} is not in the SKU master. Fill in its length, width, height, and weight "
            "before a pallet can be built. No weight, dimensions, or freight class were guessed.",
            "warn",
        )


@bp.route("/")
@login_required
def home():
    term = (request.args.get("q") or "").strip()
    return _render_home(request.args, term)


@bp.route("/quotes", methods=["POST"])
@login_required
def create():
    errors: list[str] = []
    db = get_db()
    try:
        profile = "wbs" if current_app.config["SETTINGS"].wbs_profile else "generic"
        ref = parse_order_number(request.form.get("order_number"), profile=profile)
    except OrderError as error:
        ref = None
        errors.append(str(error))
    try:
        customer_name = clean_name(request.form.get("customer_name"))
    except CustomerError as error:
        customer_name = None
        errors.append(str(error))
    profile = find_by_name(db, customer_name) if customer_name else None
    typed_zip = (request.form.get("dest_zip") or "").strip()
    if typed_zip:
        try:
            dest_zip = parse_zip(typed_zip)
        except OrderError as error:
            dest_zip = None
            errors.append(str(error))
    elif profile is not None and str(profile["zip"] or "").strip():
        dest_zip = profile["zip"]
    else:
        dest_zip = None
        errors.append("Enter the five-digit ship-to ZIP code.")
    needed_by, needed_problem = dispatch.parse_needed_by(request.form.get("needed_by"))
    if needed_problem:
        errors.append(needed_problem)
    if not str(current_app.config["SETTINGS"].origin_zip or "").strip():
        errors.append("Set WBS_ORIGIN_ZIP or ORIGIN_JSON before quoting. The origin ZIP is not guessed.")
    lines, line_errors = parse_lines(request.form.get("lines"))
    errors.extend(line_errors)
    if errors:
        for error in errors:
            flash(error, "error")
        return _render_home(request.form), 400
    if profile is None:
        customer_id = create_stub(db, customer_name, g.user["id"], dest_zip)
    else:
        customer_id = profile["id"]
    fill_empty_address(
        db, customer_id, g.user["id"],
        request.form.get("street"), request.form.get("city"), request.form.get("state"),
        dest_zip,
    )
    cur = db.execute(
        "INSERT INTO quotes (order_number, order_kind, created_by, created_at, origin_zip, dest_zip, "
        "lines_json, customer_id, needed_by, rush) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ref.number, ref.kind, g.user["id"], now(), current_app.config["SETTINGS"].origin_zip, dest_zip,
         json.dumps(lines), customer_id, needed_by, 1 if request.form.get("rush") == "1" else 0),
    )
    log_event(db, cur.lastrowid, "created", order=ref.number, lines=len(lines), customer=customer_name)
    db.commit()
    return redirect(url_for("quotes.show", quote_id=cur.lastrowid))


@bp.route("/quotes/pdf", methods=["POST"])
@login_required
def read_pdf():
    """Fill the new-quote form from an order PDF. This does not create a quote."""

    db = get_db()
    form = _form_values()
    try:
        parsed = _read_order_pdf(db)
    except PdfReadError as error:
        flash(str(error), "error")
        return _render_home(form), 400
    form.update(
        order_number=parsed.order_number, customer_name=parsed.customer_name, dest_zip=parsed.zip,
        street=parsed.street, city=parsed.city, state=parsed.state, lines=parsed.lines_text(),
    )
    _flash_skipped(db, parsed, saved=False)
    return _render_home(form)


@bp.route("/quotes/<int:quote_id>")
@login_required
def show(quote_id: int, lines_override: str | None = None):
    db = get_db()
    quote = get_quote(quote_id)
    settings = current_app.config["SETTINGS"]
    prepared = read_order(db, quote)
    bundle, missing = make_bundle(db, quote)
    choice = quote["plan_choice"]
    live, rows, calculated, edits_stale = adjusted_plan(bundle, quote)
    edits = _json(quote["pallet_edits_json"])
    rates = _json(quote["rates_json"])
    selected = _json(quote["selected_json"])
    booking = _json(quote["booking_json"])
    snap = _json(quote["plan_json"])
    saved = display_plan(snap) if quote["status"] in FROZEN_STATUSES else None
    frozen = saved is not None
    plan = saved if frozen else live
    stale = bool(rates and snap and live and snap["fingerprint"] != fingerprint(live.handoff))
    if frozen and quote["status"] != "cancelled":
        stale = False
    p1 = client()
    events = db.execute(
        "SELECT e.at, e.kind, e.detail_json, u.name FROM events e LEFT JOIN users u ON u.id = e.user_id "
        "WHERE e.quote_id = ? ORDER BY e.id", (quote_id,)
    ).fetchall()
    customer = find_by_id(db, quote["customer_id"])
    editable = not _closed(quote)
    order, _order_missing = quote_lines(db, quote)
    wbs = _wbs_view(plan, quote, order) if plan is not None and settings.wbs_profile else None
    if wbs is not None and quote["rush"]:
        wbs = replace(wbs, piggyback=(), piggyback_note="")
    wbs_truck, wbs_block = None, ""
    if (
        selected and selected.get("carrier") == "WBS Truck" and selected.get("status") == "confirmed"
        and quote["status"] == "confirmed" and plan is not None
    ):
        wbs_truck, wbs_block = _wbs_booking_truck(
            current_app.config.get("WBS"), plan, quote["dest_zip"], order, selected,
            reefer=bool(quote["reefer"]),
        )
    if rates and rates.get("accessorials") is not None:
        checked_accessorials = list(rates["accessorials"])
    else:
        checked_accessorials = accessorials_of(customer)
    pickup_expired = _pickup_expired(rates)
    saved_pickup = (rates or {}).get("pickup")
    pickup_default = next_business_day().isoformat() if pickup_expired or not saved_pickup else saved_pickup
    pick_days = {}
    if rates:
        pickup = date.fromisoformat(rates["pickup"])
        pick_days = {name: pricing.delivery_day(o, pickup)[0] for name, o in _offer_lookup(rates).items()}
    nouns = {view["version"]: view["noun"] for view in prepared.views if view["version"]}
    nouns.update({sku: "can pallet" for view in prepared.views for sku in view.get("skus", ())})
    return render_template(
        "quote.html", rows_key=_rows_key(rows), rows=rows, edits=edits, edits_stale=edits_stale, valid_classes=VALID_CLASSES,
        versions=adjust.version_views(quote["versions_json"]), can_price=bool(sellrules.value(g.user, "can_price")),
        nouns=nouns, quote=quote, lines=prepared.views, missing=missing, bundle=bundle, plan=plan,
        needs_layer=prepared.needs_layer, needs_split=prepared.needs_split, can_change_layer=editable,
        full_height=full_height_order(db, quote),
        choice=choice, plan_labels=PLAN_LABELS, rates=rates, selected=selected, booking=booking, stale=stale,
        pickup_expired=pickup_expired,
        accessorial_choices=COMMON_ACCESSORIALS, checked_accessorials=checked_accessorials,
        pickup_default=pickup_default, have_key=p1 is not None,
        sandbox=bool(p1 and p1.sandbox), may_book=bool(p1 and (p1.sandbox or settings.allow_production_booking)),
        origin_missing=origin_problems(settings), events=events, status_text=STATUS_TEXT,
        roles=pricing.ROLE_TITLES, snap=snap, offer_for=_offer_lookup(rates), json=json,
        delivery=_delivery_for(rates, selected), frozen=frozen, customer=customer, editable=editable,
        lines_text=lines_text(quote) if lines_override is None else lines_override,
        wbs=wbs, wbs_truck=wbs_truck, wbs_block=wbs_block, delivery_plan=dispatch.view(quote, plan, order),
        today=date.today().isoformat(),
        pick_days=pick_days, from_pdf=lines_override is not None,
        customer_accessorials=accessorials_of(customer),
    )


@bp.route("/quotes/<int:quote_id>/pdf", methods=["POST"])
@login_required
def read_quote_pdf(quote_id: int):
    """Refill the editable lines from an order PDF. The quote is not saved."""

    db = get_db()
    quote = get_quote(quote_id)
    posted = request.form.get("lines")
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return redirect(url_for("quotes.show", quote_id=quote_id) + "#order")
    try:
        parsed = _read_order_pdf(db)
    except PdfReadError as error:
        flash(str(error), "error")
        return show(quote_id, lines_override=posted), 400
    _apply_parsed_ship_to(db, quote, parsed)
    _flash_skipped(db, parsed, saved=True)
    return show(quote_id, lines_override=parsed.lines_text())


def _apply_parsed_ship_to(db, quote, parsed) -> None:
    """Keep the PDF ship-to on this quote. A saved invoice address does not stay in its place."""

    if not parsed.zip or not quote["customer_id"]:
        return
    row = find_by_id(db, quote["customer_id"])
    if row is None or row["name"].casefold() != (parsed.customer_name or "").casefold():
        return
    fill_empty_address(
        db, quote["customer_id"], g.user["id"], parsed.street, parsed.city, parsed.state, parsed.zip,
    )
    if parsed.zip != quote["dest_zip"]:
        if not update_if_current(
            db, quote, dest_zip=parsed.zip, rates_json=None, selected_json=None, plan_json=None,
            plan_choice=None, status="new", wbs_region=None,
        ):
            db.rollback()
            flash(CHANGED, "error")
            return
        db.commit()
    else:
        db.commit()
    if parsed.street:
        flash(
            f"Ship-to from the PDF: {parsed.street}, {parsed.city} {parsed.state} {parsed.zip}.",
            "ok",
        )


def _offer_lookup(rates):
    return {o["carrier"]: o for o in (rates or {}).get("offers", [])}


def _delivery_offer(rates, selected) -> dict | None:
    """Delivery details from the confirmed offer, or the original rates offer when an older quote has none."""

    if isinstance(selected, dict) and ("transit_days" in selected or "delivery_date" in selected):
        return {"delivery_date": selected.get("delivery_date"), "transit_days": selected.get("transit_days")}
    saved = selected.get("offer") if isinstance(selected, dict) else None
    if isinstance(saved, dict) and ("transit_days" in saved or "delivery_date" in saved):
        return saved
    if not rates or not isinstance(selected, dict):
        return None
    return _offer_lookup(rates).get(selected.get("carrier"))


def _delivery_for(rates, selected):
    offer = _delivery_offer(rates, selected)
    if not (rates and offer):
        return None
    pickup = date.fromisoformat(rates["pickup"])
    day, estimated = pricing.delivery_day(offer, pickup)
    return {"date": day, "estimated": estimated}


def _dispatch_zip(settings) -> str:
    origin = settings.origin or {}
    return str((origin.get("address") or {}).get("postal_code") or "").strip()


def _pickup_expired(rates) -> bool:
    """The saved pickup cannot be booked. Same rule as the booking check."""

    if not rates or not rates.get("pickup"):
        return False
    try:
        pickup = date.fromisoformat(rates["pickup"])
    except ValueError:
        return True
    return pickup < date.today() or pickup.weekday() >= 5


# --- actions ------------------------------------------------------------------


def _hold_unknown(db, quote_id: int, **detail) -> None:
    """A dispatch whose result we cannot see. Another dispatch stays blocked."""

    update(db, quote_id, status="book_unknown")
    log_event(db, quote_id, "book_unknown", **detail)
    db.commit()


def _definite_rejection(status) -> bool:
    """A 4xx means Priority1 refused the dispatch. A 5xx may mean the shipment exists."""

    return isinstance(status, int) and 400 <= status <= 499


def _environment_mismatch(booking, p1) -> str | None:
    """Refuse a cancel when the saved booking and the current client are not the same environment."""

    saved = booking.get("sandbox") if isinstance(booking, dict) else None
    if not isinstance(saved, bool):
        return (
            "This booking does not record which Priority1 environment it was made in. "
            "The cancellation was not sent."
        )
    if saved == p1.sandbox:
        return None
    booked_in = "sandbox" if saved else "production"
    current = "sandbox" if p1.sandbox else "production"
    return (
        f"This booking was made in the Priority1 {booked_in}, but this server is pointed at {current}. "
        "The cancellation was not sent."
    )


def _wbs_not_bookable(decision) -> str:
    if decision.missing:
        why = "Missing: " + ", ".join(decision.missing) + "."
    elif decision.reason:
        why = decision.reason[0].upper() + decision.reason[1:] + "."
    else:
        why = decision.status + "."
    return (
        "This load cannot be booked on a WBS truck yet. "
        + why
        + " The price stays for comparison until a suitable truck is available."
    )


def _saved_piggyback(selected):
    """The saved piggyback route, True when one was chosen but not recorded, or None."""

    wbs = selected.get("wbs") if isinstance(selected, dict) else None
    if not isinstance(wbs, dict) or "piggyback" not in wbs:
        return None
    flag = wbs.get("piggyback")
    if not flag:
        return None
    return flag


def _wbs_booking_truck(setup, plan, dest_zip, lines, selected, reefer: bool = False) -> tuple[str | None, str]:
    """The truck this booking may use, and a reason when it may not.

    A piggyback price stays on the selected route and its combined load.
    Any other WBS price uses the fleet assignment for the incoming load alone.
    """

    saved = _saved_piggyback(selected)
    if saved is not None:
        if not isinstance(saved, dict):
            return None, "Choose the WBS price again so the piggyback route can be checked."
        offer = matching_piggyback(setup, plan, dest_zip, lines, saved, reefer=reefer)
        if offer is None:
            return None, (
                "That piggyback route cannot take this load anymore. "
                "Choose the WBS price again. No other truck was substituted."
            )
        return offer.truck, ""
    decision = truck_decision(setup, plan, dest_zip, lines, reefer=reefer)
    if not decision.placed or not decision.truck:
        return None, _wbs_not_bookable(decision)
    return decision.truck, ""


def _locked(quote) -> bool:
    return quote["status"] in ("booking", "booked", "book_unknown")


def _refuse_locked(quote):
    if quote["status"] == "book_unknown":
        return "This booking may already exist at Priority1. Check that shipment before changing the order."
    return "This order is booked, so the pallet plan can no longer change."


@bp.route("/quotes/<int:quote_id>/layer", methods=["POST"])
@login_required
def choose_layer(quote_id: int):
    """Store the 10- or 11-layer version on one line and build later plans from that SKU."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#order")
    if quote["status"] in FROZEN_STATUSES:
        flash("This order is cancelled." if quote["status"] == "cancelled" else _refuse_locked(quote), "error")
        return back
    try:
        index = int(request.form.get("index", ""))
        layer = int(request.form.get("layer", ""))
    except ValueError:
        flash("Choose 10 or 11 layers.", "error")
        return back
    lines = _stored_lines(quote)
    if layer not in (10, 11) or not 0 <= index < len(lines):
        flash("Choose 10 or 11 layers.", "error")
        return back
    code, qty, stored_layer, _measure = lines[index]
    # The pasted code can be a prefix of the real SKU ("CAN12" from "CAN12 10").
    # Layer versions live on that SKU's family, so resolve the line before looking them up.
    found = resolve_line(db, code, stored_layer)
    anchor = found["row"]["sku"] if found.get("row") is not None else code
    match = next((row for row in versions_for(db, anchor) if row["layer_count"] == layer), None)
    if match is None:
        flash(f"There is no {layer}-layer version of {anchor}.", "error")
        return back
    stored = []
    for i, (line_code, line_qty, line_layer, line_measure) in enumerate(lines):
        if i == index:
            # The version SKU carries the layer. A unit count stays units, or the
            # next build would multiply that count by units per case.
            chosen = [match["sku"], line_qty, line_measure] if line_measure != "cases" else [match["sku"], line_qty]
            stored.append(chosen)
        elif line_measure != "cases":
            stored.append([line_code, line_qty, line_measure])
        elif line_layer is None:
            stored.append([line_code, line_qty])
        else:
            stored.append([line_code, line_qty, line_layer])
    if not update_if_current(
        db, quote, lines_json=json.dumps(stored), pallet_edits_json=None, rates_json=None, selected_json=None, plan_json=None,
        plan_choice=None, status="new",
    ):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "layer_choice", sku=match["sku"], layer=layer, line=index)
    db.commit()
    flash(f"Building {match['sku']} as {layer} layers.", "ok")
    return back


@bp.route("/quotes/<int:quote_id>/cans", methods=["POST"])
@login_required
def choose_split(quote_id: int):
    """Which half or full-height can pallets to send for one line."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#cans")
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return back
    index = request.form.get("index", "")
    view = next((v for v in read_order(db, quote).views if str(v["index"]) == index and v.get("split")), None)
    if view is None:
        flash("That line has no can pallets to choose.", "error")
        return back
    counts, problem = cansplit.parse_choice(view["split"], request.form)
    if counts is None:
        flash(problem, "error")
        return back
    if not request.form.get("agreed"):
        flash("Tick that the customer agreed to this split.", "error")
        return back
    splits = _json(quote["can_split_json"]) or {}
    splits[index] = {"code": view["sku"], "counts": counts, "by": g.user["name"]}
    if not update_if_current(
        db, quote, can_split_json=json.dumps(splits), pallet_edits_json=None, rates_json=None,
        selected_json=None, plan_json=None, plan_choice=None, status="new",
    ):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "can_split", code=view["sku"], counts=counts, agreed=True)
    db.commit()
    return back


@bp.route("/quotes/<int:quote_id>/stacking", methods=["POST"])
@login_required
def choose_stacking(quote_id: int):
    db = get_db()
    quote = get_quote(quote_id)
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return redirect(url_for("quotes.show", quote_id=quote_id))
    bundle, _ = make_bundle(db, quote)
    choice = request.form.get("plan", "")
    if bundle is None or bundle.rejected or choice not in {o.plan for o in bundle.stacking_review.options}:
        flash("Pick one of the listed pallet plans.", "error")
        return redirect(url_for("quotes.show", quote_id=quote_id))
    if not update_if_current(db, quote, plan_choice=choice, pallet_edits_json=None, rates_json=None, selected_json=None, plan_json=None, status="new"):
        db.rollback()
        flash(CHANGED, "error")
        return redirect(url_for("quotes.show", quote_id=quote_id))
    log_event(db, quote_id, "stacking_choice", plan=choice, issues=len(bundle.stacking_review.issues))
    db.commit()
    return redirect(url_for("quotes.show", quote_id=quote_id) + "#quote")


@bp.route("/quotes/<int:quote_id>/lines", methods=["POST"])
@login_required
def edit_lines(quote_id: int):
    """Replace the SKUs and quantities. Allowed until the quote is booked."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#order")
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return back
    lines, errors = parse_lines(request.form.get("lines"))
    if errors:
        for error in errors:
            flash(error, "error")
        return back
    before = lines_text(quote).splitlines()
    if not update_if_current(
        db, quote, lines_json=json.dumps(lines), can_split_json=None, pallet_edits_json=None, rates_json=None,
        selected_json=None, plan_json=None, plan_choice=None, status="new",
    ):
        db.rollback()
        flash(CHANGED, "error")
        return back
    after = lines_text(get_quote(quote_id)).splitlines()
    log_event(db, quote_id, "lines", lines=len(lines),
              removed=list((Counter(before) - Counter(after)).elements()),
              added=list((Counter(after) - Counter(before)).elements()))
    db.commit()
    flash("Order lines updated. Get rates again before choosing a carrier.", "ok")
    return back


@bp.route("/quotes/<int:quote_id>/customer", methods=["POST"])
@login_required
def save_customer(quote_id: int):
    """Write the ship-to and accessorials onto the customer profile."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#customer")
    if _closed(quote):
        flash(_closed_message(quote) + " Update the customer from Customers for the next quote.", "error")
        return back
    fields, errors = parse_profile(request.form)
    if errors:
        for error in errors:
            flash(error, "error")
        return back
    # See a booking that landed during this request before either write, then
    # keep the profile and the quote in one transaction.
    db.commit()
    row = find_by_id(db, quote["customer_id"]) if quote["customer_id"] else None
    # This form no longer asks for delivery needs, so it must not clear the saved ones.
    if request.form.get("keep_needs") and row is not None:
        fields["accessorials"] = accessorials_of(row)
    changed = [
        _CUSTOMER_LABELS[key] for key in _CUSTOMER_LABELS
        if (str(row[key] or "") if row is not None else "") != fields[key]
    ]
    if row is None:
        other = find_by_name(db, fields["name"])
        customer_id = other["id"] if other is not None else create_stub(db, fields["name"], g.user["id"], fields["zip"])
    else:
        customer_id = row["id"]
    problem = write_profile(db, customer_id, g.user["id"], fields)
    if problem:
        db.rollback()
        flash(problem, "error")
        return back
    columns = {"customer_id": customer_id}
    if fields["zip"] != quote["dest_zip"]:
        columns.update(dest_zip=fields["zip"], rates_json=None, selected_json=None, plan_json=None,
                       plan_choice=None, status="new", wbs_region=None)
    if not update_if_current(db, quote, commit_first=False, **columns):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "customer", name=fields["name"], zip=fields["zip"], accessorials=fields["accessorials"],
              changed=changed)
    db.commit()
    flash(f"Saved {fields['name']}. The next quote for this customer starts from this address.", "ok")
    return back


@bp.route("/quotes/<int:quote_id>/reefer", methods=["POST"])
@login_required
def set_reefer(quote_id: int):
    """Mark this shipment refrigerated, or leave it on a dry truck."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#wbs")
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return back
    wanted = 1 if request.form.get("reefer") else 0
    if not update_if_current(db, quote, reefer=wanted):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "reefer", reefer=bool(wanted))
    db.commit()
    flash("This shipment needs a reefer." if wanted else "This shipment stays on a dry truck.", "ok")
    return back


@bp.route("/quotes/<int:quote_id>/wbs-region", methods=["POST"])
@login_required
def set_wbs_region(quote_id: int):
    """Price this shipment's WBS truck at a chosen region, or go back to the ZIP."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#wbs")
    if not _wbs_rules():
        abort(404)
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return back
    region = request.form.get("region", "")
    if region and region not in region_prices(current_app.config.get("WBS")):
        flash("That is not a WBS region. Nothing changed.", "error")
        return back
    if region == (quote["wbs_region"] or ""):
        return back
    columns = {"wbs_region": region or None}
    # A saved WBS price belongs to the old region, so it cannot be booked.
    selected = _json(quote["selected_json"])
    if selected and selected.get("carrier") == "WBS Truck":
        columns.update(selected_json=None, status="quoted" if quote["rates_json"] else "new")
    if not update_if_current(db, quote, **columns):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "wbs_region", region=region)
    db.commit()
    flash(f"WBS price now uses {region}." if region else "WBS region now follows the ZIP.", "ok")
    return back


@bp.route("/quotes/<int:quote_id>/wbs", methods=["POST"])
@login_required
def use_wbs(quote_id: int):
    """Keep the calculator's WBS price. Nothing here calls Priority1."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#wbs")
    if not _wbs_rules():
        abort(404)
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return back
    customer = find_by_id(db, quote["customer_id"])
    order, _order_missing = quote_lines(db, quote)
    bundle, _ = make_bundle(db, quote, _quote_accessorials(quote, customer))
    plan, rows, _calculated, _stale = adjusted_plan(bundle, quote)
    if plan is None:
        flash("Settle the SKUs and the stacking choice before using the WBS price.", "error")
        return back
    priced, offer = piggyback_choice(
        current_app.config.get("WBS"), plan, quote["dest_zip"], request.form.get("piggyback", ""), order,
        measure=current_app.config.get("DRIVING"), destination=quote["dest_zip"],
        reefer=bool(quote["reefer"]), region=quote["wbs_region"] or "",
    )
    if priced is None:
        flash("There is no WBS price for this ZIP. No price was guessed.", "error")
        return back
    if request.form.get("piggyback", "") != "" and offer is None:
        flash("That piggyback route is not available for this load.", "error")
        return back
    if offer is not None and quote["rush"]:
        flash("A rush order is not piggybacked. Robert and Doug schedule it.", "error")
        return back
    price = priced.price if offer is None else offer.discounted_price
    if price is None:
        flash("The piggyback discount is not in the rate file, so the price was left unchanged.", "error")
        return back
    if priced.region:
        notes = [f"WBS truck price for {priced.region}. First pallet is the region tier. No carrier markup and no Priority1 re-quote."]
    elif priced.measured:
        notes = ["WBS truck price from straight-line miles to the ZIP center. No carrier markup and no Priority1 re-quote."]
    else:
        notes = ["WBS truck price from the rate file. No carrier markup and no Priority1 re-quote."]
    if quote["wbs_region"]:
        notes.append("The salesperson chose this region. It did not come from the ZIP.")
    if offer is not None:
        notes.append(
            f"Piggyback on {offer.truck} ({offer.route_date.isoformat()})."
        )
    record = {
        "status": "confirmed", "carrier": priced.carrier, "final_cost": price, "customer_price": price,
        "markup": None, "costs": [price], "clean_costs": [price], "discarded_costs": [], "tier_changed": False,
        "notes": notes, "offer_id": None, "role": "wbs", "shown_cost": price, "shown_customer_price": price,
        "wbs": {
            "price": priced.price, "miles": priced.miles, "origin": priced.origin, "zip": priced.zip,
            "pallet_count": priced.pallet_count, "initial_pallet_fee": priced.initial_pallet_fee,
            "distance_charge": priced.distance_charge, "extra_pallet_fee": priced.extra_pallet_fee,
            "fuel_surcharge": priced.fuel_surcharge,
            "fuel_surcharge_percent": priced.fuel_surcharge_percent,
            "region": priced.region,
            "region_override": bool(quote["wbs_region"]),
            "piggyback": None if offer is None else {
                "truck": offer.truck,
                "route_date": offer.route_date.isoformat(),
                "origin": offer.origin,
            },
        },
    }
    new_snap = snapshot(plan, quote["plan_choice"], rows, (_json(quote["pallet_edits_json"]) or {}).get("by", ""))
    previous = _json(quote["plan_json"])
    columns = {
        "plan_json": json.dumps(new_snap),
        "selected_json": json.dumps(record),
        "status": "confirmed",
        "versions_json": adjust.add_version(
            quote["versions_json"], record, new_snap, lines_text(quote).splitlines(), g.user["name"], now()),
    }
    # Carrier rates were priced against the plan saved with them. A different
    # plan must not keep those rates, or a later carrier choice books the old price.
    saved_fingerprint = previous.get("fingerprint") if previous else None
    if saved_fingerprint != new_snap["fingerprint"]:
        columns["rates_json"] = None
    if not update_if_current(db, quote, **columns):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "wbs_price", price=price, piggyback=offer is not None)
    db.commit()
    return redirect(url_for("quotes.show", quote_id=quote_id) + "#confirm")


@bp.route("/quotes/<int:quote_id>/rates", methods=["POST"])
@login_required
def get_rates(quote_id: int):
    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#quote")
    if _locked(quote):
        flash("This booking may already exist at Priority1. Check that shipment before re-quoting."
              if quote["status"] == "book_unknown" else "This order is booked, so it cannot be re-quoted.", "error")
        return back
    codes = [c for c in request.form.getlist("accessorial") if c in ACCESSORIAL_CODES]
    try:
        pickup = date.fromisoformat(request.form.get("pickup", ""))
    except ValueError:
        flash("Pick a pickup date.", "error")
        return back
    if pickup < date.today() or pickup.weekday() >= 5:
        flash("Pickup has to be a weekday that is today or later.", "error")
        return back
    if full_height_order(db, quote):
        flash("Full-height can pallets go on our own truck only. Use the WBS price.", "error")
        return back
    bundle, missing = make_bundle(db, quote, codes)
    plan, rows, _calculated, _stale = adjusted_plan(bundle, quote)
    if plan is None:
        if read_order(db, quote).needs_split:
            flash("Choose how the cans ship before asking for rates.", "error")
        elif read_order(db, quote).needs_layer:
            flash("Choose 10 or 11 layers before asking for rates.", "error")
        else:
            flash("Settle the SKU data and the stacking choice before asking for rates.", "error")
        return back
    p1 = client()
    if p1 is None:
        flash("No Priority1 key is set. Start the app with P1_API_KEY set.", "error")
        return back
    if not str(quote["origin_zip"] or "").strip():
        flash("Set WBS_ORIGIN_ZIP or ORIGIN_JSON before asking for rates. The origin ZIP is not guessed.", "error")
        return back
    try:
        rates = pricing.run_rates(p1, plan, quote["origin_zip"], quote["dest_zip"], pickup, codes)
    except pricing.RateError as error:
        flash(str(error), "error")
        log_event(db, quote_id, "rates_failed", error=str(error))
        db.commit()
        return back
    snap = snapshot(plan, quote["plan_choice"], rows, (_json(quote["pallet_edits_json"]) or {}).get("by", ""))
    if not update_if_current(
        db, quote, plan_json=json.dumps(snap), rates_json=json.dumps(rates),
        accessorials_json=json.dumps(codes), pickup_date=pickup.isoformat(), selected_json=None, status="quoted",
    ):
        db.rollback()
        flash(CHANGED, "error")
        return back
    if request.form.get("save_needs") and quote["customer_id"]:
        db.execute("UPDATE customers SET accessorials_json = ?, updated_by = ?, updated_at = ? WHERE id = ?",
                   (json.dumps(codes), g.user["id"], now(), quote["customer_id"]))
    log_event(db, quote_id, "rates", offers=len(rates["offers"]), picks=[p["carrier"] for p in rates["picks"]],
              prices=[[p["carrier"], p["customer_price"]] for p in rates["picks"]],
              accessorials=codes, throttled=rates["throttled"])
    db.commit()
    if rates["throttled"]:
        flash(f"{', '.join(rates['throttled'])} was rate limited, so other carriers' prices may be high. "
              "Wait a minute and get rates again.", "warn")
    return back


@bp.route("/quotes/<int:quote_id>/select", methods=["POST"])
@login_required
def select_carrier(quote_id: int):
    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#confirm")
    rates, snap = _json(quote["rates_json"]), _json(quote["plan_json"])
    if _locked(quote) or not rates:
        flash("This booking may already exist at Priority1. Check that shipment before choosing a carrier."
              if quote["status"] == "book_unknown" else "Get rates before choosing a carrier.", "error")
        return back
    carrier = request.form.get("carrier", "")
    offer = _offer_lookup(rates).get(carrier)
    if offer is None:
        flash("That carrier is not in these rates.", "error")
        return back
    bundle, _ = make_bundle(db, quote, rates["accessorials"])
    plan = adjusted_plan(bundle, quote)[0]
    if plan is None or fingerprint(plan.handoff) != snap["fingerprint"]:
        flash("The pallets changed since these rates. Get rates again.", "error")
        return back
    p1 = client()
    if p1 is None:
        flash("No Priority1 key is set. Start the app with P1_API_KEY set.", "error")
        return back
    first = {
        "cost": offer["total"], "throttled": rates["throttled"], "offer_id": offer["id"],
        "transit_days": offer.get("transit_days"), "delivery_date": offer.get("delivery_date"),
        "service_level": offer.get("service_level"),
    }
    record = pricing.confirm_selected(
        p1, rates["request"], carrier, first, current_app.config["SETTINGS"].confirm_delays,
        current_app.config["SLEEP"],
    )
    pick = next((p for p in rates["picks"] if p["carrier"] == carrier), None)
    record["role"] = pick["role"] if pick else None
    record["shown_cost"] = offer["total"]
    record["shown_customer_price"] = next(
        (c["customer_price"] for c in rates["considered"] if c["carrier"] == carrier), None)
    columns = {"selected_json": json.dumps(record),
               "status": "confirmed" if record["status"] == "confirmed" else "quoted"}
    if record["status"] == "confirmed":
        columns["versions_json"] = adjust.add_version(
            quote["versions_json"], record, snap, lines_text(quote).splitlines(), g.user["name"], now())
    if not update_if_current(db, quote, **columns):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "price_check", carrier=carrier, status=record["status"], costs=record["costs"],
              final=record["final_cost"], customer_price=record.get("customer_price"))
    db.commit()
    if record["status"] != "confirmed":
        flash("The price did not settle, so it cannot be booked yet. See the readings below.", "warn")
    return back


def _book_wbs(db, quote, selected, snap, back):
    """Record our own truck. Priority1 is not called."""

    quote_id = quote["id"]
    if request.form.get("agree") != "1":
        flash("Tick the box to confirm the booking.", "error")
        return back
    if request.form.get("expect_cents", "") != str(round(selected["customer_price"] * 100)):
        flash("The price changed since you opened this page. Check it and book again.", "error")
        return back
    ship_to, errors = _ship_to(request.form, quote)
    if errors:
        for error in errors:
            flash(error, "error")
        return back
    customer = find_by_id(db, quote["customer_id"])
    bundle, _ = make_bundle(db, quote, _quote_accessorials(quote, customer))
    plan = adjusted_plan(bundle, quote)[0]
    if plan is None or not snap or fingerprint(plan.handoff) != snap["fingerprint"]:
        flash("The pallets changed since this WBS price was saved. Choose the WBS price again.", "error")
        return back
    order, _missing = quote_lines(db, quote)
    truck, block = _wbs_booking_truck(
        current_app.config.get("WBS"), plan, quote["dest_zip"], order, selected, reefer=bool(quote["reefer"]),
    )
    if not truck:
        flash(block, "error")
        return back
    remember_ship_to(db, quote["customer_id"], g.user["id"], ship_to, quote["dest_zip"])
    db.commit()
    claimed = db.execute(
        "UPDATE quotes SET status = 'booking', version = version + 1 "
        "WHERE id = ? AND version = ? AND status = 'confirmed'",
        (quote_id, quote["version"]),
    )
    db.commit()
    if claimed.rowcount != 1:
        flash("This order is already being booked.", "error")
        return back
    destination = {
        "address": {"line1": ship_to["line1"], "line2": ship_to["line2"], "city": ship_to["city"],
                    "state": ship_to["state"], "postal_code": quote["dest_zip"], "country": "US"},
        "contact": {"company": ship_to["company"], "name": ship_to["name"], "phone": ship_to["phone"],
                    "email": ship_to["email"]},
    }
    record = {
        "shipment_id": None, "bol_number": None, "pickup_number": None, "estimated_delivery": None,
        "messages": ["Booked on the WBS truck. Nothing was sent to Priority1."],
        "bol_url": None, "pallet_label_url": None, "ship_to": destination, "sandbox": False, "local": True,
        "carrier": "WBS Truck", "truck": truck, "booked_at": now(),
        "quoted_customer_price": selected["customer_price"],
    }
    update(db, quote_id, booking_json=json.dumps(record), status="booked")
    log_event(db, quote_id, "booked", carrier="WBS Truck", truck=truck, local=True,
              price=selected["customer_price"])
    db.commit()
    flash(f"Booked on the WBS truck ({truck}). Nothing was sent to Priority1.", "ok")
    return back


def _ship_to(form, quote) -> tuple[dict, list[str]]:
    fields = {
        "company": form.get("company", "").strip(), "name": form.get("contact_name", "").strip(),
        "phone": form.get("phone", "").strip(), "email": form.get("email", "").strip(),
        "line1": form.get("line1", "").strip(), "line2": form.get("line2", "").strip(),
        "city": form.get("city", "").strip(), "state": form.get("state", "").strip().upper(),
    }
    errors = []
    for key, label in (("company", "company"), ("name", "contact name"), ("phone", "phone"),
                       ("line1", "street address"), ("city", "city")):
        if not fields[key]:
            errors.append(f"Enter the ship-to {label}.")
    if len(fields["state"]) != 2 or not fields["state"].isalpha():
        errors.append("Enter the ship-to state as two letters.")
    return fields, errors


@bp.route("/quotes/<int:quote_id>/book", methods=["POST"])
@login_required
def book(quote_id: int):
    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#book")
    settings = current_app.config["SETTINGS"]
    rates, selected, snap = _json(quote["rates_json"]), _json(quote["selected_json"]), _json(quote["plan_json"])
    if quote["status"] == "book_unknown":
        flash("The last booking attempt may have gone through. Check Priority1 before booking again. "
              "This order will not be dispatched again until then.", "error")
        return back
    if quote["status"] != "confirmed" or not selected or selected.get("status") != "confirmed":
        flash("Confirm the carrier price before booking.", "error")
        return back
    if selected.get("carrier") == "WBS Truck":
        return _book_wbs(db, quote, selected, snap, back)
    p1 = client()
    if p1 is None or not (p1.sandbox or settings.allow_production_booking):
        flash("Booking is limited to the Priority1 sandbox on this server.", "error")
        return back
    if request.form.get("agree") != "1":
        flash("Tick the box to confirm the booking.", "error")
        return back
    if request.form.get("expect_cents", "") != str(round(selected["customer_price"] * 100)):
        flash("The price changed since you opened this page. Check it and book again.", "error")
        return back
    missing_origin = origin_problems(settings)
    if missing_origin:
        flash("Fill in instance/origin.json first: " + ", ".join(missing_origin) + ".", "error")
        return back
    if _dispatch_zip(settings) != str(quote["origin_zip"]).strip():
        flash("The ship-from ZIP no longer matches the ZIP these rates used. Start a new quote.", "error")
        return back
    ship_to, errors = _ship_to(request.form, quote)
    if errors:
        for error in errors:
            flash(error, "error")
        return back
    remember_ship_to(db, quote["customer_id"], g.user["id"], ship_to, quote["dest_zip"])
    bundle, _ = make_bundle(db, quote, rates["accessorials"])
    plan = adjusted_plan(bundle, quote)[0]
    if plan is None or fingerprint(plan.handoff) != snap["fingerprint"]:
        flash("The pallets changed since the price was confirmed. Get rates again.", "error")
        return back
    pickup = date.fromisoformat(rates["pickup"])
    if pickup < date.today() or pickup.weekday() >= 5:
        flash("That pickup date has passed or is not a weekday. Get rates again before booking.", "error")
        return back
    offer = _offer_lookup(rates)[selected["carrier"]]
    delivery = pricing.delivery_day(_delivery_offer(rates, selected) or offer, pickup)[0] or pickup
    destination = {
        "address": {"line1": ship_to["line1"], "line2": ship_to["line2"], "city": ship_to["city"],
                    "state": ship_to["state"], "postal_code": quote["dest_zip"], "country": "US"},
        "contact": {"company": ship_to["company"], "name": ship_to["name"], "phone": ship_to["phone"],
                    "email": ship_to["email"]},
    }
    body = dispatch_request(
        selected["offer_id"], handoff_from(snap), settings.origin, destination, pickup, delivery,
        quote["order_number"], settings.origin.get("emergency", {}),
        pickup_note=request.form.get("pickup_note", "").strip()[:200],
        delivery_note=request.form.get("delivery_note", "").strip()[:200],
    )
    db.commit()
    claimed = db.execute(
        "UPDATE quotes SET status = 'booking', version = version + 1 "
        "WHERE id = ? AND version = ? AND status = 'confirmed'",
        (quote_id, quote["version"]),
    )
    db.commit()
    if claimed.rowcount != 1:
        db.rollback()
        fresh = db.execute("SELECT status FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        if fresh is not None and fresh["status"] == "book_unknown":
            flash("The last booking attempt may have gone through. Check Priority1 before booking again. "
                  "This order will not be dispatched again until then.", "error")
        elif fresh is not None and fresh["status"] in ("booking", "booked"):
            flash("This order is already being booked.", "error")
        else:
            flash(CHANGED, "error")
        return back
    try:
        status, response = p1.dispatch(body)
    except RuntimeError as error:
        _hold_unknown(db, quote_id, error=str(error))
        flash(f"{error}. Priority1 may already have this shipment. "
              "This order will not be dispatched again until that is checked.", "error")
        return back
    if status in (200, 201) and not isinstance(response, dict):
        detail = short_reason(response if isinstance(response, str) else "", 240)
        _hold_unknown(db, quote_id, http=status, detail=detail)
        flash("Priority1 answered, but the booking result could not be read. "
              "This order will not be dispatched again until the shipment is checked.", "error")
        return back
    if status not in (200, 201) or not isinstance(response, dict):
        detail = short_reason(json.dumps(response) if not isinstance(response, str) else response, 240)
        if _definite_rejection(status):
            update(db, quote_id, status="confirmed")
            flash(f"Priority1 did not accept the booking (HTTP {status}): {detail}", "error")
            log_event(db, quote_id, "book_failed", http=status, detail=detail)
            db.commit()
            return back
        _hold_unknown(db, quote_id, http=status, detail=detail)
        flash(f"Priority1 did not answer clearly (HTTP {status}): {detail}. "
              "The shipment may already exist. This order will not be dispatched again until that is checked.",
              "error")
        return back
    try:
        shipment = parse_dispatch(response)
    except (TypeError, ValueError, AttributeError):
        shipment = None
    if shipment is None or shipment.shipment_id is None:
        _hold_unknown(db, quote_id, http=status, detail=short_reason(json.dumps(response), 240))
        flash("Priority1 answered, but the booking result could not be read. "
              "This order will not be dispatched again until the shipment is checked.", "error")
        return back
    record = {**shipment.__dict__, "messages": list(shipment.messages), "ship_to": destination,
              "sandbox": p1.sandbox, "carrier": selected["carrier"], "booked_at": now(),
              "quoted_customer_price": selected["customer_price"]}
    update(db, quote_id, booking_json=json.dumps(record), status="booked")
    log_event(db, quote_id, "booked", shipment=shipment.shipment_id, bol=shipment.bol_number,
              carrier=selected["carrier"], sandbox=p1.sandbox)
    db.commit()
    flash("Booked in the Priority1 sandbox." if p1.sandbox else "Booked.", "ok")
    return back


@bp.route("/quotes/<int:quote_id>/cancel", methods=["POST"])
@login_required
def cancel(quote_id: int):
    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#book")
    booking = _json(quote["booking_json"])
    if quote["status"] != "booked" or not booking:
        flash("There is no booking to cancel.", "error")
        return back
    if booking.get("local"):
        if request.form.get("agree") != "1":
            flash("Tick the box to confirm the cancellation.", "error")
            return back
        update(db, quote_id, status="cancelled")
        log_event(db, quote_id, "cancelled", carrier="WBS Truck", local=True)
        db.commit()
        flash("WBS truck booking cancelled. Nothing was sent to Priority1.", "ok")
        return back
    if booking.get("shipment_id") is None:
        flash("There is no booking to cancel.", "error")
        return back
    if request.form.get("agree") != "1":
        flash("Tick the box to confirm the cancellation.", "error")
        return back
    p1 = client()
    if p1 is None:
        flash("No Priority1 key is set. Start the app with P1_API_KEY set.", "error")
        return back
    mismatch = _environment_mismatch(booking, p1)
    if mismatch:
        flash(mismatch, "error")
        return back
    try:
        status, response = p1.cancel(booking["shipment_id"])
    except RuntimeError as error:
        flash(f"{error}. The booking is still active.", "error")
        return back
    if status not in (200, 204):
        detail = short_reason(json.dumps(response) if not isinstance(response, str) else response, 240)
        flash(f"Priority1 did not cancel the booking (HTTP {status}): {detail}", "error")
        log_event(db, quote_id, "cancel_failed", http=status, detail=detail)
        db.commit()
        return back
    update(db, quote_id, status="cancelled")
    log_event(db, quote_id, "cancelled", shipment=booking["shipment_id"])
    db.commit()
    flash("Booking cancelled.", "ok")
    return back


@bp.route("/quotes/<int:quote_id>/pallets", methods=["POST"])
@login_required
def edit_pallets(quote_id: int):
    """Save hand-corrected pallets, or go back to the calculated ones. Rates have to be pulled again."""

    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#pallets")
    if _closed(quote):
        flash(_closed_message(quote), "error")
        return back
    bundle, _ = make_bundle(db, quote)
    _plan, rows, calculated, _stale = adjusted_plan(bundle, quote)
    if calculated is None:
        flash("Settle the SKUs and the stacking choice before editing pallets.", "error")
        return back
    record = None
    if request.form.get("action") != "reset":
        base = fingerprint(calculated.handoff)
        # The form was drawn from a particular list; row numbers mean nothing against another one.
        if request.form.get("shown") != _rows_key(rows):
            flash("The pallets changed since you opened this page. Check them and save again.", "error")
            return back
        try:
            changed = adjust.parse_pallet_form(request.form, calculated, rows)
            if changed is not None:
                record = adjust.edit_record(changed, base, request.form.get("reason"), g.user["name"], now())
        except adjust.AdjustError as error:
            flash(str(error), "error")
            return back
    if record is None and not quote["pallet_edits_json"]:
        flash("No pallet figures changed.", "ok")
        return back
    if not update_if_current(
        db, quote, pallet_edits_json=json.dumps(record) if record else None, rates_json=None,
        selected_json=None, plan_json=None, status="new",
    ):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "pallet_edit", reason=record["reason"] if record else "",
              pallets=[[r["weight_lb"], r["length_in"], r["width_in"], r["height_in"], r["freight_class"]]
                       for r in record["pallets"]] if record else None)
    db.commit()
    flash("Pallets saved. Price this shipment again." if record else "Back to the calculated pallets.", "ok")
    return back


def _rows_key(rows) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]


@bp.route("/quotes/<int:quote_id>/price", methods=["POST"])
@login_required
def change_price(quote_id: int):
    """Set the customer price by hand, or undo that. Only people given price permission."""

    if not sellrules.value(g.user, "can_price"):
        abort(403)
    db = get_db()
    quote = get_quote(quote_id)
    back = redirect(url_for("quotes.show", quote_id=quote_id) + "#confirm")
    selected = _json(quote["selected_json"])
    if quote["status"] != "confirmed" or not selected or selected.get("status") != "confirmed":
        flash("A price can be changed after it is confirmed and before it is booked.", "error")
        return back
    if request.form.get("expect_cents", "") != str(round(selected["customer_price"] * 100)):
        flash("The price changed since you opened this page. Check it and try again.", "error")
        return back
    try:
        if request.form.get("action") == "undo":
            if not selected.get("override"):
                return back
            record = adjust.undo_override(selected)
            detail = {"undone": True, "price": record["customer_price"]}
        else:
            price, reason = adjust.parse_price(request.form)
            record = adjust.override_price(selected, price, reason, g.user["name"], now())
            detail = dict(record["override"])
    except adjust.AdjustError as error:
        flash(str(error), "error")
        return back
    versions = adjust.add_version(
        quote["versions_json"], record, _json(quote["plan_json"]), lines_text(quote).splitlines(),
        g.user["name"], now())
    if not update_if_current(db, quote, selected_json=json.dumps(record), versions_json=versions):
        db.rollback()
        flash(CHANGED, "error")
        return back
    log_event(db, quote_id, "price_override", carrier=record["carrier"], **detail)
    db.commit()
    flash(f"Customer price is now ${record['customer_price']:,.2f}.", "ok")
    return back
