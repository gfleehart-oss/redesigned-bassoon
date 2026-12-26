"""Customer profiles: the ship-to address and the accessorials that go with it.

A profile is one row. Later quotes for that customer reuse it instead of
pasting the address and the liftgate choice again.
"""

from __future__ import annotations

import json

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from integrations.priority1 import COMMON_ACCESSORIALS
from web.auth import login_required
from web.db import get_db, now
from web.orders import OrderError, parse_zip

bp = Blueprint("customers", __name__)

ACCESSORIAL_CODES = {code for code, _ in COMMON_ACCESSORIALS}
_ADDRESS_KEYS = ("company", "contact_name", "phone", "email", "line1", "line2", "city", "state", "zip")


class CustomerError(ValueError):
    pass


def clean_name(text: str | None) -> str:
    name = " ".join((text or "").split())
    if not name or len(name) > 120:
        raise CustomerError("Enter the customer name.")
    return name


def profile_form(row) -> dict:
    form = {key: "" for key in ("name", "company", "contact_name", "phone", "email", "line1", "line2", "city", "state", "zip")}
    form["accessorials"] = []
    form["id"] = None
    if row is None:
        return form
    for key in form:
        if key in ("accessorials", "id"):
            continue
        form[key] = row[key] or ""
    form["accessorials"] = accessorials_of(row)
    form["id"] = row["id"]
    return form


def accessorials_of(row) -> list[str]:
    if row is None:
        return []
    try:
        raw = json.loads(row["accessorials_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [code for code in raw if code in ACCESSORIAL_CODES]


def find_by_name(db, name: str):
    return db.execute("SELECT * FROM customers WHERE name = ?", (name,)).fetchone()


def find_by_id(db, customer_id: int):
    if not customer_id:
        return None
    return db.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()


def parse_profile(form) -> tuple[dict, list[str]]:
    """Name, address, and accessorials from a form. Zip is required; the rest can wait."""

    errors: list[str] = []
    try:
        name = clean_name(form.get("customer_name") or form.get("name"))
    except CustomerError as error:
        name = ""
        errors.append(str(error))
    fields = {"name": name}
    for key in _ADDRESS_KEYS:
        fields[key] = (form.get(key) or "").strip()
    fields["state"] = fields["state"].upper()
    fields["email"] = fields["email"][:200]
    for key in ("company", "contact_name", "phone", "line1", "line2", "city"):
        fields[key] = fields[key][:200]
    try:
        fields["zip"] = parse_zip(fields["zip"])
    except OrderError as error:
        errors.append(str(error))
    if fields["state"] and (len(fields["state"]) != 2 or not fields["state"].isalpha()):
        errors.append("Enter the ship-to state as two letters.")
    if fields["email"] and "@" not in fields["email"]:
        errors.append("Enter an email address, or leave it blank.")
    codes = [code for code in form.getlist("accessorial") if code in ACCESSORIAL_CODES]
    fields["accessorials"] = codes
    return fields, errors


def fill_empty_address(
    db, customer_id: int | None, user_id: int, street: str | None, city: str | None, state: str | None,
    dest_zip: str | None,
) -> None:
    """Store this order's ship-to on the customer.

    A street that arrives with a different ZIP replaces the saved address and that ZIP
    together. Writing the street alone onto the old ZIP would mix two destinations.
    When the ZIP is the same, only blank fields are filled.
    """

    if not customer_id:
        return
    row = find_by_id(db, customer_id)
    if row is None:
        return
    saved_zip = (row["zip"] or "").strip()
    incoming = (dest_zip or "").strip()
    line1 = " ".join((street or "").split())[:200]
    city_name = " ".join((city or "").split())[:200]
    state_code = " ".join((state or "").split()).upper()[:2]
    if state_code and (len(state_code) != 2 or not state_code.isalpha()):
        state_code = ""
    if saved_zip and incoming and saved_zip != incoming:
        if not line1:
            return
        db.execute(
            "UPDATE customers SET line1 = ?, city = ?, state = ?, zip = ?, updated_by = ?, updated_at = ? "
            "WHERE id = ?",
            (line1, city_name, state_code, incoming, user_id, now(), customer_id),
        )
        return
    filled = (
        row["line1"] or line1,
        row["city"] or city_name,
        row["state"] or state_code,
    )
    if filled == (row["line1"], row["city"], row["state"]):
        return
    db.execute(
        "UPDATE customers SET line1 = ?, city = ?, state = ?, updated_by = ?, updated_at = ? WHERE id = ?",
        (*filled, user_id, now(), customer_id),
    )


def create_stub(db, name: str, user_id: int, zip_code: str) -> int:
    """A new profile with a name and ZIP. The address is filled in later."""

    stamp = now()
    cur = db.execute(
        "INSERT INTO customers (name, zip, accessorials_json, updated_by, updated_at, created_at) "
        "VALUES (?, ?, '[]', ?, ?, ?)",
        (name, zip_code, user_id, stamp, stamp),
    )
    return cur.lastrowid


def write_profile(db, customer_id: int, user_id: int, fields: dict) -> str | None:
    """Update one profile. Returns an error when the name belongs to someone else."""

    taken = db.execute(
        "SELECT id FROM customers WHERE name = ? AND id != ?", (fields["name"], customer_id)
    ).fetchone()
    if taken is not None:
        return f"A customer named {fields['name']} is already on file."
    db.execute(
        "UPDATE customers SET name = ?, company = ?, contact_name = ?, phone = ?, email = ?, "
        "line1 = ?, line2 = ?, city = ?, state = ?, zip = ?, accessorials_json = ?, "
        "updated_by = ?, updated_at = ? WHERE id = ?",
        (
            fields["name"], fields["company"], fields["contact_name"], fields["phone"], fields["email"],
            fields["line1"], fields["line2"], fields["city"], fields["state"], fields["zip"],
            json.dumps(fields["accessorials"]), user_id, now(), customer_id,
        ),
    )
    return None


def remember_ship_to(db, customer_id: int | None, user_id: int, ship_to: dict, zip_code: str) -> None:
    """Keep the address typed at booking, including the ZIP that booking used.

    The street and the ZIP are one address. A missing ZIP leaves the saved
    address alone rather than pairing a new street with the previous ZIP.
    """

    if not customer_id:
        return
    booked_zip = (zip_code or "").strip()
    if not booked_zip:
        return
    db.execute(
        "UPDATE customers SET company = ?, contact_name = ?, phone = ?, email = ?, line1 = ?, line2 = ?, "
        "city = ?, state = ?, zip = ?, updated_by = ?, updated_at = ? WHERE id = ?",
        (
            ship_to["company"], ship_to["name"], ship_to["phone"], ship_to["email"], ship_to["line1"],
            ship_to["line2"], ship_to["city"], ship_to["state"], booked_zip, user_id, now(), customer_id,
        ),
    )


@bp.route("/customers")
@login_required
def listing():
    term = (request.args.get("q") or "").strip()
    db = get_db()
    if term:
        like = f"%{term}%"
        rows = db.execute(
            "SELECT * FROM customers WHERE name LIKE ? OR company LIKE ? OR zip LIKE ? OR city LIKE ? ORDER BY name",
            (like, like, like, like),
        ).fetchall()
    else:
        rows = db.execute("SELECT * FROM customers ORDER BY name").fetchall()
    selected = None
    raw_id = request.args.get("id")
    if raw_id:
        try:
            selected = find_by_id(db, int(raw_id))
        except ValueError:
            selected = None
        if selected is None:
            abort(404)
    return render_template(
        "customers.html", customers=rows, selected=selected, term=term, form=profile_form(selected),
        accessorial_choices=COMMON_ACCESSORIALS, accessorials_of=accessorials_of,
    )


@bp.route("/customers", methods=["POST"])
@login_required
def save():
    db = get_db()
    fields, errors = parse_profile(request.form)
    customer_id = request.form.get("id") or None
    row = None
    if customer_id:
        try:
            row = find_by_id(db, int(customer_id))
        except ValueError:
            row = None
        if row is None:
            abort(404)
    if errors:
        for error in errors:
            flash(error, "error")
        posted = dict(fields)
        posted["id"] = row["id"] if row else None
        return render_template(
            "customers.html",
            customers=db.execute("SELECT * FROM customers ORDER BY name").fetchall(),
            selected=row, term="", form=posted, accessorial_choices=COMMON_ACCESSORIALS,
            accessorials_of=accessorials_of,
        ), 400
    if row is None:
        existing = find_by_name(db, fields["name"])
        if existing is not None:
            flash(f"A customer named {fields['name']} is already on file.", "error")
            return redirect(url_for("customers.listing", id=existing["id"]))
        customer_id = create_stub(db, fields["name"], g.user["id"], fields["zip"])
    else:
        customer_id = row["id"]
    problem = write_profile(db, customer_id, g.user["id"], fields)
    if problem:
        db.rollback()
        flash(problem, "error")
        return redirect(url_for("customers.listing", id=customer_id))
    db.commit()
    flash(f"Saved {fields['name']}.", "ok")
    return redirect(url_for("customers.listing", id=customer_id))
