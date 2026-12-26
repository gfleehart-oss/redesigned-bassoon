"""Height, weight, support, stackability, upright, and fragile checks."""

from __future__ import annotations

from palletquote.models import Limits, Pallet, PlacedItem, StackingIssue

_EPS = 1e-6


def validate_pallet(
    pallet: Pallet,
    limits: Limits | None = None,
    *,
    height_limit: float,
    heavy_on_light: bool = False,
) -> tuple[str, ...]:
    """Return constraint failures for one pallet. An empty tuple means it holds."""

    limits = limits or Limits()
    messages: list[str] = []
    if pallet.height_in > height_limit + _EPS:
        messages.append(f"height: {pallet.height_in:g} in exceeds {height_limit:g} in")
    if pallet.weight_lb > limits.max_weight_lb + _EPS:
        messages.append(f"weight: {pallet.weight_lb:g} lb exceeds {limits.max_weight_lb:g} lb")
    items = pallet.items
    for item in items:
        if (
            item.x_in < -_EPS
            or item.y_in < -_EPS
            or item.x_in + item.length_in > pallet.length_in + _EPS
            or item.y_in + item.width_in > pallet.width_in + _EPS
        ):
            messages.append(f"support: {item.sku} overhangs the pallet footprint")
        if item.z_in > _EPS:
            covers = [
                (other.x_in, other.y_in, other.x_in + other.length_in, other.y_in + other.width_in)
                for other in items
                if other is not item and _sits_on(item, other)
            ]
            fraction = covered_fraction(item.x_in, item.y_in, item.length_in, item.width_in, covers)
            if fraction + _EPS < limits.support_ratio:
                messages.append(
                    f"support: {item.sku} support ratio {fraction:.2f} is below {limits.support_ratio:.2f}"
                )
        if (item.upright_only or item.orientation == "fixed") and _rotated(item):
            messages.append(f"upright: {item.sku} was rotated")
        elif item.orientation == "yaw_only" and abs(item.height_in - item.original_height_in) > _EPS:
            messages.append(f"upright: {item.sku} was tipped")
        for other in items:
            if other is item or not _sits_on(item, other):
                continue
            if not other.stackable:
                messages.append(f"stackability: {item.sku} sits on non-stackable {other.sku}")
            if other.fragile and item.weight_lb > other.weight_lb + _EPS:
                messages.append(
                    f"fragile: {item.sku} ({item.weight_lb:g} lb) sits on fragile {other.sku} "
                    f"({other.weight_lb:g} lb)"
                )
            if heavy_on_light and item.weight_lb > other.weight_lb + _allowance(other, limits) + _EPS:
                messages.append(
                    f"weight: {item.sku} ({item.weight_lb:g} lb) sits on lighter {other.sku} "
                    f"({other.weight_lb:g} lb){_rigidity_note(other)}"
                )
    return tuple(messages)


def stacking_issues(pallets, limits: Limits | None = None) -> tuple[StackingIssue, ...]:
    """Everything a person should check about what sits on what.

    Covers the same rules as ``validate_pallet`` (heavy on light, fragile,
    non-stackable) and adds a ``question`` for a heavier item on a lighter one
    that falls inside the tolerance. One issue per pallet, kind, and pair of
    SKUs, keeping the largest weight gap.
    """

    limits = limits or Limits()
    found: dict[tuple, StackingIssue] = {}
    for index, pallet in enumerate(pallets, start=1):
        for item in pallet.items:
            for other in pallet.items:
                if other is item or not _sits_on(item, other):
                    continue
                for issue in _pair_issues(index, item, other, limits):
                    key = (index, issue.kind, issue.upper_sku, issue.lower_sku)
                    kept = found.get(key)
                    if kept is None or issue.upper_lb - issue.lower_lb > kept.upper_lb - kept.lower_lb:
                        found[key] = issue
    return tuple(found.values())


def _pair_issues(index: int, item: PlacedItem, other: PlacedItem, limits: Limits):
    def make(kind, level, text, note=""):
        return StackingIssue(
            pallet=index, kind=kind, level=level, upper_sku=item.sku, lower_sku=other.sku,
            upper_lb=item.weight_lb, lower_lb=other.weight_lb,
            message=(
                f"pallet {index}: {item.sku} ({item.weight_lb:g} lb) {text} "
                f"{other.sku} ({other.weight_lb:g} lb){note}"
            ),
        )

    if not other.stackable:
        yield make("non_stackable", "violation", "sits on non-stackable")
    if other.fragile and item.weight_lb > other.weight_lb + _EPS:
        yield make("fragile", "violation", "sits on fragile")
    gap = item.weight_lb - other.weight_lb
    if gap > _EPS:
        if gap > _allowance(other, limits) + _EPS:
            yield make("heavy_on_light", "violation", "sits on lighter", _rigidity_note(other))
        elif other.rigidity != "rigid":
            lb, pct = limits.tolerance(other.rigidity)
            yield make(
                "within_tolerance", "question", "sits on slightly lighter",
                f" (within the {lb:g} lb / {pct:g}% tolerance for {other.rigidity} {other.sku}; "
                "check the lower item can carry it)",
            )


def _allowance(lower: PlacedItem, limits: Limits) -> float:
    """Pounds a heavier item may exceed ``lower`` before it counts as heavy on light.

    The tolerance comes from the lower item's rigidity: it is what must carry the load.
    """

    lb, pct = limits.tolerance(lower.rigidity)
    return max(lb, lower.weight_lb * pct / 100.0)


def _rigidity_note(lower: PlacedItem) -> str:
    return "" if lower.rigidity == "normal" else f" [{lower.rigidity}]"


def covered_fraction(
    x: float,
    y: float,
    length: float,
    width: float,
    covers: list[tuple[float, float, float, float]],
) -> float:
    """Share of the rectangle ``(x, y, length, width)`` covered by ``covers``.

    Each cover is ``(x0, y0, x1, y1)``. A ratio of 1 means nothing overhangs.
    """

    base = length * width
    if base <= _EPS:
        return 0.0
    uncovered = [(x, y, x + length, y + width)]
    for cover in covers:
        uncovered = _subtract_rect(uncovered, cover)
    open_area = sum(max(0.0, x1 - x0) * max(0.0, y1 - y0) for x0, y0, x1, y1 in uncovered)
    if open_area <= 1e-4:
        return 1.0
    return max(0.0, min(1.0, (base - open_area) / base))


def _subtract_rect(
    rects: list[tuple[float, float, float, float]],
    cut: tuple[float, float, float, float],
) -> list[tuple[float, float, float, float]]:
    cx0, cy0, cx1, cy1 = cut
    kept: list[tuple[float, float, float, float]] = []
    for x0, y0, x1, y1 in rects:
        ix0, iy0 = max(x0, cx0), max(y0, cy0)
        ix1, iy1 = min(x1, cx1), min(y1, cy1)
        if ix1 - ix0 <= _EPS or iy1 - iy0 <= _EPS:
            kept.append((x0, y0, x1, y1))
            continue
        if iy0 - y0 > _EPS:
            kept.append((x0, y0, x1, iy0))
        if y1 - iy1 > _EPS:
            kept.append((x0, iy1, x1, y1))
        if ix0 - x0 > _EPS:
            kept.append((x0, iy0, ix0, iy1))
        if x1 - ix1 > _EPS:
            kept.append((ix1, iy0, x1, iy1))
    return kept


def _sits_on(upper: PlacedItem, lower: PlacedItem) -> bool:
    if abs((lower.z_in + lower.height_in) - upper.z_in) > 0.05:
        return False
    return _xy_overlap(upper, lower)


def _xy_overlap(a: PlacedItem, b: PlacedItem) -> bool:
    return not (
        a.x_in + a.length_in <= b.x_in + _EPS
        or b.x_in + b.length_in <= a.x_in + _EPS
        or a.y_in + a.width_in <= b.y_in + _EPS
        or b.y_in + b.width_in <= a.y_in + _EPS
    )


def _rotated(item: PlacedItem) -> bool:
    return not (
        abs(item.length_in - item.original_length_in) <= _EPS
        and abs(item.width_in - item.original_width_in) <= _EPS
        and abs(item.height_in - item.original_height_in) <= _EPS
    )
