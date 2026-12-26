"""How stored values read on screen. Nothing here changes what is saved."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Notes the pallet builder records on ordinary plans. A salesperson has nothing to do about them.
_ROUTINE_NOTES = re.compile(
    r"default footprint 48x40|height cap [\d.]+ in|lighter tops"
    r"|split reduced constraint violations|split not applied; compact meets limits"
)


def rep_warnings(warnings) -> list[str]:
    """The plan warnings a person should check."""

    return [note for note in warnings or () if not _ROUTINE_NOTES.fullmatch(str(note))]


# Planner messages in plain words. (pattern, wording, does a person need to act?)
_PLAIN = [
    (r"(.+?): can pallet ([\d.]+x[\d.]+), ([\d.]+) in, ([\d.]+) lb, (\d+) layers",
     r"\1 ships as a ready-made can pallet: \2, \3 in tall, \4 lb, \5 layers.", False),
    (r"(.+?): can pallet ([\d.]+x[\d.]+), ([\d.]+) in, ([\d.]+) lb",
     r"\1 ships as a ready-made can pallet: \2, \3 in tall, \4 lb.", False),
    (r"(.+?): cases_per_layer derived as (\d+) on .+",
     r"\1: cases per layer is not saved on this SKU, so \2 was worked out from the case size.", False),
    (r"(.+?): cases_per_pallet unknown; no full pallets were formed",
     r"\1: cases per full pallet is not saved, so it was stacked case by case.", False),
    (r"(.+?): cases_per_pallet parsed from name: (\d+)",
     r"\1: \2 cases per pallet was read from the product name.", False),
    (r"(.+?): half pallet count parsed from name: (\d+)",
     r"\1: the half pallet count of \2 was read from the product name.", False),
    (r"(.+?): can ends can sit on a can pallet", r"\1: loose can ends can ride on top of a can pallet.", False),
    (r"(.+?) ignored; FRAME, PALLET, and SLIP weight is already in the can pallet",
     r"\1 is not counted separately; the can pallet weight already includes it.", False),
    (r"can pallet height includes an extra ([\d.]+) in for the LTL quote",
     r"Can pallet heights include \1 in added for the carrier quote.", False),
    (r"pallet tare ([\d.]+) lb", r"Pallet weights include \1 lb for the empty pallet.", False),
    (r"deck height ([\d.]+) in", r"Pallet heights include a \1 in deck.", False),
    (r"stack height above ([\d.]+) in uses the ([\d.]+) in upper end",
     r"A pallet is taller than \1 in (the most allowed is \2 in). Make sure that height is OK.", True),
    (r"(.+?): (\d+) stray unit\(s\) do not fill a case; repacked into one (.+? in) .+? weighing ([\d.]+) lb .+",
     r"\1: \2 loose units go in one \3 box, about \4 lb. This is an estimate, so confirm the box size.", True),
]


def plan_checks(warnings, full_height: bool = False):
    """``(to_check, details)`` in plain words. A message with no wording is shown for checking as is."""

    to_check: list[str] = []
    details: list[str] = []
    for note in rep_warnings(warnings):
        # A full-height can pallet is meant to be taller than the stacking cap.
        if full_height and str(note).startswith("stack height above"):
            continue
        for pattern, wording, act in _PLAIN:
            match = re.fullmatch(pattern, str(note))
            if match:
                (to_check if act else details).append(match.expand(wording))
                break
        else:
            to_check.append(str(note))
    return to_check, details


_LAYOUTS = {"compact": "keep together", "safe": "lighter on top", "split": "split by product"}


def _dollars(value) -> str:
    return "no price" if value is None else f"${float(value):,.2f}"


def event_text(kind: str, detail_json: str | None) -> str:
    """One history line saying what changed. Older events carry less, and nothing is filled in."""

    try:
        d = json.loads(detail_json or "{}")
        return _event_text(kind, d)
    except (TypeError, ValueError, KeyError, AttributeError):
        return kind.replace("_", " ")


def _event_text(kind: str, d: dict) -> str:
    if kind == "created":
        return f"Started the quote with {d['lines']} order line(s)"
    if kind == "lines":
        if "added" not in d:
            return f"Changed the order lines ({d['lines']} now)"
        parts = [f"removed {text}" for text in d["removed"]] + [f"added {text}" for text in d["added"]]
        return "Changed the order lines: " + ("; ".join(parts) or "no change")
    if kind == "customer":
        changed = d.get("changed")
        return "Saved the customer" + (f": changed {', '.join(changed)}" if changed else "")
    if kind == "layer_choice":
        return f"Chose {d['layer']} layers for {d['sku']}"
    if kind == "can_split":
        counts = ", ".join(f"{n} of {sku}" for sku, n in (d.get("counts") or {}).items())
        return f"Chose how {d.get('code')} cans ship ({counts}); customer agreed"
    if kind == "stacking_choice":
        return f"Made the stacking choice: {_LAYOUTS.get(d['plan'], d['plan'])}"
    if kind == "rates":
        priced = d.get("prices")
        shown = (", ".join(f"{name} {_dollars(price)}" for name, price in priced)
                 if priced else ", ".join(d.get("picks") or []))
        return f"Got carrier rates: {shown or 'no usable price'}"
    if kind == "rates_failed":
        return f"Rates failed: {d['error']}"
    if kind == "price_check":
        price = d.get("customer_price")
        result = f"confirmed at {_dollars(price)}" if d["status"] == "confirmed" and price is not None else d["status"]
        return f"Checked {d['carrier']}: {result}"
    if kind == "odoo_confirmed":
        return "Marked the Odoo order confirmed"
    if kind == "odoo_unconfirmed":
        return "Took off the Odoo order confirmed mark"
    if kind == "cigo_route":
        return ("Cigo route removed" if d.get("removed") else f"Cigo route: {d.get('truck') or 'truck not set'} on {d.get('date')}")
    if kind == "delivery":
        needed = f"needed by {d['needed_by']}" if d.get("needed_by") else "no needed-by date"
        return f"Set the delivery: {needed}" + (", rush" if d.get("rush") else "")
    if kind == "route_pick":
        return f"Picked the {d['truck']} route on {d['date']}"
    if kind == "route_veto":
        return f"Vetoed the route on {d['date']}: {d['reason']}"
    if kind == "route_date":
        return f"Set the delivery date to {d['date']}"
    if kind == "wbs_price":
        return f"Chose the WBS truck at {_dollars(d['price'])}" + (" (piggyback)" if d.get("piggyback") else "")
    if kind == "wbs_region":
        return f"Set the WBS region to {d['region']}" if d.get("region") else "Set the WBS region back to the ZIP"
    if kind == "reefer":
        return "Marked as reefer" if d.get("reefer") else "Marked as dry truck"
    if kind == "pallet_edit":
        if not d.get("pallets"):
            return "Went back to the calculated pallets"
        figures = "; ".join(f"{w:g} lb {l:g}x{wd:g}x{h:g} class {c}" for w, l, wd, h, c in d["pallets"])
        return f"Edited the pallets ({d['reason']}): {figures}"
    if kind == "price_override":
        if d.get("undone"):
            return f"Put the price back to {_dollars(d['price'])}"
        return (f"Changed the price from {_dollars(d['calculated'])} to {_dollars(d['price'])} "
                f"({d['reason']})" + (" by a developer" if d.get("by") == "developer" else ""))
    if kind == "booked":
        price = f" at {_dollars(d['price'])}" if d.get("price") is not None else ""
        return f"Booked with {d.get('carrier', 'the carrier')}{price}"
    if kind == "cancelled":
        return "Cancelled the booking"
    return kind.replace("_", " ")


def local_time(value: str | None) -> str:
    """A stored UTC timestamp as Eastern time. Anything unreadable is shown as stored."""

    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value or ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        moment = moment.astimezone(ZoneInfo("America/New_York"))
    except ZoneInfoNotFoundError:
        return moment.strftime("%Y-%m-%d %H:%M UTC")
    return f"{moment:%b} {moment.day}, {moment.year} {moment.hour % 12 or 12}:{moment:%M %p} ET"
