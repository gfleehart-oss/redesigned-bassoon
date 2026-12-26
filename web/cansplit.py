"""Which can pallets to send when an order amounts to two half pallets or more.

A can colour has half-pallet rows (16oz: one; 12oz: 10 and 11 layers) and may have
full-height rows. The full rows carry the colour's code as ``family``. Counts, heights
and weights all come from those SKU rows.
"""

from __future__ import annotations

from palletquote.models import CAN_QUOTE_EXTRA_HEIGHT_IN, Limits
from palletquote.packing.layers import is_can_pallet

from web.skus import row_to_sku


def is_full_height(sku) -> bool:
    """A can pallet too tall to stack in the trailer of an LTL carrier."""

    return is_can_pallet(sku) and sku.height_in + CAN_QUOTE_EXTRA_HEIGHT_IN > Limits().upper_height_in


def pallets_for(db, base: str):
    """``(half rows, full rows)`` for one colour, smallest first."""

    rows = db.execute(
        "SELECT * FROM skus WHERE sku = ? COLLATE NOCASE OR family = ? COLLATE NOCASE ORDER BY units_per_case, sku",
        (base, base),
    ).fetchall()
    halves, fulls = [], []
    for row in rows:
        sku = row_to_sku(row)
        if not is_can_pallet(sku) or not (row["units_per_case"] or 0) > 1:
            continue
        (fulls if is_full_height(sku) else halves).append(row)
    return halves, fulls


def question(db, base: str, qty: int, measure: str) -> dict | None:
    """What to ask about this line, or ``None`` when there is nothing to choose.

    Asked when the line amounts to two half pallets or more and there is more than
    one way to send it.
    """

    halves, fulls = pallets_for(db, base)
    if not halves or (len(halves) < 2 and not fulls):
        return None
    sizes = [row["units_per_case"] for row in halves]
    average = sum(sizes) / len(sizes)
    if measure != "packs" and qty >= sizes[0]:
        cans, count = qty, int(qty / average + 0.5)
    else:
        cans, count = (qty * sizes[0] if len(halves) == 1 else None), qty
    if count < 2:
        return None

    presets = []

    def add(counts: dict, label: str):
        counts = {sku: n for sku, n in counts.items() if n}
        if any(p["counts"] == counts for p in presets):
            return
        by_sku = {row["sku"]: row for row in halves + fulls}
        total = sum(by_sku[sku]["units_per_case"] * n for sku, n in counts.items())
        tall = any(by_sku[sku] in fulls for sku in counts)
        presets.append({
            "value": "|".join(f"{sku}={n}" for sku, n in counts.items()), "counts": counts,
            "label": label, "cans": total, "full": tall,
            "diff": None if cans is None else total - cans,
        })

    if len(halves) == 1:
        add({halves[0]["sku"]: count}, f"{count} half pallets")
    else:
        low, high = halves[0], halves[-1]
        if cans is not None:
            best = min(
                range(count + 1),
                key=lambda k: (abs(k * high["units_per_case"] + (count - k) * low["units_per_case"] - cans),
                               abs(2 * k - count)),
            )
        else:
            best = count // 2
        for k in (best, count, 0):
            parts = [f"{n} × {row['layer_count']}-layer half" for n, row in ((count - k, low), (k, high)) if n]
            add({low["sku"]: count - k, high["sku"]: k}, " + ".join(parts))
    if count % 2 == 0:
        for row in reversed(fulls):
            add({row["sku"]: count // 2},
                f"{count // 2} full-height pallet{'s' if count > 2 else ''}"
                + (f", {row['layer_count']} layers" if len(fulls) > 1 else ""))

    exact = next((p["value"] for p in presets if p["diff"] == 0 and not p["full"]), "")
    return {
        "base": base, "cans": cans, "halves": count, "presets": presets, "usual": exact,
        "rows": halves + fulls,
    }


def parse_choice(ask: dict, form) -> tuple[dict | None, str]:
    """``({sku: pallets}, "")`` from the submitted form, or ``(None, reason)``."""

    pick = form.get("pick", "")
    if pick == "custom":
        counts = {}
        for index, row in enumerate(ask["rows"]):
            raw = (form.get(f"count_{index}") or "0").strip() or "0"
            if not raw.isdigit() or int(raw) > 200:
                return None, "Pallet counts must be whole numbers."
            if int(raw):
                counts[row["sku"]] = int(raw)
        if not counts:
            return None, "Set at least one pallet."
        return counts, ""
    for preset in ask["presets"]:
        if preset["value"] == pick:
            return dict(preset["counts"]), ""
    return None, "Choose how the cans ship."


def describe(rows: dict, counts: dict) -> str:
    """``1 x 10-layer half + 1 x 11-layer half``."""

    parts = []
    for sku, n in counts.items():
        row = rows[sku]
        layers = f"{row['layer_count']}-layer " if row["layer_count"] else ""
        kind = "full-height pallet" if is_full_height(row_to_sku(row)) else "half pallet"
        parts.append(f"{n} × {layers}{kind}{'s' if n > 1 else ''}")
    return " + ".join(parts)
