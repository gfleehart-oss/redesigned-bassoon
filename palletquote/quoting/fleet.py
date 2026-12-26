"""Fleet limits, mixed-load fit, and route assignment.

Rates and bed drawings are not stored here. A truck is assigned only when it
is available, the weight fits, and the pallet mix is in a supplied
(standard, can) table or on a supplied bed. With neither, a load of one pallet
type is held to that truck's stated cap and a mixed load does not fit. Standard
and can counts are never added as ratios. Cold chain is a SKU flag; an empty prefix list matches nothing.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from palletquote.models import OrderLine, Pallet, Sku

PENDING_DATA = "PENDING: DATA NEEDED"
_MISSING_FIELDS = ("ship-to", "pallet count", "weight", "pallet type")
_STANDARD_SIZE = (48.0, 40.0)
_CAN_SIZE = (56.0, 44.0)


@dataclass(frozen=True, slots=True)
class Truck:
    """One vehicle. Bed inches and the fit table stay empty until supplied.

    ``max_standard`` and ``max_can`` are the pure-load caps from the fleet
    table. They are not a mix ratio. ``pallet_positions`` is a single slot
    count (the Sprinter's 3) and is not a standard/can split.
    """

    name: str
    max_weight_lb: float
    available: bool
    max_standard: int | None = None
    max_can: int | None = None
    pallet_positions: int | None = None
    refrigerated: bool = False
    bed_length_in: float | None = None
    bed_width_in: float | None = None
    fit_table: frozenset[tuple[int, int]] = frozenset()


@dataclass(frozen=True, slots=True)
class RouteDecision:
    status: str
    missing: tuple[str, ...] = ()
    truck: str | None = None
    placed: bool = False
    reason: str = ""


def default_fleet() -> tuple[Truck, ...]:
    """The six named trucks. Sprinter, Hulk, and Newbie start unavailable.

    No F150, no rental, and no invented bed dimensions. Until a fit table or a
    bed size is supplied, only single-type loads can be assigned.
    """

    return (
        Truck("Semi", 40000, True, max_standard=24, max_can=20),
        Truck("905", 10000, True, max_standard=12, max_can=10),
        Truck("Reefer", 10000, True, max_standard=12, max_can=10, refrigerated=True),
        Truck("Hulk", 10000, False, max_standard=12, max_can=10),
        Truck("Newbie", 8000, False, max_standard=12, max_can=10),
        Truck("Sprinter", 3000, False, pallet_positions=3),
    )


def load_fits(
    truck: Truck,
    standard: int,
    can: int,
    weight_lb: float,
    *,
    fit_table: Iterable[tuple[int, int]] | None = None,
    stated_caps: bool = True,
) -> bool:
    """True when this load is inside the truck's weight and floor.

    Availability is not checked here. The caller skips trucks that are not
    in service. ``stated_caps`` is off once any load table is supplied, so a
    configured fleet is held to its tables. Weight may equal the cap and may not go over it. Zero,
    negative, and non-finite weights do not fit.
    """

    if standard < 0 or can < 0:
        return False
    if not _positive_finite(weight_lb) or weight_lb > truck.max_weight_lb:
        return False
    if truck.max_standard is not None and standard > truck.max_standard:
        return False
    if truck.max_can is not None and can > truck.max_can:
        return False
    if truck.pallet_positions is not None and standard + can > truck.pallet_positions:
        return False
    table = _as_table(truck.fit_table if fit_table is None else fit_table)
    if stated_caps and not table and not (truck.bed_length_in and truck.bed_width_in):
        return _pure_load_fits(truck, standard, can)
    return mixed_load_fits(
        standard,
        can,
        fit_table=table,
        bed_length_in=truck.bed_length_in,
        bed_width_in=truck.bed_width_in,
    )


def _pure_load_fits(truck: Truck, standard: int, can: int) -> bool:
    """One pallet type against its own stated cap, for a truck with no table or bed.

    A mix of standard and can pallets is not decided here.
    """

    if standard and can:
        return False
    count, cap = (can, truck.max_can) if can else (standard, truck.max_standard)
    return cap is not None and count <= cap


def mixed_load_fits(
    standard: int,
    can: int,
    *,
    fit_table: frozenset[tuple[int, int]] | None = None,
    bed_length_in: float | None = None,
    bed_width_in: float | None = None,
) -> bool:
    """Floor-space check. Ratios of the two pallet caps are not used.

    A non-empty table is the whole answer: the pair is in it or it is not.
    An empty table falls through to the bed, and a truck with neither does
    not fit.
    """

    if standard < 0 or can < 0:
        return False
    if fit_table:
        return (standard, can) in fit_table
    if bed_length_in and bed_width_in and bed_length_in > 0 and bed_width_in > 0:
        return bed_fits(bed_length_in, bed_width_in, standard, can)
    return False


def bed_fits(bed_length_in: float, bed_width_in: float, standard: int, can: int) -> bool:
    """Place 48x40 and 56x44 rectangles on the bed.

    Each pallet may turn on its own. One shared turn per type is tried
    first, then a shelf search that picks a turn per pallet.
    """

    if standard < 0 or can < 0:
        return False
    if standard == 0 and can == 0:
        return True
    beds = ((bed_length_in, bed_width_in), (bed_width_in, bed_length_in))
    standard_faces = (_STANDARD_SIZE, (_STANDARD_SIZE[1], _STANDARD_SIZE[0]))
    can_faces = (_CAN_SIZE, (_CAN_SIZE[1], _CAN_SIZE[0]))
    bases = [_STANDARD_SIZE] * standard + [_CAN_SIZE] * can
    for length, width in beds:
        for standard_face in standard_faces:
            for can_face in can_faces:
                if _beside(length, width, standard_face, standard, can_face, can):
                    return True
                if _beside(length, width, can_face, can, standard_face, standard):
                    return True
                sizes = [standard_face] * standard + [can_face] * can
                if _shelf(length, width, sizes) or _shelf(length, width, list(reversed(sizes))):
                    return True
        if _shelf_turns(length, width, bases):
            return True
        flipped = list(reversed(bases))
        if flipped != bases and _shelf_turns(length, width, flipped):
            return True
    return False


def assign_truck(
    *,
    ship_to=None,
    plan=None,
    standard: int | None = None,
    can: int | None = None,
    pallet_count: int | None = None,
    weight_lb: float | None = None,
    cold_chain: bool | None = None,
    lines: Sequence[OrderLine] | None = None,
    fleet: Sequence[Truck] | None = None,
    fit_tables: Mapping[str, Iterable[tuple[int, int]]] | None = None,
    cold_chain_prefixes: Sequence[str] = (),
) -> RouteDecision:
    """Pick an available truck, or hold the order when data is missing.

    A missing ship-to, pallet count, weight, or pallet type returns
    ``PENDING: DATA NEEDED`` and does not name a truck. A blank cold-chain
    flag is a dry load. Reefer is used only when a SKU or the caller says so.
    """

    load = _resolve_load(plan, standard, can, pallet_count, weight_lb)
    cold = resolve_cold_chain(cold_chain, lines, cold_chain_prefixes)
    missing = _missing(ship_to, load)
    if missing:
        return RouteDecision(PENDING_DATA, missing, None, False, "missing data")

    trucks = tuple(default_fleet() if fleet is None else fleet)
    chosen = _choose_truck(
        trucks,
        load.standard,
        load.can,
        load.weight_lb,
        cold is True,
        fit_tables,
    )
    if chosen is None:
        reason = "cold chain requires an available reefer" if cold else "no available truck fits"
        return RouteDecision("UNASSIGNED", (), None, False, reason)
    return RouteDecision("ASSIGNED", (), chosen.name, True, "")


def resolve_cold_chain(
    cold_chain: bool | None,
    lines: Sequence[OrderLine] | None,
    prefixes: Sequence[str] = (),
) -> bool:
    """True only when reefer was selected. A blank flag is dry freight.

    Prefixes are matched only when the caller passes them. An empty list
    matches nothing, including codes that look like wine or grapes.
    """

    usable = tuple(prefix for prefix in prefixes if prefix)
    if cold_chain is True:
        return True
    if not lines:
        return False
    return any(_sku_cold(line.sku, usable) is True for line in lines)


@dataclass(frozen=True, slots=True)
class _Load:
    standard: int
    can: int
    weight_lb: float
    count_known: bool
    type_known: bool
    weight_known: bool


def _resolve_load(plan, standard, can, pallet_count, weight_lb) -> _Load:
    if plan is not None:
        pallets = getattr(plan, "pallets", None) or ()
        if len(pallets) == 0:
            return _Load(0, 0, 0.0, False, False, False)
        standard_count = 0
        can_count = 0
        weight = 0.0
        type_known = True
        weight_known = True
        for pallet in pallets:
            kind = _type_of(pallet)
            if kind == "standard":
                standard_count += 1
            elif kind == "can":
                can_count += 1
            else:
                type_known = False
            pallet_weight = getattr(pallet, "weight_lb", None)
            if not _positive_finite(pallet_weight):
                weight_known = False
            else:
                weight += float(pallet_weight)
        return _Load(standard_count, can_count, weight, True, type_known, weight_known)

    counted_weight, weight_known = _counted_weight(weight_lb)
    if standard is not None and can is not None:
        return _Load(standard, can, counted_weight, True, True, weight_known)
    if pallet_count is not None:
        return _Load(0, 0, counted_weight, True, False, weight_known)
    return _Load(0, 0, counted_weight, False, False, weight_known)


def _counted_weight(weight_lb) -> tuple[float, bool]:
    if not _positive_finite(weight_lb):
        return 0.0, False
    return float(weight_lb), True


def _positive_finite(weight_lb) -> bool:
    """True when ``weight_lb`` is a finite number above zero."""

    if isinstance(weight_lb, bool) or not isinstance(weight_lb, (int, float)):
        return False
    return math.isfinite(weight_lb) and weight_lb > 0


def _missing(ship_to, load: _Load) -> tuple[str, ...]:
    missing: list[str] = []
    if not has_ship_to(ship_to):
        missing.append("ship-to")
    if not load.count_known:
        missing.append("pallet count")
    if not load.weight_known:
        missing.append("weight")
    if not load.type_known:
        missing.append("pallet type")
    return tuple(field for field in _MISSING_FIELDS if field in missing)


def has_ship_to(ship_to) -> bool:
    if ship_to is None:
        return False
    if isinstance(ship_to, str):
        return bool(ship_to.strip())
    address = getattr(ship_to, "address", None)
    zip_code = getattr(ship_to, "zip", None)
    if isinstance(ship_to, Mapping):
        address = ship_to.get("address")
        zip_code = ship_to.get("zip")
    return bool(str(address or "").strip() or str(zip_code or "").strip())


def _choose_truck(trucks, standard, can, weight, cold: bool, fit_tables):
    fitting = []
    for truck in trucks:
        if not truck.available:
            continue
        if cold and not truck.refrigerated:
            continue
        table = _table_override(truck, fit_tables)
        if load_fits(truck, standard, can, weight, fit_table=table, stated_caps=not fit_tables):
            fitting.append(truck)
    if not fitting:
        return None
    return min(fitting, key=lambda truck: (truck.max_weight_lb, truck.name))


def _table_override(truck: Truck, fit_tables) -> Iterable[tuple[int, int]] | None:
    if not fit_tables:
        return None
    for key, pairs in fit_tables.items():
        if str(key).strip().casefold() == truck.name.casefold():
            return pairs
    return None


def _sku_cold(sku: Sku, prefixes: tuple[str, ...]) -> bool | None:
    if sku.cold_chain is True:
        return True
    if sku.cold_chain is False:
        return False
    code = sku.sku or ""
    for prefix in prefixes:
        if prefix and code.startswith(prefix):
            return True
    return None


def _type_of(pallet: Pallet) -> str | None:
    reported = getattr(pallet, "pallet_type", None)
    if reported in ("standard", "can"):
        return reported
    return None


def _as_table(pairs: Iterable[tuple[int, int]] | None) -> frozenset[tuple[int, int]]:
    if pairs is None:
        return frozenset()
    return frozenset((int(standard), int(can)) for standard, can in pairs)


def _grid_block(
    length: float,
    width: float,
    item_length: float,
    item_width: float,
    count: int,
) -> tuple[float, float] | None:
    if count == 0:
        return 0.0, 0.0
    if item_length <= 0 or item_width <= 0:
        return None
    columns = int(length // item_length)
    if columns <= 0:
        return None
    rows = math.ceil(count / columns)
    if rows * item_width > width + 1e-6:
        return None
    used_length = (count if count < columns else columns) * item_length
    return used_length, rows * item_width


def _beside(length, width, first_size, first_count, second_size, second_count) -> bool:
    block = _grid_block(length, width, first_size[0], first_size[1], first_count)
    if block is None:
        return False
    used_length, used_width = block
    if used_width > width + 1e-6 or used_length > length + 1e-6:
        return False
    other = _grid_block(length - used_length, width, second_size[0], second_size[1], second_count)
    return other is not None


def _shelf_turns(length: float, width: float, bases: list[tuple[float, float]]) -> bool:
    """Shelf-pack rectangles, choosing a turn for each one."""

    if not bases:
        return True
    area = sum(item_length * item_width for item_length, item_width in bases)
    if area > length * width + 1e-6:
        return False
    choices: list[tuple[tuple[float, float], ...]] = []
    for item_length, item_width in bases:
        if abs(item_length - item_width) <= 1e-6:
            choices.append(((item_length, item_width),))
            continue
        pair = ((item_length, item_width), (item_width, item_length))
        if not any(side_l <= length + 1e-6 and side_w <= width + 1e-6 for side_l, side_w in pair):
            return False
        choices.append(pair)
    failed: set[tuple[int, float, float, float]] = set()

    def place(index: int, x: float, y: float, shelf: float) -> bool:
        if index == len(choices):
            return True
        marker = (index, round(x, 3), round(y, 3), round(shelf, 3))
        if marker in failed:
            return False
        for item_length, item_width in choices[index]:
            if item_length > length + 1e-6 or item_width > width + 1e-6:
                continue
            shelf_height = max(shelf, item_width)
            if x + item_length <= length + 1e-6 and y + shelf_height <= width + 1e-6:
                if place(index + 1, x + item_length, y, shelf_height):
                    return True
            if x > 1e-6:
                new_y = y + shelf
                if new_y + item_width <= width + 1e-6 and place(index + 1, item_length, new_y, item_width):
                    return True
        failed.add(marker)
        return False

    return place(0, 0.0, 0.0, 0.0)


def _shelf(length: float, width: float, sizes: list[tuple[float, float]]) -> bool:
    x = 0.0
    y = 0.0
    shelf_height = 0.0
    for item_length, item_width in sizes:
        if item_length > length + 1e-6 or item_width > width + 1e-6:
            return False
        if x > 0 and x + item_length > length + 1e-6:
            y += shelf_height
            x = 0.0
            shelf_height = 0.0
        if y + item_width > width + 1e-6:
            return False
        shelf_height = max(shelf_height, item_width)
        x += item_length
    return True
