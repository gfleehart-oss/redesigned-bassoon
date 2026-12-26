"""How a SKU is ordered: what a typed quantity counts, the minimum, and the multiple.

A SKU with no ``order_by`` keeps the older reading: a bare number is cases (cans and can ends
excepted). Nothing here fills in a rule that was not saved.
"""

from __future__ import annotations


def value(row, key):
    """A column that an older row may not have."""

    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def count(row, key) -> int:
    try:
        number = int(value(row, key) or 0)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def round_order(row, units: int) -> tuple[int, str]:
    """Raise ``units`` to the minimum, then up to the next multiple. Never down."""

    minimum, multiple = count(row, "min_order_qty"), count(row, "order_multiple")
    rounded = max(units, minimum) if units > 0 else units
    if multiple and rounded > 0:
        rounded = -(-rounded // multiple) * multiple
    if rounded == units:
        return units, ""
    name = str(value(row, "unit_name") or "").strip() or "unit"
    rules = []
    if minimum:
        rules.append(f"minimum {minimum:,}")
    if multiple:
        rules.append(f"sold in {multiple:,}s")
    return rounded, (
        f"{units:,} ordered, rounded up to {rounded:,} ({name} count; {', '.join(rules)}). "
        "Update the order to match."
    )


def pack_text(row, units: int) -> str:
    """``3 bundles`` or ``2 full bundles + 50 loose``."""

    per = count(row, "units_per_case")
    if per <= 1:
        return ""
    kind = str(value(row, "pack_type") or "").strip().lower() or "case"
    full, loose = divmod(units, per)
    plural = "" if full == 1 else "s"
    if not loose:
        return f"{full:,} {kind}{plural}"
    if not full:
        return f"{loose:,} loose"
    return f"{full:,} full {kind}{plural} + {loose:,} loose"
