"""First-fit-decreasing placement on extreme points.

Full single-SKU pallets never enter this module. Callers pass leftover
layers and loose cases only.
"""

from __future__ import annotations

from collections.abc import Sequence

from palletquote.models import (
    SHARE_DECK_HEIGHT_IN,
    Limits,
    Pallet,
    PlacedItem,
    can_quote_extra_height_in,
    resolve_orientation,
    resolve_rigidity,
)
from palletquote.packing.classify import freight_class, suggest_class
from palletquote.packing.layers import Piece, allowed_faces
from palletquote.packing.validate import covered_fraction

_EPS = 1e-6


def pack_pieces(
    pieces: Sequence[Piece],
    *,
    height_cap: float,
    limits: Limits | None = None,
    lighter_tops: bool = False,
) -> list[Pallet]:
    """Pack partial layers into as few pallets as first-fit-decreasing allows."""

    limits = limits or Limits()
    tare, deck = _tare_and_deck(limits)
    groups: dict[tuple[float, float, str], list[Piece]] = {}
    for piece in pieces:
        if piece.kind == "full_pallet":
            raise ValueError("full single-SKU pallets are not packed in 3D")
        groups.setdefault((piece.pallet_length_in, piece.pallet_width_in, piece.handling_unit), []).append(piece)

    pallets: list[Pallet] = []
    for (length, width, handling_unit), group in groups.items():
        # Same reserve as full-pallet slicing: a can pallet's billed height is
        # the product plus 5.5 in, so the product has to fit in what remains.
        extra = can_quote_extra_height_in(length, width)
        # A half pallet on the can footprint skips the 64 in safe cap and is
        # held to the same upper end used when slicing a full stack.
        cap = height_cap
        if handling_unit == "half_pallet" and extra > 0:
            cap = max(height_cap, limits.upper_height_in)
        product_cap = max(0.0, cap - deck - extra)
        ordered = sorted(
            enumerate(group),
            key=lambda indexed: (
                indexed[1].sku.pallet_share,  # light stacks go on top, so they are placed last
                -_volume(indexed[1]),
                -indexed[1].weight_lb,
                indexed[1].sku.sku,
                indexed[1].kind,
                indexed[0],
            ),
        )
        bins: list[_Bin] = []
        for _, piece in ordered:
            placed = False
            for bin_ in bins:
                placement = _first_fit(bin_, piece, product_cap, limits, lighter_tops, tare)
                if placement is not None:
                    bin_.placements.append(placement)
                    placed = True
                    break
            if placed:
                continue
            fresh = _Bin(length, width, handling_unit)
            placement = _first_fit(fresh, piece, product_cap, limits, lighter_tops, tare)
            if placement is None:
                placement = _forced(piece)
                fresh.warnings.append(f"{piece.sku.sku} does not fit within pallet limits")
            fresh.placements.append(placement)
            bins.append(fresh)
        pallets.extend(_to_pallet(bin_, tare, deck) for bin_ in bins)
    return pallets


class _Bin:
    def __init__(self, length: float, width: float, handling_unit: str = "pallet") -> None:
        self.length = length
        self.width = width
        self.handling_unit = handling_unit
        self.placements: list[PlacedItem] = []
        self.warnings: list[str] = []

    @property
    def weight(self) -> float:
        return sum(item.weight_lb for item in self.placements)


def _volume(piece: Piece) -> float:
    """Cube used for first-fit-decreasing. Rounded so equal volumes tie."""

    return round(piece.length_in * piece.width_in * piece.height_in, 4)


def _first_fit(bin_: _Bin, piece: Piece, height_cap: float, limits: Limits, lighter_tops: bool, tare: float):
    for x, y, z in _extreme_points(bin_):
        for length, width, height in _orientations(piece):
            if _feasible(bin_, piece, x, y, z, length, width, height, height_cap, limits, lighter_tops, tare):
                return _placed(piece, x, y, z, length, width, height)
    return None


def _feasible(bin_, piece, x, y, z, length, width, height, height_cap, limits, lighter_tops, tare: float) -> bool:
    if x < -_EPS or y < -_EPS or z < -_EPS:
        return False
    if x + length > bin_.length + _EPS or y + width > bin_.width + _EPS:
        return False
    reserve = max(0.0, SHARE_DECK_HEIGHT_IN - limits.deck_height_in) if piece.sku.pallet_share else 0.0
    if z + height + reserve > height_cap + _EPS:
        return False
    if bin_.weight + piece.weight_lb + tare > limits.max_weight_lb + _EPS:
        return False
    for placed in bin_.placements:
        if _overlaps(x, y, z, length, width, height, placed):
            return False
    supporters = _supporters(bin_.placements, x, y, z, length, width)
    if z <= _EPS:
        return True
    if any(not item.stackable for item in supporters):
        return False
    if any(item.fragile and piece.weight_lb > item.weight_lb + _EPS for item in supporters):
        return False
    if lighter_tops and any(piece.weight_lb > item.weight_lb + _EPS for item in supporters):
        return False
    covers = [
        (item.x_in, item.y_in, item.x_in + item.length_in, item.y_in + item.width_in) for item in supporters
    ]
    return covered_fraction(x, y, length, width, covers) + _EPS >= limits.support_ratio


def _extreme_points(bin_: _Bin) -> list[tuple[float, float, float]]:
    points = [(0.0, 0.0, 0.0)]
    for item in bin_.placements:
        points.append((item.x_in + item.length_in, item.y_in, item.z_in))
        points.append((item.x_in, item.y_in + item.width_in, item.z_in))
        points.append((item.x_in, item.y_in, item.z_in + item.height_in))
    unique: list[tuple[float, float, float]] = []
    seen: set[tuple[float, float, float]] = set()
    for x, y, z in points:
        if x >= bin_.length - _EPS or y >= bin_.width - _EPS or z < -_EPS:
            continue
        key = (round(x, 4), round(y, 4), round(z, 4))
        if key in seen or _inside(x, y, z, bin_.placements):
            continue
        seen.add(key)
        unique.append((x, y, z))
    unique.sort(key=lambda point: (point[2], point[0], point[1]))
    return unique


def _orientations(piece: Piece) -> list[tuple[float, float, float]]:
    length, width, height = piece.length_in, piece.width_in, piece.height_in
    if piece.kind in ("layer", "share"):
        return [(length, width, height)]
    return allowed_faces(length, width, height, resolve_orientation(piece.sku))


def _placed(piece: Piece, x, y, z, length, width, height) -> PlacedItem:
    orientation = resolve_orientation(piece.sku)
    return PlacedItem(
        sku=piece.sku.sku,
        x_in=x,
        y_in=y,
        z_in=z,
        length_in=length,
        width_in=width,
        height_in=height,
        weight_lb=piece.weight_lb,
        upright_only=orientation == "fixed",
        fragile=piece.sku.fragile,
        stackable=piece.sku.stackable,
        rigidity=resolve_rigidity(piece.sku),
        kind=piece.kind,
        case_count=piece.case_count,
        case_length_in=piece.case_length_in,
        case_width_in=piece.case_width_in,
        case_height_in=piece.case_height_in,
        cases_per_layer=piece.cases_per_layer,
        original_length_in=piece.length_in,
        original_width_in=piece.width_in,
        original_height_in=piece.height_in,
        nmfc_class=piece.sku.nmfc_class,
        orientation=orientation,
        units=piece.units,
        share_height_in=float(piece.sku.height_in) if piece.sku.pallet_share else 0.0,
    )


def _forced(piece: Piece) -> PlacedItem:
    return _placed(piece, 0.0, 0.0, 0.0, piece.length_in, piece.width_in, piece.height_in)


def _to_pallet(bin_: _Bin, tare: float, deck: float) -> Pallet:
    goods_height = max((item.z_in + item.height_in for item in bin_.placements), default=0.0)
    extra = can_quote_extra_height_in(bin_.length, bin_.width)
    if any(item.share_height_in for item in bin_.placements):
        extra = max(extra, SHARE_DECK_HEIGHT_IN - deck)
    height = goods_height + deck + extra
    weight = round(bin_.weight + tare, 6)
    items = tuple(bin_.placements)
    return Pallet(
        length_in=bin_.length,
        width_in=bin_.width,
        height_in=height,
        weight_lb=weight,
        freight_class=pallet_freight_class(weight, bin_.length, bin_.width, height, items),
        handling_unit=bin_.handling_unit,
        items=items,
        warnings=tuple(bin_.warnings),
        full_single_sku=False,
    )


def _tare_and_deck(limits: Limits) -> tuple[float, float]:
    tare = limits.pallet_tare_lb if limits.pallet_tare_lb > 0 else 0.0
    deck = limits.deck_height_in if limits.deck_height_in > 0 else 0.0
    return tare, deck


def pallet_freight_class(weight, length, width, height, items: Sequence[PlacedItem]) -> str | None:
    """Density class of the handling unit, unless one SKU's NMFC override applies.

    An override on the only SKU replaces density. Mixed loads keep the density
    class unless every item carries the same override. Missing weight or a
    zero dimension still yields no class.
    """

    if suggest_class(weight, length, width, height) is None:
        return None
    overrides = [item.nmfc_class for item in items if item.nmfc_class]
    skus = {item.sku for item in items}
    if len(skus) == 1 and overrides:
        return str(overrides[0])
    if overrides and len(overrides) == len(items) and len(set(overrides)) == 1:
        return str(overrides[0])
    return suggest_class(weight, length, width, height)


def _overlaps(x, y, z, length, width, height, item: PlacedItem) -> bool:
    return not (
        x + length <= item.x_in + _EPS
        or item.x_in + item.length_in <= x + _EPS
        or y + width <= item.y_in + _EPS
        or item.y_in + item.width_in <= y + _EPS
        or z + height <= item.z_in + _EPS
        or item.z_in + item.height_in <= z + _EPS
    )


def _supporters(placements, x, y, z, length, width) -> list[PlacedItem]:
    found = []
    for item in placements:
        if abs((item.z_in + item.height_in) - z) > 0.05:
            continue
        separated = (
            x + length <= item.x_in + _EPS
            or item.x_in + item.length_in <= x + _EPS
            or y + width <= item.y_in + _EPS
            or item.y_in + item.width_in <= y + _EPS
        )
        if not separated:
            found.append(item)
    return found


def _inside(x, y, z, placements) -> bool:
    for item in placements:
        if (
            item.x_in + _EPS < x < item.x_in + item.length_in - _EPS
            and item.y_in + _EPS < y < item.y_in + item.width_in - _EPS
            and item.z_in + _EPS < z < item.z_in + item.height_in - _EPS
        ):
            return True
    return False
