"""Corrections people make to a quote: pallet figures, the customer price, and the price versions.

Nothing here calls a carrier. Every change carries a reason and a name, and the calculated figure
is kept beside it.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import replace

from palletquote import HandoffRecord
from palletquote.models import Pallet
from palletquote.packing.classify import VALID_CLASSES, suggest_class

FIGURES = (("weight_lb", "weight", "weight"), ("length_in", "length", "length"),
           ("width_in", "width", "width"), ("height_in", "height", "height"))
MAX_FIGURE = 20000.0
MAX_PRICE = 1_000_000.0


class AdjustError(ValueError):
    """A message a person can act on."""


def _number(text, label: str) -> float:
    try:
        number = float(str(text or "").strip())
    except ValueError:
        raise AdjustError(f"Enter a number for {label}.") from None
    if not math.isfinite(number) or not 0 < number <= MAX_FIGURE:
        raise AdjustError(f"Enter a {label} above zero.")
    return number


def _reason(text) -> str:
    reason = " ".join(str(text or "").split())[:200]
    if not reason:
        raise AdjustError("Enter why you are changing it.")
    return reason


def _same(pallet, row) -> bool:
    return all(abs(float(getattr(pallet, key)) - row[key]) < 1e-3 for key, _, _ in FIGURES) and (
        str(pallet.freight_class or "") == str(row["freight_class"] or ""))


def parse_pallet_form(form, calculated, current: list[dict]) -> list[dict] | None:
    """The pallet rows to save, or ``None`` when they match the calculated pallets again.

    ``current`` is the list on the screen: each row names the calculated pallet it came from
    (``source``), or ``None`` for one a person added.
    """

    rows: list[dict] = []
    for index, shown in enumerate(current):
        if form.get(f"p{index}-remove"):
            continue
        rows.append(_row(form, f"p{index}-", shown["source"], f"pallet {index + 1}"))
    if any(str(form.get(f"new-{field}") or "").strip() for _, field, _ in FIGURES):
        rows.append(_row(form, "new-", None, "the new pallet"))
    if not rows:
        raise AdjustError("A shipment needs at least one pallet.")
    unchanged = len(rows) == len(calculated.pallets) and all(
        row["source"] == i and _same(calculated.pallets[i], row) for i, row in enumerate(rows))
    return None if unchanged else rows


def _row(form, prefix: str, source, name: str) -> dict:
    row = {"source": source}
    for key, field, label in FIGURES:
        row[key] = _number(form.get(prefix + field), f"{label} on {name}")
    freight_class = str(form.get(prefix + "class") or "").strip()
    if freight_class not in VALID_CLASSES:
        raise AdjustError(f"Choose a freight class for {name}.")
    row["freight_class"] = freight_class
    return row


def edit_record(rows, base: str, reason, name: str, at: str) -> dict:
    return {"base": base, "reason": _reason(reason), "by": name, "at": at, "pallets": rows}


def apply_edits(plan, record: dict | None, base: str):
    """``(plan to price, rows on screen, stale)``.

    Edits made against different calculated pallets are not applied, and ``stale`` says so.
    """

    calculated = [_shown(pallet, i, False) for i, pallet in enumerate(plan.pallets)]
    if not record:
        return plan, calculated, False
    if record["base"] != base:
        return plan, calculated, True
    pallets, rows = [], []
    accessorials = plan.handoff[0].accessorials if plan.handoff else ()
    for raw in record["pallets"]:
        source = raw["source"]
        figures = {key: raw[key] for key, _, _ in FIGURES}
        if source is None:
            pallet = Pallet(**figures, freight_class=raw["freight_class"], handling_unit="pallet", items=())
            changed = True
        else:
            original = plan.pallets[source]
            changed = not _same(original, raw)
            pallet = replace(original, **figures, freight_class=raw["freight_class"]) if changed else original
        pallets.append(pallet)
        rows.append(_shown(pallet, source, changed))
    handoff = tuple(
        HandoffRecord(length_in=p.length_in, width_in=p.width_in, height_in=p.height_in, weight_lb=p.weight_lb,
                      freight_class=p.freight_class, handling_unit=p.handling_unit, accessorials=accessorials)
        for p in pallets
    )
    return replace(plan, pallets=tuple(pallets), handoff=handoff), rows, False


def _shown(pallet, source, edited: bool) -> dict:
    density = suggest_class(pallet.weight_lb, pallet.length_in, pallet.width_in, pallet.height_in)
    return {
        "source": source, "edited": edited, "density_class": density,
        "weight_lb": pallet.weight_lb, "length_in": pallet.length_in, "width_in": pallet.width_in,
        "height_in": pallet.height_in, "freight_class": pallet.freight_class,
    }


def parse_price(form) -> tuple[float, str]:
    """A customer price from zero up. There is no floor."""

    text = str(form.get("price") or "").strip().replace("$", "").replace(",", "")
    try:
        price = float(text)
    except ValueError:
        raise AdjustError("Enter the new customer price. Zero is allowed.") from None
    if not math.isfinite(price) or not 0 <= price <= MAX_PRICE:
        raise AdjustError("Enter a price of zero or more.")
    return round(price, 2), _reason(form.get("reason"))


def override_price(selected: dict, price: float, reason: str, name: str, at: str) -> dict:
    """The chosen option at a hand-set price. The calculated price stays on the record."""

    previous = selected.get("override")
    calculated = previous["calculated"] if previous else selected["customer_price"]
    changed = {**selected, "customer_price": price,
               "override": {"calculated": calculated, "price": price, "reason": reason, "by": name, "at": at}}
    if selected.get("markup") is not None:
        changed["markup"] = round(price - selected["final_cost"], 2)
    return changed


def undo_override(selected: dict) -> dict:
    record = dict(selected)
    calculated = record.pop("override")["calculated"]
    record["customer_price"] = calculated
    if record.get("markup") is not None:
        record["markup"] = round(calculated - record["final_cost"], 2)
    return record


def add_version(raw: str | None, selected: dict, snap: dict, lines: list[str], name: str, at: str) -> str:
    """The stored version list with this price added. Earlier entries are never rewritten."""

    versions = json.loads(raw) if raw else []
    override = selected.get("override")
    versions.append({
        "n": len(versions) + 1, "at": at, "by": name, "carrier": selected["carrier"],
        "price": selected["customer_price"], "reason": override["reason"] if override else "",
        "pallets": len(snap.get("handoff") or []),
        "weight_lb": round(sum(row["weight_lb"] for row in snap.get("handoff") or []), 1),
        "lines": lines,
    })
    return json.dumps(versions)


def version_views(raw: str | None) -> list[dict]:
    """Newest first, each with what changed from the one before."""

    views, previous = [], None
    for version in json.loads(raw) if raw else []:
        changes = []
        if previous:
            removed = list((Counter(previous["lines"]) - Counter(version["lines"])).elements())
            added = list((Counter(version["lines"]) - Counter(previous["lines"])).elements())
            changes += [f"removed {text}" for text in removed] + [f"added {text}" for text in added]
            if (version["pallets"], version["weight_lb"]) != (previous["pallets"], previous["weight_lb"]):
                changes.append(f"pallets {previous['pallets']} ({previous['weight_lb']:g} lb) to "
                               f"{version['pallets']} ({version['weight_lb']:g} lb)")
            if version["carrier"] != previous["carrier"]:
                changes.append(f"{previous['carrier']} to {version['carrier']}")
        if version["reason"]:
            changes.append(f"price set by hand: {version['reason']}")
        views.append({**version, "changes": "; ".join(changes)})
        previous = version
    return views[::-1]
