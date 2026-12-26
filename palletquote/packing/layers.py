"""Full single-SKU pallets, then leftover layers as superitems.

Full pallets are ``quantity // cases_per_pallet``. They are not sent through
the 3D packer. What remains becomes one superitem per full layer, plus loose
cases for the last partial layer.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

from palletquote.models import (
    SHARE_DECK_HEIGHT_IN,
    Limits,
    OrderLine,
    Sku,
    footprint_type,
    resolve_orientation,
)
from palletquote.packing.repack import RepackSettings, describe, estimate_box, units_per_case
from palletquote.packing.units import CaseDemand, is_can_ends, parse_half_pallet_count

WIDE_FOOTPRINT = (56.0, 44.0)
HALF_FOOTPRINT = (48.0, 20.0)
_WIDE_FLOOR = frozenset(WIDE_FOOTPRINT)
# "8 layers" in a published can name. Absent means the layer count is unknown.
_LAYER_COUNT = re.compile(r"(\d+)\s*layers?\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Piece:
    """A full pallet, one leftover layer, or one loose case."""

    sku: Sku
    kind: str
    case_count: int
    length_in: float
    width_in: float
    height_in: float
    weight_lb: float
    pallet_length_in: float
    pallet_width_in: float
    cases_per_layer: int
    case_length_in: float
    case_width_in: float
    case_height_in: float
    warnings: tuple[str, ...] = ()
    handling_unit: str = "pallet"
    units: int = 0
    layers: int = 0


def select_footprint(
    sku: Sku,
    limits: Limits,
    footprint_hint: object | None = None,
) -> tuple[float, float, str | None]:
    """48x40 unless the SKU, a half-pallet mark, or a history hint says otherwise.

    Saved pallet dimensions win over a half-pallet name. 56x44 comes from those
    dimensions or a history hint, not from the product name.
    """

    if sku.pallet_length_in and sku.pallet_width_in:
        return float(sku.pallet_length_in), float(sku.pallet_width_in), None
    if is_half_pallet(sku):
        return HALF_FOOTPRINT[0], HALF_FOOTPRINT[1], "half pallet footprint 48x20"
    if _is_wide(footprint_hint):
        return WIDE_FOOTPRINT[0], WIDE_FOOTPRINT[1], "footprint 56x44 from history hint"
    if footprint_hint not in (None, "", (48, 40), (48.0, 40.0), "48x40", "48X40"):
        return (
            float(limits.pallet_length_in),
            float(limits.pallet_width_in),
            f"footprint hint {footprint_hint} ignored; using default footprint 48x40",
        )
    return (
        float(limits.pallet_length_in),
        float(limits.pallet_width_in),
        "default footprint 48x40",
    )


def pallet_size(sku: Sku, limits: Limits, footprint_hint: object | None = None) -> tuple[float, float, str | None]:
    """Footprint for this SKU, and a note when it is not the SKU's own.

    A can pallet uses its 56x44 floor even when the pallet fields were left
    blank, so the check does not measure it against the 48x40 default.
    """

    length, width, note = select_footprint(sku, limits, footprint_hint)
    if not is_can_pallet(sku):
        return length, width, note
    if sku.pallet_length_in and sku.pallet_width_in:
        return float(sku.pallet_length_in), float(sku.pallet_width_in), None
    return float(sku.length_in), float(sku.width_in), None


def cases_that_fit(case_length: float, case_width: float, pallet_length: float, pallet_width: float) -> int:
    if min(case_length, case_width, pallet_length, pallet_width) <= 0:
        return 0
    return int(pallet_length // case_length) * int(pallet_width // case_width)


def allowed_faces(
    length: float,
    width: float,
    height: float,
    orientation: str,
) -> list[tuple[float, float, float]]:
    """Orientations ``(length, width, height)`` the packer may try.

    ``fixed`` keeps the given axes. ``yaw_only`` may swap length and width.
    ``any`` may also tip the case onto a side.
    """

    if orientation == "fixed":
        return [(length, width, height)]
    faces = [(length, width, height)]
    if (width, length, height) != (length, width, height):
        faces.append((width, length, height))
    if orientation == "yaw_only":
        return faces
    for option in (
        (height, width, length),
        (length, height, width),
        (width, height, length),
        (height, length, width),
    ):
        if option not in faces:
            faces.append(option)
    return faces


def derive_cases_per_layer(
    case_length: float,
    case_width: float,
    case_height: float,
    pallet_length: float,
    pallet_width: float,
    orientation: str,
) -> int:
    """How many case footprints sit on the pallet for the allowed faces."""

    best = 0
    for base_length, base_width, _vertical in allowed_faces(case_length, case_width, case_height, orientation):
        best = max(best, cases_that_fit(base_length, base_width, pallet_length, pallet_width))
    return best


def max_cases_by_area(sku: Sku, pallet_length: float, pallet_width: float) -> int:
    """Hard upper bound on case footprints in one layer.

    Pallet area divided by the smallest face the SKU's orientation allows.
    No arrangement, grid or pinwheel, can beat it.
    """

    faces = allowed_faces(
        float(sku.length_in or 0),
        float(sku.width_in or 0),
        float(sku.height_in or 0),
        resolve_orientation(sku),
    )
    smallest = min(base_length * base_width for base_length, base_width, _vertical in faces)
    if smallest <= 0 or pallet_length <= 0 or pallet_width <= 0:
        return 0
    return int((pallet_length * pallet_width) / smallest + 1e-9)


def layer_count_errors(
    lines: Sequence[OrderLine],
    limits: Limits | None = None,
    footprint_hint: object | None = None,
) -> list[str]:
    """Supplied ``cases_per_layer`` values that cannot physically fit.

    Such a value would understate stack height and so overstate density.
    The order is rejected rather than corrected.
    """

    limits = limits or Limits()
    found: list[str] = []
    seen: set[str] = set()
    for line in lines:
        sku = line.sku
        if not (sku.cases_per_layer and sku.cases_per_layer > 0):
            continue
        if line.quantity is None or line.quantity <= 0:
            continue
        pallet_length, pallet_width, _note = pallet_size(sku, limits, footprint_hint)
        bound = max_cases_by_area(sku, pallet_length, pallet_width)
        if sku.cases_per_layer <= bound:
            continue
        label = (
            f"{sku.sku}: cases_per_layer {sku.cases_per_layer} cannot fit; at most {bound} "
            f"case footprints fit on {pallet_length:g}x{pallet_width:g}"
        )
        if label not in seen:
            seen.add(label)
            found.append(label)
    return found


def _floor(length: float, width: float) -> frozenset[float]:
    return frozenset((float(length), float(width)))


def is_can_pallet(sku: Sku) -> bool:
    """True when one case is one 56x44 pallet.

    The case floor is 56x44 and ``cases_per_pallet`` is 1, because that row is
    the pallet. Height and weight come from the SKU. A half-pallet name such
    as ``16 oz (2HP)`` is not a can pallet, and neither is a smaller case that
    only rides on a 56x44 footprint. An explicit footprint other than 56x44
    stays on the ordinary path.
    """

    if is_half_pallet(sku) or sku.cases_per_pallet != 1:
        return False
    if not sku.length_in or not sku.width_in:
        return False
    if _floor(sku.length_in, sku.width_in) != _WIDE_FLOOR:
        return False
    if sku.pallet_length_in is None and sku.pallet_width_in is None:
        return True
    if not sku.pallet_length_in or not sku.pallet_width_in:
        return False
    return _floor(sku.pallet_length_in, sku.pallet_width_in) == _WIDE_FLOOR


def _published_layers(sku: Sku) -> int:
    """Layer count written in the name, or 0 when the name does not publish one."""

    match = _LAYER_COUNT.search(sku.name or "")
    if match is None:
        return 0
    value = int(match.group(1))
    return value if value > 0 else 0


def _can_pallet_pieces(demand: CaseDemand, pallet_length: float, pallet_width: float, local: list[str]) -> list[Piece]:
    """One full pallet per case, using the SKU height and weight.

    Each piece is ``full_pallet``, so it never enters the 3D packer. The layer
    count is whatever the name publishes (``8 layers``); it is not invented.
    """

    sku = demand.sku
    layers = _published_layers(sku)
    pieces = [
        _full_piece(sku, 1, 1, pallet_length, pallet_width, local, layers=layers)
        for _ in range(demand.case_count)
    ]
    note = (
        f"{sku.sku}: can pallet {pallet_length:g}x{pallet_width:g}, "
        f"{float(sku.height_in):g} in, {float(sku.weight_lb):g} lb"
    )
    if layers:
        note = f"{note}, {layers} layers"
    local.append(note)
    return pieces


def _short_pallet(sku: Sku, units: int) -> str:
    """A remainder under one pallet. No height and no weight are guessed."""

    per = sku.units_per_case if sku.units_per_case and sku.units_per_case > 0 else 1
    return (
        f"{sku.sku}: {units} unit(s) are short of one full pallet ({per} per pallet) "
        "and were flagged; not packed, and no height or weight was guessed"
    )


def is_half_pallet(sku: Sku) -> bool:
    """True when the SKU or its name marks a half pallet (``2HP``)."""

    if sku.handling_unit == "half_pallet":
        return True
    return parse_half_pallet_count(sku.name) is not None


def build_pieces(
    demands: Sequence[CaseDemand],
    limits: Limits | None = None,
    footprint_hint: object | None = None,
    repack: RepackSettings | None = None,
) -> tuple[tuple[Piece, ...], tuple[str, ...]]:
    limits = limits or Limits()
    pieces: list[Piece] = []
    warnings: list[str] = []
    for demand in _merge(demands):
        if demand.case_count <= 0 and demand.leftover_units <= 0:
            warnings.extend(demand.warnings)
            continue
        sku = demand.sku
        if sku.pallet_share:
            pieces.extend(_share_pieces(sku, demand.case_count))
            warnings.extend(demand.warnings)
            continue
        pallet_length, pallet_width, footprint_note = pallet_size(sku, limits, footprint_hint)
        local = list(demand.warnings)
        if footprint_note:
            local.append(footprint_note)
        if demand.case_count > 0:
            if is_can_pallet(sku):
                pieces.extend(_can_pallet_pieces(demand, pallet_length, pallet_width, local))
            else:
                pieces.extend(_case_pieces(demand, pallet_length, pallet_width, local))
        if demand.leftover_units > 0:
            if is_can_pallet(sku):
                local.append(_short_pallet(sku, demand.leftover_units))
            else:
                repacked = _repack_piece(sku, demand.leftover_units, pallet_length, pallet_width, local, repack)
                if repacked is not None:
                    pieces.append(repacked)
        warnings.extend(local)
    return tuple(pieces), tuple(_unique(warnings))


def _share_pieces(sku: Sku, count: int) -> list[Piece]:
    """Full pallets, then one stack that takes its share of a full pallet's height."""

    per = int(sku.cases_per_pallet)
    product = float(sku.height_in) - SHARE_DECK_HEIGHT_IN
    length, width = float(sku.length_in), float(sku.width_in)

    def piece(kind: str, number: int) -> Piece:
        height = product if number == per else math.ceil(product * number / per * 10 - 1e-9) / 10
        return Piece(
            sku=sku, kind=kind, case_count=number,
            length_in=length, width_in=width, height_in=height,
            weight_lb=round(number * float(sku.weight_lb), 6),
            pallet_length_in=length, pallet_width_in=width, cases_per_layer=number,
            case_length_in=length, case_width_in=width, case_height_in=height,
        )

    full, rest = divmod(count, per)
    return [piece("full_pallet", per) for _ in range(full)] + ([piece("share", rest)] if rest else [])


def _case_pieces(demand: CaseDemand, pallet_length: float, pallet_width: float, local: list[str]) -> list[Piece]:
    """Full pallets, leftover layers, and loose cases for the whole cases of one SKU."""

    sku = demand.sku
    pieces: list[Piece] = []
    if sku.orientation not in ("any", "yaw_only", "fixed") and not sku.upright_only:
        local.append(f"{sku.sku}: orientation {sku.orientation!r} ignored; using yaw_only")
    layer_count, layer_note = _resolve_cases_per_layer(sku, pallet_length, pallet_width)
    if layer_note:
        local.append(layer_note)
    if layer_count is None:
        local.append(f"{sku.sku}: case footprint does not fit the pallet; packed as loose cases")
        for _ in range(demand.case_count):
            pieces.append(_case_piece(sku, pallet_length, pallet_width, local))
        if is_can_ends(sku.sku) and footprint_type(pallet_length, pallet_width) != "can":
            local.append(f"{sku.sku}: can ends can sit on a can pallet")
        return pieces
    per_pallet = sku.cases_per_pallet if sku.cases_per_pallet and sku.cases_per_pallet > 0 else None
    if per_pallet is None:
        local.append(f"{sku.sku}: cases_per_pallet unknown; no full pallets were formed")
        full_pallets = 0
        remainder = demand.case_count
    else:
        full_pallets = demand.case_count // per_pallet
        remainder = demand.case_count % per_pallet
    for _ in range(full_pallets):
        pieces.append(_full_piece(sku, per_pallet, layer_count, pallet_length, pallet_width, local))
    layer_items = remainder // layer_count
    loose = remainder % layer_count
    for _ in range(layer_items):
        pieces.append(_layer_piece(sku, layer_count, pallet_length, pallet_width, local))
    for _ in range(loose):
        pieces.append(_case_piece(sku, pallet_length, pallet_width, local))
    # A full pallet of ends stays whole. Only the remainder can sit on a can pallet.
    if (
        is_can_ends(sku.sku)
        and footprint_type(pallet_length, pallet_width) != "can"
        and remainder > 0
    ):
        local.append(f"{sku.sku}: can ends can sit on a can pallet")
    return pieces


def _repack_piece(
    sku: Sku,
    units: int,
    pallet_length: float,
    pallet_width: float,
    local: list[str],
    settings: RepackSettings | None,
) -> Piece | None:
    """One estimated box for the stray units of a SKU."""

    box = estimate_box(sku, units, settings)
    if box is None:
        return None
    local.append(describe(box, sku))
    return Piece(
        sku=sku,
        kind="repack",
        case_count=1,
        length_in=box.length_in,
        width_in=box.width_in,
        height_in=box.height_in,
        weight_lb=box.weight_lb,
        pallet_length_in=pallet_length,
        pallet_width_in=pallet_width,
        cases_per_layer=1,
        case_length_in=box.length_in,
        case_width_in=box.width_in,
        case_height_in=box.height_in,
        warnings=tuple(local),
        handling_unit=_handling_unit(sku),
        units=units,
    )


def _resolve_cases_per_layer(sku: Sku, pallet_length: float, pallet_width: float) -> tuple[int | None, str | None]:
    derived = derive_cases_per_layer(
        float(sku.length_in or 0),
        float(sku.width_in or 0),
        float(sku.height_in or 0),
        pallet_length,
        pallet_width,
        resolve_orientation(sku),
    )
    if sku.cases_per_layer and sku.cases_per_layer > 0:
        if sku.cases_per_layer > derived:
            return sku.cases_per_layer, (
                f"{sku.sku}: cases_per_layer {sku.cases_per_layer} is above the {derived} a simple grid "
                f"fits on {pallet_length:g}x{pallet_width:g}; a layer is sized as the full pallet footprint"
            )
        return sku.cases_per_layer, None
    if derived <= 0:
        return None, f"{sku.sku}: cases_per_layer derived as 0 on {pallet_length:g}x{pallet_width:g}"
    return derived, (
        f"{sku.sku}: cases_per_layer derived as {derived} on {pallet_length:g}x{pallet_width:g}"
    )


def _full_piece(sku, case_count, cases_per_layer, pallet_length, pallet_width, warnings, layers: int = 0) -> Piece:
    stack = math.ceil(case_count / cases_per_layer)
    return Piece(
        sku=sku,
        kind="full_pallet",
        case_count=case_count,
        length_in=pallet_length,
        width_in=pallet_width,
        height_in=stack * float(sku.height_in),
        weight_lb=case_count * float(sku.weight_lb),
        pallet_length_in=pallet_length,
        pallet_width_in=pallet_width,
        cases_per_layer=cases_per_layer,
        case_length_in=float(sku.length_in),
        case_width_in=float(sku.width_in),
        case_height_in=float(sku.height_in),
        warnings=tuple(warnings),
        handling_unit=_handling_unit(sku),
        layers=layers,
    )


def _layer_piece(sku, case_count, pallet_length, pallet_width, warnings) -> Piece:
    base_length, base_width, vertical = _layer_orientation(sku, pallet_length, pallet_width)
    length, width, height = _grid_box(
        base_length,
        base_width,
        vertical,
        case_count,
        pallet_length,
        pallet_width,
    )
    return Piece(
        sku=sku,
        kind="layer",
        case_count=case_count,
        length_in=length,
        width_in=width,
        height_in=height,
        weight_lb=case_count * float(sku.weight_lb),
        pallet_length_in=pallet_length,
        pallet_width_in=pallet_width,
        cases_per_layer=case_count,
        case_length_in=float(sku.length_in),
        case_width_in=float(sku.width_in),
        case_height_in=float(sku.height_in),
        warnings=tuple(warnings),
        handling_unit=_handling_unit(sku),
    )


def _case_piece(sku, pallet_length, pallet_width, warnings) -> Piece:
    return Piece(
        sku=sku,
        kind="case",
        case_count=1,
        length_in=float(sku.length_in),
        width_in=float(sku.width_in),
        height_in=float(sku.height_in),
        weight_lb=float(sku.weight_lb),
        pallet_length_in=pallet_length,
        pallet_width_in=pallet_width,
        cases_per_layer=1,
        case_length_in=float(sku.length_in),
        case_width_in=float(sku.width_in),
        case_height_in=float(sku.height_in),
        warnings=tuple(warnings),
        handling_unit=_handling_unit(sku),
    )


def _layer_orientation(sku: Sku, pallet_length: float, pallet_width: float) -> tuple[float, float, float]:
    length, width, height = float(sku.length_in), float(sku.width_in), float(sku.height_in)
    best = (length, width, height)
    best_count = -1
    for base_length, base_width, vertical in allowed_faces(length, width, height, resolve_orientation(sku)):
        count = cases_that_fit(base_length, base_width, pallet_length, pallet_width)
        if count > best_count:
            best = (base_length, base_width, vertical)
            best_count = count
    return best


def _handling_unit(sku: Sku) -> str:
    return "half_pallet" if is_half_pallet(sku) else "pallet"


def _grid_box(case_length, case_width, case_height, count, pallet_length, pallet_width):
    across = int(pallet_length // case_length) if case_length > 0 else 0
    if across <= 0:
        # A case longer than the pallet keeps its own size (locked by tests).
        return case_length, case_width, case_height
    # A multi-case layer never shrinks to one case's size. When the grid cannot
    # hold the count, assume the layer fills the footprint.
    rows = math.ceil(count / across)
    used_length = (min(count, across) if rows == 1 else across) * case_length
    used_width = rows * case_width
    if used_width > pallet_width:
        return pallet_length, pallet_width, case_height
    return used_length, used_width, case_height


def _merge(demands: Sequence[CaseDemand]) -> tuple[CaseDemand, ...]:
    grouped: dict[str, list[CaseDemand]] = {}
    order: list[str] = []
    for demand in demands:
        if demand.sku.sku not in grouped:
            order.append(demand.sku.sku)
        grouped.setdefault(demand.sku.sku, []).append(demand)
    merged: list[CaseDemand] = []
    for code in order:
        group = grouped[code]
        if any(item.sku != group[0].sku for item in group[1:]):
            merged.extend(group)
            continue
        warnings = tuple(_unique(warning for item in group for warning in item.warnings))
        carried, leftover = divmod(sum(item.leftover_units for item in group), units_per_case(group[0].sku))
        merged.append(
            CaseDemand(
                sku=group[0].sku,
                case_count=sum(item.case_count for item in group) + carried,
                warnings=warnings,
                leftover_units=leftover,
            )
        )
    return tuple(merged)


def _is_wide(hint: object | None) -> bool:
    if hint is None:
        return False
    if isinstance(hint, str):
        return hint.lower().replace(" ", "") in {"56x44", "56×44"}
    try:
        length, width = float(hint[0]), float(hint[1])
    except (TypeError, IndexError, ValueError):
        return False
    return {length, width} == {56.0, 44.0}


def _unique(items) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered
