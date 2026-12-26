"""SKU master: the one place case sizes and weights come from. Nothing is guessed."""

from __future__ import annotations

import csv
import io
import math
import re

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for

from palletquote import Sku
from palletquote.models import SHARE_DECK_HEIGHT_IN, Limits, resolve_orientation
from palletquote.packing.layers import derive_cases_per_layer, is_can_pallet, pallet_size
from web import sellrules
from web.auth import login_required, safe_next
from web.db import get_db, now

bp = Blueprint("skus", __name__)

# SQLite stores integers as signed 64-bit. A larger count cannot be written.
SQLITE_INT_MAX = 2**63 - 1
ORIENTATIONS = ("yaw_only", "fixed", "any")
CLASSES = ("", "50", "55", "60", "65", "70", "77.5", "85", "92.5", "100", "110", "125", "150", "175", "200", "250", "300", "400", "500")
CSV_COLUMNS = (
    "sku", "name", "length_in", "width_in", "height_in", "weight_lb", "units_per_case",
    "cases_per_pallet", "cases_per_layer", "nmfc_class", "fragile", "stackable", "upright_only", "orientation",
    "pallet_length_in", "pallet_width_in", "layer_count", "family", "cold_chain", "pallet_share",
)

# An explicit choice only. Blank stays unknown. A product name is not a choice.
_COLD_YES = {"refrigerated", "reefer", "cold", "1", "true", "yes", "y", "on"}
_COLD_NO = {"dry", "dry freight", "dry-freight", "0", "false", "no", "n", "off"}
_COLD_UNSET = {"", "unknown", "unset", "not set"}


def _positive(raw, label: str, errors: list[str]) -> float | None:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        errors.append(f"{label} must be a number greater than zero.")
        return None
    if not value > 0 or value != value or value == float("inf"):
        errors.append(f"{label} must be a number greater than zero.")
        return None
    return value


def _optional_count(raw, label: str, errors: list[str]) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if not text.isdigit():
        errors.append(f"{label} must be a whole number of 1 or more, or left blank.")
        return None
    text = text.lstrip("0") or "0"
    if text == "0":
        errors.append(f"{label} must be a whole number of 1 or more, or left blank.")
        return None
    if len(text) > 19 or int(text) > SQLITE_INT_MAX:
        errors.append(f"{label} is larger than a count can be ({SQLITE_INT_MAX}).")
        return None
    return int(text)


def _flag(raw, default: bool) -> bool:
    text = str(raw if raw is not None else "").strip().lower()
    if text == "":
        return default
    return text in ("1", "true", "yes", "y", "on")


def clean_sku(raw: dict) -> tuple[dict, list[str]]:
    """Validate one SKU from a form or CSV row. Returns column values and a list of errors."""

    errors: list[str] = []
    sku = " ".join(str(raw.get("sku") or "").split())
    if not sku:
        errors.append("Enter the SKU.")
    values = {
        "sku": sku,
        "name": str(raw.get("name") or "").strip(),
        "length_in": _positive(raw.get("length_in"), "Length", errors),
        "width_in": _positive(raw.get("width_in"), "Width", errors),
        "height_in": _positive(raw.get("height_in"), "Height", errors),
        "weight_lb": _positive(raw.get("weight_lb"), "Case weight", errors),
    }
    units = _optional_count(raw.get("units_per_case") or "1", "Units per case", errors)
    values["units_per_case"] = units or 1
    values["cases_per_pallet"] = _optional_count(raw.get("cases_per_pallet"), "Cases per pallet", errors)
    values["cases_per_layer"] = _optional_count(raw.get("cases_per_layer"), "Cases per layer", errors)
    nmfc = str(raw.get("nmfc_class") or "").strip()
    if nmfc and nmfc not in CLASSES:
        errors.append(f"Freight class {nmfc!r} is not a standard class; leave it blank to use density.")
    values["nmfc_class"] = nmfc or None
    values["fragile"] = int(_flag(raw.get("fragile"), False))
    values["stackable"] = int(_flag(raw.get("stackable"), True))
    values["upright_only"] = int(_flag(raw.get("upright_only"), False))
    orientation = str(raw.get("orientation") or "yaw_only").strip().lower()
    if orientation not in ORIENTATIONS:
        errors.append("Orientation must be yaw_only, fixed, or any.")
    values["orientation"] = orientation
    values["pallet_length_in"], values["pallet_width_in"] = _footprint(raw, errors)
    values["layer_count"], values["family"] = _layer(raw, errors)
    values["cold_chain"] = _cold_chain(raw, errors)
    _sell_rules(raw, values, errors)
    return values, errors


ORDER_BY = ("", "units", "packs")
PACK_TYPES = ("", "case", "bundle", "sleeve", "bag", "half pallet")


def _sell_rules(raw, values: dict, errors: list[str]) -> None:
    """Only the rules this form or file carries, so a CSV without them leaves saved ones alone."""

    if "order_by" in raw:
        choice = str(raw.get("order_by") or "").strip().lower()
        if choice not in ORDER_BY:
            errors.append("The order quantity must count units or packs.")
        values["order_by"] = choice or None
    if "unit_name" in raw:
        values["unit_name"] = " ".join(str(raw.get("unit_name") or "").split()) or None
    if "pack_type" in raw:
        kind = str(raw.get("pack_type") or "").strip().lower()
        if kind not in PACK_TYPES:
            errors.append("The pack type must be case, bundle, sleeve, bag, or half pallet.")
        values["pack_type"] = kind or None
    if "min_order_qty" in raw:
        values["min_order_qty"] = _optional_count(raw.get("min_order_qty"), "Minimum order", errors)
    if "order_multiple" in raw:
        values["order_multiple"] = _optional_count(raw.get("order_multiple"), "Sold in multiples of", errors)
    if "pallet_share" in raw:
        values["pallet_share"] = int(_flag(raw.get("pallet_share"), False))
        if values["pallet_share"]:
            if not values.get("cases_per_pallet"):
                errors.append("A share-of-a-pallet item needs how many fit on a full pallet.")
            if values.get("height_in") and values["height_in"] <= SHARE_DECK_HEIGHT_IN:
                errors.append("The full pallet height includes the wood pallet, so it is over 5.5 in.")
            if values.get("units_per_case") != 1:
                errors.append("A share-of-a-pallet item is ordered by the each: units in one pack is 1.")
    if "partial_pack_ok" in raw:
        values["partial_pack_ok"] = int(_flag(raw.get("partial_pack_ok"), False))


def pallet_preview(row) -> dict | None:
    """What one full pallet of a saved SKU holds, and what looks wrong about it."""

    per_pallet = sellrules.count(row, "cases_per_pallet")
    if not per_pallet or not row["height_in"] or not row["weight_lb"]:
        return None
    sku = row_to_sku(row)
    if sku.pallet_share:
        return {
            "packs": per_pallet, "units": per_pallet, "weight_lb": per_pallet * float(row["weight_lb"]),
            "height_in": float(row["height_in"]), "warnings": [],
        }
    if is_can_pallet(sku):
        return None
    length, width, _note = pallet_size(sku, Limits(), None)
    fits = derive_cases_per_layer(
        float(sku.length_in), float(sku.width_in), float(sku.height_in), length, width, resolve_orientation(sku)
    )
    per_layer = sellrules.count(row, "cases_per_layer") or fits
    preview = {
        "packs": per_pallet, "units": per_pallet * (sellrules.count(row, "units_per_case") or 1),
        "weight_lb": per_pallet * float(row["weight_lb"]), "height_in": None, "warnings": [],
    }
    if per_layer:
        preview["height_in"] = math.ceil(per_pallet / per_layer) * float(row["height_in"])
    else:
        preview["warnings"].append(f"One pack does not fit on a {length:g} x {width:g} pallet.")
    if per_layer and per_layer > fits:
        preview["warnings"].append(
            f"{per_layer} packs per layer is more than a simple layout fits on {length:g} x {width:g} ({fits})."
        )
    if preview["height_in"] and preview["height_in"] > Limits().upper_height_in:
        preview["warnings"].append("A full pallet would be over 92 in tall. Check the pack size and count.")
    return preview


def _cold_chain(raw, errors: list[str]) -> int | None:
    """1 refrigerated, 0 dry freight, or None when the choice was left unset.

    Only the cold_chain field counts. The product name is not a choice.
    """

    if "cold_chain" not in raw or raw.get("cold_chain") is None:
        return None
    text = " ".join(str(raw.get("cold_chain")).split()).casefold()
    if text in _COLD_UNSET:
        return None
    if text in _COLD_YES:
        return 1
    if text in _COLD_NO:
        return 0
    errors.append("Cold chain must be refrigerated, dry, or left blank.")
    return None


def _footprint(raw, errors: list[str]) -> tuple[float | None, float | None]:
    """A pallet footprint is both numbers or neither. One side would silently become 48x40."""

    length = str(raw.get("pallet_length_in") or "").strip()
    width = str(raw.get("pallet_width_in") or "").strip()
    if not length and not width:
        return None, None
    if not length or not width:
        errors.append("Pallet length and width go together: enter both or leave both blank.")
        return None, None
    return _positive(length, "Pallet length", errors), _positive(width, "Pallet width", errors)


def _layer(raw, errors: list[str]) -> tuple[int | None, str | None]:
    """10 or 11 marks a half-pallet version of an order code; 16, 20 or 21 a full-height one.

    The code is required when a layer is set.
    """

    family = " ".join(str(raw.get("family") or "").split()) or None
    text = str(raw.get("layer_count") or "").strip()
    if not text:
        return None, family
    if text not in {"10", "11", "16", "20", "21"}:
        errors.append("Layer count is 10 or 11 (half pallet), 16, 20 or 21 (full height), or blank.")
        return None, family
    if family is None:
        errors.append("A 10- or 11-layer SKU needs the order code both versions share.")
        return int(text), None
    return int(text), family


def layer_conflicts(db, rows: list[dict]) -> list[str]:
    """Two SKUs cannot both be the 10-layer (or 11-layer) version of one order code."""

    errors: list[str] = []
    claimed: dict[tuple[str, int], str] = {}
    for values in rows:
        family, layer, sku = values.get("family"), values.get("layer_count"), values["sku"]
        if not family or layer is None:
            continue
        key = (family.casefold(), layer)
        if key in claimed:
            errors.append(f"{sku} and {claimed[key]} both claim the {layer}-layer version of {family}.")
            continue
        claimed[key] = sku
        other = db.execute(
            "SELECT sku FROM skus WHERE family = ? COLLATE NOCASE AND layer_count = ? AND sku != ? COLLATE NOCASE",
            (family, layer, sku),
        ).fetchone()
        rewritten = {row["sku"].casefold() for row in rows}
        if other is not None and other["sku"].casefold() not in rewritten:
            errors.append(f"{other['sku']} is already the {layer}-layer version of {family}.")
    return errors


def save_sku(db, values: dict, user_id: int | None, *, commit: bool = True) -> None:
    columns = list(values) + ["updated_by", "updated_at"]
    params = list(values.values()) + [user_id, now()]
    marks = ", ".join("?" for _ in columns)
    updates = ", ".join(f"{c} = excluded.{c}" for c in columns if c != "sku")
    db.execute(
        f"INSERT INTO skus ({', '.join(columns)}) VALUES ({marks}) ON CONFLICT(sku) DO UPDATE SET {updates}",
        params,
    )
    if commit:
        db.commit()


def _cold_value(row):
    """None when the row has no cold-chain choice. A missing key is not a stored flag."""

    try:
        value = row["cold_chain"]
    except (KeyError, IndexError):
        return None
    if value is None:
        return None
    return bool(value)


def row_to_sku(row) -> Sku:
    return Sku(
        sku=row["sku"], name=row["name"], length_in=row["length_in"], width_in=row["width_in"],
        height_in=row["height_in"], weight_lb=row["weight_lb"], cases_per_pallet=row["cases_per_pallet"],
        cases_per_layer=row["cases_per_layer"], units_per_case=row["units_per_case"],
        nmfc_class=row["nmfc_class"], upright_only=bool(row["upright_only"]), fragile=bool(row["fragile"]),
        stackable=bool(row["stackable"]), orientation=row["orientation"],
        pallet_length_in=row["pallet_length_in"], pallet_width_in=row["pallet_width_in"],
        cold_chain=_cold_value(row), pallet_share=bool(sellrules.count(row, "pallet_share")),
    )


def load_skus(db, names) -> tuple[dict[str, Sku], list[str]]:
    """Return ``({name as ordered: Sku}, [names not in the master])``. Matching ignores case."""

    found: dict[str, Sku] = {}
    missing: list[str] = []
    for name in dict.fromkeys(names):
        row = db.execute("SELECT * FROM skus WHERE sku = ?", (name,)).fetchone()
        if row is None:
            missing.append(name)
        else:
            found[name] = row_to_sku(row)
    return found, missing


def _versions(db, family: str):
    return db.execute(
        "SELECT * FROM skus WHERE family = ? COLLATE NOCASE AND layer_count IN (10, 11) ORDER BY layer_count, sku",
        (family,),
    ).fetchall()


def _layer_options(db, family):
    if not family:
        return []
    rows = _versions(db, family)
    return list(rows) if len(rows) > 1 else []


def _sku_row(db, code: str):
    return db.execute("SELECT * FROM skus WHERE sku = ? COLLATE NOCASE", (code,)).fetchone()


def family_of(db, code: str) -> str:
    exact = db.execute("SELECT family FROM skus WHERE sku = ? COLLATE NOCASE", (code,)).fetchone()
    if exact is not None and exact["family"]:
        return exact["family"]
    return code


def versions_for(db, code: str):
    """The 10- and 11-layer rows for an order code, or for the family of a version SKU."""

    return _versions(db, family_of(db, code))


def resolve_line(db, code: str, layer: int | None) -> dict:
    """Turn an order code into the SKU row whose size and weight should be built.

    A version SKU is used as itself. An order code with both a 10-layer and an
    11-layer row waits for a choice. A SKU whose name is the code plus 10 or 11
    wins over the layer reading, so ``Widget 10 4`` stays four of ``Widget 10``.
    Nothing here invents a height or a weight.
    """

    if layer is not None:
        named = _sku_row(db, f"{code} {layer}")
        if named is not None:
            return {"row": named, "options": _layer_options(db, named["family"])}
    exact = _sku_row(db, code)
    if exact is not None:
        options = _layer_options(db, exact["family"])
        count = exact["layer_count"]
        if layer is not None and count != layer:
            if count is None:
                return {"error": f"{exact['sku']} has no 10- or 11-layer version.", "options": options}
            return {
                "error": f"{exact['sku']} is the {count}-layer version, not {layer}-layer.",
                "options": options,
            }
        return {"row": exact, "options": options}
    versions = _versions(db, code)
    if not versions:
        if layer is not None:
            return {"missing": f"{code} {layer}"}
        return {"missing": code}
    options = list(versions) if len(versions) > 1 else []
    if layer is None:
        if len(versions) == 1:
            return {"row": versions[0], "options": options}
        return {"choose": True, "options": versions, "code": code}
    for row in versions:
        if row["layer_count"] == layer:
            return {"row": row, "options": options}
    return {"error": f"There is no {layer}-layer version of {code}.", "options": options}


def _cell(value) -> str:
    """One CSV cell as text. Extra cells arrive as a list and are not a value."""

    if value is None or isinstance(value, list):
        return ""
    return str(value).strip()


# The shipping-data sheet uses these names. Unit size is never the case size.
_HEADER_ALIASES = {
    "product": "name",
    "units per case (odoo name)": "units_per_case",
    "per pallet (odoo name)": "cases_per_pallet",
    "pallet type": "pallet_type",
    "reefer": "cold_chain",
    "case length (in)": "length_in",
    "case width (in)": "width_in",
    "case height (in)": "height_in",
    "case weight (lb)": "weight_lb",
}
_CASE_FIELDS = ("length_in", "width_in", "height_in", "weight_lb")
_PALLET_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def _canonical(header: str) -> str:
    name = (header or "").strip().lower()
    return _HEADER_ALIASES.get(name, name)


def parse_csv(text: str) -> tuple[list[dict], list[str], list[str]]:
    """Read a SKU CSV. A bad value rejects the whole file. A blank case size is left out.

    The shipping-data sheet is accepted with its own column names. A row that has
    no case length, width, height, or weight is reported and skipped. Unit size,
    notes, and class are not copied in. A reefer column is saved when the sheet
    has one. A sheet without that column leaves a saved reefer flag alone.
    """

    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")), restkey="_extra")
    headers = [_cell(h).lower() for h in (reader.fieldnames or [])]
    has_reefer_column = "reefer" in headers
    has_cold_column = "cold_chain" in headers
    sheet = "case length (in)" in headers
    canonical = [_canonical(h) for h in headers]
    needed = ("sku", "length_in", "width_in", "height_in", "weight_lb")
    absent = [h for h in needed if h not in canonical]
    if absent:
        return [], [f"The file needs these columns: {', '.join(absent)}."], []
    rows, errors, skipped = [], [], []
    for number, raw in enumerate(reader, start=2):
        extra = raw.pop("_extra", None)
        if extra:
            errors.append(f"Row {number}: extra cells. Remove the extra comma.")
            continue
        row = {_canonical(k): _cell(v) for k, v in raw.items()}
        pallet = row.pop("pallet_type", "")
        found = _PALLET_SIZE.search(pallet) if pallet else None
        if found and not row.get("pallet_length_in") and not row.get("pallet_width_in"):
            row["pallet_length_in"], row["pallet_width_in"] = found.group(1), found.group(2)
        if not any(row.values()):
            continue
        if sheet and not row.get("sku"):
            skipped.append(f"Row {number}: a case size with no SKU was left out.")
            continue
        if sheet and any(not row.get(field) for field in _CASE_FIELDS):
            skipped.append(
                f"Row {number} ({row.get('sku') or 'no SKU'}): case length, width, height, "
                "or weight is blank, so it was left out."
            )
            continue
        if has_reefer_column and not has_cold_column:
            text = row.get("cold_chain", "").casefold()
            row["cold_chain"] = "1" if text in _COLD_YES else "0"
        values, problems = clean_sku(row)
        if not has_reefer_column and not has_cold_column:
            values.pop("cold_chain", None)
        if problems:
            errors.extend(f"Row {number} ({values['sku'] or 'no SKU'}): {p}" for p in problems)
        else:
            rows.append(values)
    if not rows and not errors and not skipped:
        errors.append("The file has no SKU rows.")
    return rows, errors, skipped


@bp.route("/skus")
@login_required
def listing():
    term = (request.args.get("q") or "").strip()
    db = get_db()
    if term:
        like = f"%{term}%"
        rows = db.execute("SELECT * FROM skus WHERE sku LIKE ? OR name LIKE ? ORDER BY sku", (like, like)).fetchall()
    else:
        rows = db.execute("SELECT * FROM skus ORDER BY sku").fetchall()
    return render_template("skus.html", skus=rows, term=term)


@bp.route("/skus/edit", methods=["GET", "POST"])
@login_required
def edit():
    db = get_db()
    next_url = safe_next(request.values.get("next")) if request.values.get("next") else None
    if request.method == "POST":
        raw = dict(request.form)
        for box in ("fragile", "stackable", "upright_only", "partial_pack_ok", "pallet_share"):  # unticked means no
            raw[box] = "1" if request.form.get(box) else "0"
        values, errors = clean_sku(raw)
        errors.extend(layer_conflicts(db, [values]) if not errors else [])
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template("sku_form.html", form=request.form, classes=CLASSES, orientations=ORIENTATIONS,
                                   next_url=next_url), 400
        save_sku(db, values, g.user["id"])
        flash(f"Saved {values['sku']}.", "ok")
        saved = db.execute("SELECT * FROM skus WHERE sku = ?", (values["sku"],)).fetchone()
        preview = pallet_preview(saved) if saved is not None else None
        for warning in (preview or {}).get("warnings", []):
            flash(f"{values['sku']}: {warning}", "warn")
        return redirect(next_url or url_for("skus.listing"))
    name = (request.args.get("sku") or "").strip()
    row = db.execute("SELECT * FROM skus WHERE sku = ?", (name,)).fetchone() if name else None
    form = dict(row) if row else {"sku": name, "units_per_case": 1, "stackable": 1, "orientation": "yaw_only"}
    return render_template("sku_form.html", form=form, classes=CLASSES, orientations=ORIENTATIONS,
                           next_url=next_url, existing=row is not None,
                           preview=pallet_preview(row) if row is not None else None)


@bp.route("/skus/import", methods=["POST"])
@login_required
def import_csv():
    upload = request.files.get("file")
    text = request.form.get("csv_text", "")
    if upload and upload.filename:
        data = upload.read(2_000_001)
        if len(data) > 2_000_000:
            flash("That file is larger than 2 MB.", "error")
            return redirect(url_for("skus.listing"))
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            flash("The file must be saved as UTF-8 CSV.", "error")
            return redirect(url_for("skus.listing"))
    rows, errors, skipped = parse_csv(text)
    db = get_db()
    if not errors:
        errors = layer_conflicts(db, rows)
    if errors:
        for error in errors[:20]:
            flash(error, "error")
        if len(errors) > 20:
            flash(f"{len(errors) - 20} more problems not shown. Nothing was imported.", "error")
        else:
            flash("Nothing was imported. Fix the rows above and upload again.", "error")
        return redirect(url_for("skus.listing"))
    if not rows:
        for note in skipped[:20]:
            flash(note, "warn")
        if len(skipped) > 20:
            flash(f"{len(skipped) - 20} more SKUs were left out.", "warn")
        flash("Nothing was imported. No row had a SKU and a case length, width, height, and weight.", "error")
        return redirect(url_for("skus.listing"))
    try:
        names = [values["sku"] for values in rows]
        marks = ", ".join("?" for _ in names)
        db.execute(f"UPDATE skus SET family = NULL, layer_count = NULL WHERE sku IN ({marks})", names)
        for values in rows:
            save_sku(db, values, g.user["id"], commit=False)
        db.commit()
    except Exception:
        db.rollback()
        current_app.logger.exception("SKU import failed")
        flash("The import failed and nothing was saved.", "error")
        return redirect(url_for("skus.listing"))
    flash(f"Imported {len(rows)} SKU{'s' if len(rows) != 1 else ''}.", "ok")
    for note in skipped[:20]:
        flash(note, "warn")
    if len(skipped) > 20:
        flash(f"{len(skipped) - 20} more SKUs were left out because a case size or weight is blank.", "warn")
    return redirect(url_for("skus.listing"))
