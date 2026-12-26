"""Repack stray units that do not fill a case into one estimated box.

Only the case is known, not the unit, so the units are modeled as a slice of
the case. Units sit in rows along the case's longer floor axis, so a leftover
of ``n`` units out of ``units_per_case`` keeps the case height and width and
takes ``n / units_per_case`` of the longer floor axis. Padding is added on
every side and the box is rounded up to the smallest box that holds the padded
block and the airspace volume. A box that would be as large as the original
case is replaced by the original case: a partial case ships in its own case.

Every figure here is an estimate. The defaults are placeholders to be set to
the boxes and packing materials actually used.
"""

from __future__ import annotations

from dataclasses import dataclass

from palletquote.models import Sku


def _grid_boxes() -> tuple[tuple[float, float, float], ...]:
    """Even-inch boxes, ``length >= width``, from 4 to 36 in."""

    lengths = (6, 8, 10, 12, 14, 16, 18, 20, 24, 30, 36)
    widths = (4, 6, 8, 10, 12, 14, 16, 18, 20, 24)
    heights = (4, 6, 8, 10, 12, 14, 16, 18, 20, 24)
    return tuple(
        (float(length), float(width), float(height))
        for length in lengths
        for width in widths
        if width <= length
        for height in heights
    )


@dataclass(frozen=True, slots=True)
class RepackSettings:
    """Assumptions for the estimated box. Inside dimensions, inches and pounds.

    ``airspace_pct`` is extra volume over the units' own volume. ``padding_in``
    is cushioning on each side of the block. ``box_tare_lb`` covers the box and
    its packing material. ``boxes`` is the catalog to choose from.
    """

    airspace_pct: float = 0.15
    padding_in: float = 0.5
    box_tare_lb: float = 1.0
    boxes: tuple[tuple[float, float, float], ...] = _grid_boxes()


@dataclass(frozen=True, slots=True)
class RepackBox:
    length_in: float
    width_in: float
    height_in: float
    weight_lb: float
    units: int
    source: str  # "estimated box" or "original case"
    unit_weight_lb: float


def units_per_case(sku: Sku) -> int:
    return sku.units_per_case if sku.units_per_case and sku.units_per_case > 0 else 1


def estimate_box(sku: Sku, units: int, settings: RepackSettings | None = None) -> RepackBox | None:
    """One box for ``units`` stray units of ``sku``, or None when there are none.

    The caller must already have rejected a SKU with a missing weight or size.
    """

    settings = settings or RepackSettings()
    per_case = units_per_case(sku)
    if units <= 0 or per_case <= 1:
        return None
    case_length, case_width, case_height = float(sku.length_in), float(sku.width_in), float(sku.height_in)
    unit_weight = float(sku.weight_lb) / per_case
    weight = round(units * unit_weight + settings.box_tare_lb, 6)
    longer, shorter = max(case_length, case_width), min(case_length, case_width)

    fraction = min(units / per_case, 1.0)
    pad = 2.0 * max(settings.padding_in, 0.0)
    # Cutting the longer axis down can make it the shorter one, so sort the
    # padded floor before comparing it with a box (length >= width).
    need_longer, need_shorter = sorted((longer * fraction + pad, shorter + pad), reverse=True)
    need_height = case_height + pad
    case_volume = case_length * case_width * case_height
    need_volume = (case_volume / per_case) * units * (1.0 + max(settings.airspace_pct, 0.0))

    fits = [
        box
        for box in settings.boxes
        if box[0] >= need_longer - 1e-9
        and box[1] >= need_shorter - 1e-9
        and box[2] >= need_height - 1e-9
        and box[0] * box[1] * box[2] >= need_volume - 1e-9
    ]
    if fits:
        best = min(fits, key=lambda box: (box[0] * box[1] * box[2], box[0], box[1], box[2]))
        if best[0] * best[1] * best[2] < case_volume - 1e-9:
            return RepackBox(best[0], best[1], best[2], weight, units, "estimated box", unit_weight)
    return RepackBox(case_length, case_width, case_height, weight, units, "original case", unit_weight)


def describe(box: RepackBox, sku: Sku) -> str:
    """A warning line that says what was assumed."""

    size = f"{box.length_in:g}x{box.width_in:g}x{box.height_in:g} in"
    return (
        f"{sku.sku}: {box.units} stray unit(s) do not fill a case; repacked into one {size} "
        f"{box.source} weighing {box.weight_lb:g} lb (estimate from {units_per_case(sku)} units per case; "
        f"confirm box size)"
    )


__all__ = ["RepackBox", "RepackSettings", "describe", "estimate_box", "units_per_case"]
