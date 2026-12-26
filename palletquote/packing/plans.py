"""Compact, safe, and split pallet plans."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace

from palletquote.models import (
    CAN_QUOTE_EXTRA_HEIGHT_IN,
    SHARE_DECK_HEIGHT_IN,
    HandoffRecord,
    Limits,
    OrderLine,
    Pallet,
    PalletPlan,
    PlanBundle,
    PlacedItem,
    StackingOption,
    StackingReview,
    can_quote_extra_height_in,
    footprint_type,
    resolve_orientation,
    resolve_rigidity,
    rigidity_problem,
)
from palletquote.packing.layers import Piece, allowed_faces, build_pieces, is_can_pallet, layer_count_errors
from palletquote.packing.pack import _orientations, pack_pieces, pallet_freight_class
from palletquote.packing.repack import RepackSettings
from palletquote.packing.units import is_can_ends, is_dunnage_sku, lines_to_cases
from palletquote.packing.validate import covered_fraction, stacking_issues, validate_pallet


def build_plans(
    lines: Sequence[OrderLine],
    limits: Limits | None = None,
    accessorials: Sequence[str] = (),
    footprint_hint: object | None = None,
    repack: RepackSettings | None = None,
) -> PlanBundle:
    """Build the compact, safe, and split plans for one order.

    Any SKU missing a weight or a dimension rejects the order. No class and
    no rate handoff are emitted for that order. Derived footprints, layer
    counts, and name-parsed pallet quantities are listed on each plan. Units
    that do not fill a case are repacked into one estimated box per SKU; see
    ``repack`` for the assumptions.
    """

    limits = limits or Limits()
    accessorials = tuple(accessorials)
    lines, ignored = _drop_dunnage(lines)
    if ignored and not lines:
        note = tuple(ignored) + (
            "order has nothing to ship; FRAME, PALLET, and SLIP are already in the can pallet",
        )
        return PlanBundle(
            compact=_empty("compact", note),
            safe=_empty("safe", note),
            split=_empty("split", note),
            input_errors=("order has nothing to ship; FRAME, PALLET, and SLIP are already in the can pallet",),
        )
    missing = missing_data(lines)
    if missing:
        note = ("missing weight or dimensions; no class and no rate handoff", *ignored)
        return PlanBundle(
            compact=_empty("compact", note),
            safe=_empty("safe", note),
            split=_empty("split", note),
            missing_data=tuple(missing),
        )
    errors = input_errors(lines, limits, footprint_hint)
    if errors:
        note = ("unusable order input; no class and no rate handoff", *ignored)
        return PlanBundle(
            compact=_empty("compact", note),
            safe=_empty("safe", note),
            split=_empty("split", note),
            input_errors=tuple(errors),
        )

    pieces, warnings = build_pieces(lines_to_cases(lines), limits, footprint_hint, repack)
    warnings = _unique([*ignored, *warnings, *_rigidity_warnings(lines)])
    compact, _, _ = _assemble(pieces, limits, limits.max_height_in, lighter_tops=False, slice_full=False)
    safe, safe_notes, safe_complete = _assemble(
        pieces, limits, limits.safe_height_in, lighter_tops=True, slice_full=True
    )
    compact_violations = _collect_violations(compact, limits, limits.upper_height_in, heavy_on_light=True)
    split_extra: tuple[str, ...] = ()
    if compact_violations:
        candidate, candidate_notes, candidate_complete = _assemble(
            pieces,
            limits,
            limits.max_height_in,
            lighter_tops=True,
            slice_full=True,
            separate_skus=True,
        )
        candidate_violations = _collect_violations(
            candidate, limits, limits.max_height_in, heavy_on_light=True
        )
        # An incomplete candidate dropped a can stack. Fewer violations on what
        # remains is not a reason to quote that partial shipment.
        if not candidate_complete:
            split = compact
            split_notes = (
                "split not applied; a can stack does not fit, so the shipment is not rated in part",
            )
        elif len(candidate_violations) < len(compact_violations):
            split = candidate
            split_notes = ("split reduced constraint violations",)
            split_extra = tuple(candidate_notes)
        else:
            split = compact
            split_notes = ("split not applied; it did not reduce constraint violations",)
    else:
        split = compact
        split_notes = ("split not applied; compact meets limits",)

    # When split is the compact plan, it is held to the compact limit so the two
    # report the same violations for the same pallets.
    split_is_compact = split is compact
    compact_plan = _finish(
        "compact",
        compact,
        warnings,
        limits,
        limits.upper_height_in,
        accessorials,
        (f"height cap {limits.max_height_in:g} in",),
        upper_band=True,
        heavy_on_light=True,
    )
    if safe_complete:
        safe_plan = _finish(
            "safe",
            safe,
            warnings,
            limits,
            limits.safe_height_in,
            accessorials,
            (_safe_cap_note(limits), "lighter tops", *safe_notes),
        )
    else:
        safe_plan = _finish(
            "safe",
            [],
            warnings,
            limits,
            limits.safe_height_in,
            accessorials,
            (
                _safe_cap_note(limits),
                "lighter tops",
                *safe_notes,
                "plan unavailable; a can stack does not fit this cap, so the shipment is not rated",
            ),
        )
    split_plan = _finish(
        "split",
        split,
        warnings,
        limits,
        limits.upper_height_in if split_is_compact else limits.max_height_in,
        accessorials,
        (*split_notes, *split_extra),
        upper_band=split_is_compact,
        heavy_on_light=True,
    )
    return PlanBundle(
        compact=compact_plan,
        safe=safe_plan,
        split=split_plan,
        stacking_review=_stacking_review(compact_plan, safe_plan, split_plan, limits),
    )


def _rigidity_warnings(lines: Sequence[OrderLine]) -> list[str]:
    found: list[str] = []
    for line in lines:
        if line.quantity and line.quantity > 0:
            note = rigidity_problem(line.sku)
            if note:
                found.append(note)
    return found


def _stacking_review(compact: PalletPlan, safe: PalletPlan, split: PalletPlan, limits: Limits) -> StackingReview:
    """Ask for a decision whenever the compact plan has anything to check about stacking."""

    issues = stacking_issues(compact.pallets, limits)
    if not issues:
        return StackingReview()

    def option(plan, label, recommended=False):
        return StackingOption(
            plan=plan.name,
            label=label,
            pallets=len(plan.pallets),
            weight_lb=round(sum(pallet.weight_lb for pallet in plan.pallets), 6),
            violations=len(plan.violations),
            recommended=recommended,
        )

    options = [option(compact, "keep the order together as planned")]
    recommended = "compact"
    # An unavailable safe plan has no handoff. Offering it would rate only the
    # goods that happened to fit.
    if safe.handoff:
        options.append(
            option(safe, f"split so lighter items ride on top, stacked to {limits.safe_height_in:g} in", True)
        )
        recommended = "safe"
    if split.handoff and split.pallets != compact.pallets and split.pallets != safe.pallets:
        options.append(option(split, "separate SKUs onto their own pallets"))
    return StackingReview(issues=issues, options=tuple(options), recommended=recommended)


def input_errors(
    lines: Sequence[OrderLine],
    limits: Limits | None = None,
    footprint_hint: object | None = None,
) -> list[str]:
    """Reasons an order cannot be planned even though every SKU has its data.

    An order with no lines, a negative or missing quantity, no whole case to
    ship, or a ``cases_per_layer`` that cannot physically fit is rejected. An
    empty plan would otherwise read as nothing to quote. Stray units that fill
    no case still ship, repacked into a box.
    """

    if not lines:
        return ["order has no lines"]
    errors: list[str] = []
    for line in lines:
        if line.sku.pallet_share and not (
            (line.sku.cases_per_pallet or 0) > 0 and line.sku.height_in > SHARE_DECK_HEIGHT_IN
        ):
            errors.append(f"{line.sku.sku}: needs a count per full pallet and a full pallet height")
        if line.quantity is None:
            errors.append(f"{line.sku.sku}: quantity is missing")
        elif line.quantity < 0:
            errors.append(f"{line.sku.sku}: quantity {line.quantity} is negative")
    if errors:
        return errors
    if not any(demand.case_count > 0 or demand.leftover_units > 0 for demand in lines_to_cases(lines)):
        return ["order has nothing to ship; every line quantity is zero"]
    return layer_count_errors(lines, limits, footprint_hint)


def missing_data(lines: Sequence[OrderLine]) -> list[str]:
    """SKUs that lack a positive weight or a positive dimension."""

    found: list[str] = []
    seen: set[str] = set()
    for line in lines:
        sku = line.sku
        problems: list[str] = []
        if sku.weight_lb is None or sku.weight_lb <= 0:
            problems.append("weight")
        if sku.length_in is None or sku.length_in <= 0:
            problems.append("length")
        if sku.width_in is None or sku.width_in <= 0:
            problems.append("width")
        if sku.height_in is None or sku.height_in <= 0:
            problems.append("height")
        if not problems:
            continue
        label = f"{sku.sku}: missing {', '.join(problems)}"
        if label not in seen:
            seen.add(label)
            found.append(label)
    return found


def _drop_dunnage(lines: Sequence[OrderLine]) -> tuple[list[OrderLine], list[str]]:
    """FRAME, PALLET, and SLIP are already inside the published can pallet."""

    kept: list[OrderLine] = []
    notes: list[str] = []
    seen: set[str] = set()
    for line in lines:
        if not is_dunnage_sku(line.sku.sku):
            kept.append(line)
            continue
        if line.sku.sku not in seen:
            seen.add(line.sku.sku)
            notes.append(
                f"{line.sku.sku} ignored; FRAME, PALLET, and SLIP weight is already in the can pallet"
            )
    return kept, notes


def _loose_can_ends(piece: Piece) -> bool:
    """A remainder of ends, not a full pallet, can sit on a pallet of cans.

    Ends whose own footprint is 56x44 stay in the normal can-pallet path.
    """

    if piece.kind == "full_pallet" or not is_can_ends(piece.sku.sku):
        return False
    return footprint_type(piece.pallet_length_in, piece.pallet_width_in) != "can"


def _assemble(pieces, limits, height_cap, *, lighter_tops, slice_full, separate_skus=False):
    """Pallets, notes, and whether every full stack fit.

    A full can stack that cannot fit makes the plan incomplete. The caller
    must not rate the other goods without it.
    """

    ends = [piece for piece in pieces if _loose_can_ends(piece)]
    pieces = [piece for piece in pieces if not _loose_can_ends(piece)]
    pallets: list[Pallet] = []
    notes: list[str] = []
    mixed: list[Piece] = []
    complete = True
    for piece in pieces:
        if piece.kind == "share" and piece.height_in + SHARE_DECK_HEIGHT_IN > height_cap:
            # Too tall to mix under this plan's cap: it rides on its own pallet, as a full one does.
            pallets.append(_pallet_from_full(piece, limits, intact=False))
        elif piece.kind == "full_pallet":
            emitted, note = _emit_full(piece, height_cap, limits, slice_full)
            if note and not emitted:
                complete = False
                notes.append(note)
                continue
            pallets.extend(emitted)
            if note:
                notes.append(note)
        else:
            mixed.append(piece)
    # Leftover can layers are not full pallets yet. Pack them first so a sleeve
    # can sit on that partial can pallet, then pack anything still loose with
    # the other goods. A sleeve that fits on the cans does not start its own pallet.
    can_loose = [piece for piece in mixed if _partial_can_piece(piece)]
    other = [piece for piece in mixed if not _partial_can_piece(piece)]
    pallets.extend(_pack_groups(can_loose, limits, height_cap, lighter_tops, separate_skus))
    if not separate_skus:
        # Heavier goods go on the cans first, so the light sleeves end up on top.
        other = _stack_on_cans(pallets, other, height_cap, limits, lighter_tops)
    unplaced = _stack_can_ends(pallets, ends, height_cap, limits, lighter_tops)
    other.extend(unplaced)
    if separate_skus:
        by_sku: dict[str, list[Piece]] = {}
        for piece in other:
            by_sku.setdefault(piece.sku.sku, []).append(piece)
        groups = list(by_sku.values())
    elif other:
        groups = [other]
    else:
        groups = []
    for group in groups:
        pallets.extend(
            pack_pieces(group, height_cap=height_cap, limits=limits, lighter_tops=lighter_tops)
        )
    return pallets, notes, complete


def _partial_can_piece(piece: Piece) -> bool:
    """A leftover layer or case on the 56x44 half-pallet footprint."""

    return (
        piece.handling_unit == "half_pallet"
        and footprint_type(piece.pallet_length_in, piece.pallet_width_in) == "can"
    )


def _pack_groups(pieces, limits, height_cap, lighter_tops: bool, separate_skus: bool) -> list[Pallet]:
    if not pieces:
        return []
    if separate_skus:
        by_sku: dict[str, list[Piece]] = {}
        for piece in pieces:
            by_sku.setdefault(piece.sku.sku, []).append(piece)
        groups = list(by_sku.values())
    else:
        groups = [pieces]
    packed: list[Pallet] = []
    for group in groups:
        packed.extend(
            pack_pieces(group, height_cap=height_cap, limits=limits, lighter_tops=lighter_tops)
        )
    return packed


def _stack_can_ends(pallets, ends, height_cap, limits, lighter_tops: bool):
    """Put can-end sleeves on a can pallet when the sleeve fits on top.

    The can pallet already includes its 5.5 in. The sleeve does not add another.
    """

    unplaced = []
    for piece in ends:
        placed = False
        for index, pallet in enumerate(pallets):
            updated = _end_on_half_can(pallet, piece, height_cap, limits, lighter_tops)
            if updated is None:
                continue
            pallets[index] = updated
            placed = True
            break
        if not placed:
            unplaced.append(piece)
    return unplaced


def _safe_cap_note(limits: Limits) -> str:
    return f"height cap {limits.safe_height_in:g} in ({limits.upper_height_in:g} in on can pallets)"


def _stack_on_cans(pallets, pieces, height_cap, limits, lighter_tops: bool):
    """Fill the tops of can and crowler pallets before anything starts a new pallet.

    Largest pieces go first. Returns what did not fit.
    """

    order = sorted(
        pieces, key=lambda p: (-p.length_in * p.width_in * p.height_in, -p.weight_lb, p.sku.sku, p.kind)
    )
    unplaced, full = [], set()
    for piece in order:
        shape = (piece.sku.sku, piece.kind, piece.length_in, piece.width_in, piece.height_in, piece.weight_lb)
        for index, pallet in enumerate(pallets):
            if (index, shape) in full:
                continue
            updated = _end_on_half_can(pallet, piece, height_cap, limits, True)  # lighter on top first
            if updated is None:
                updated = _end_on_half_can(pallet, piece, height_cap, limits, lighter_tops)
            if updated is None:
                full.add((index, shape))
                continue
            pallets[index] = updated
            break
        else:
            unplaced.append(piece)
    return unplaced


def _end_on_half_can(pallet: Pallet, piece: Piece, height_cap: float, limits: Limits, lighter_tops: bool):
    if pallet.pallet_type != "can":
        return None
    tare = limits.pallet_tare_lb if limits.pallet_tare_lb > 0 else 0.0
    deck = limits.deck_height_in if limits.deck_height_in > 0 else 0.0
    extra = can_quote_extra_height_in(pallet.length_in, pallet.width_in)
    cap = max(height_cap, limits.upper_height_in)
    product_cap = max(0.0, cap - deck - extra)
    if pallet.weight_lb + piece.weight_lb > limits.max_weight_lb + 1e-6:
        return None
    faces = sorted(_orientations(piece), key=lambda face: face[2])  # lowest first
    for length, width, height in faces:
        spot = _supported_spot(
            pallet, piece, length, width, height, product_cap, limits, lighter_tops,
        )
        if spot is None:
            continue
        x, y, z = spot
        item = PlacedItem(
            sku=piece.sku.sku,
            x_in=x,
            y_in=y,
            z_in=z,
            length_in=length,
            width_in=width,
            height_in=height,
            weight_lb=piece.weight_lb,
            upright_only=resolve_orientation(piece.sku) == "fixed",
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
            orientation=resolve_orientation(piece.sku),
            units=piece.units,
            share_height_in=float(piece.sku.height_in) if piece.sku.pallet_share else 0.0,
        )
        items = pallet.items + (item,)
        goods = max(placed.z_in + placed.height_in for placed in items)
        rated = goods + deck + extra
        weight = round(sum(placed.weight_lb for placed in items) + tare, 6)
        return replace(
            pallet,
            items=items,
            height_in=rated,
            weight_lb=weight,
            freight_class=pallet_freight_class(weight, pallet.length_in, pallet.width_in, rated, items),
            full_single_sku=False,
        )
    return None


def _supported_spot(pallet, piece, length, width, height, product_cap, limits, lighter_tops):
    """The first spot whose base is inside the pallet and meets ``support_ratio``.

    A spot that only partly overlaps the case under it is skipped. The search
    keeps going until one is fully supported, or none is.
    """

    levels = {0.0}
    for item in pallet.items:
        levels.add(round(item.z_in + item.height_in, 4))
    for z in sorted(levels):
        if z + height > product_cap + 1e-6:
            continue
        occupants = [
            item for item in pallet.items
            if item.z_in < z + height - 1e-6 and item.z_in + item.height_in > z + 1e-6
        ]
        y = 0.0
        while y + width <= pallet.width_in + 1e-6:
            x = 0.0
            while x + length <= pallet.length_in + 1e-6:
                blocked = any(_item_overlaps(x, y, z, length, width, height, item) for item in occupants)
                if not blocked and _end_may_sit(
                    pallet, piece, x, y, z, length, width, limits, lighter_tops,
                ):
                    return x, y, z
                x += 1.0
            y += 1.0
    return None


def _item_overlaps(x, y, z, length, width, height, item: PlacedItem) -> bool:
    return not (
        x + length <= item.x_in + 1e-6
        or item.x_in + item.length_in <= x + 1e-6
        or y + width <= item.y_in + 1e-6
        or item.y_in + item.width_in <= y + 1e-6
        or z + height <= item.z_in + 1e-6
        or item.z_in + item.height_in <= z + 1e-6
    )


def _end_may_sit(pallet, piece, x, y, z, length, width, limits: Limits, lighter_tops: bool) -> bool:
    if x < -1e-6 or y < -1e-6 or x + length > pallet.length_in + 1e-6 or y + width > pallet.width_in + 1e-6:
        return False
    if z <= 1e-6:
        return True
    supporters = [
        item for item in pallet.items
        if abs(item.z_in + item.height_in - z) <= 1e-4
        and item.x_in < x + length - 1e-6
        and item.x_in + item.length_in > x + 1e-6
        and item.y_in < y + width - 1e-6
        and item.y_in + item.width_in > y + 1e-6
    ]
    if not supporters or any(not item.stackable for item in supporters):
        return False
    if any(item.fragile and piece.weight_lb > item.weight_lb + 1e-6 for item in supporters):
        return False
    if lighter_tops and any(piece.weight_lb > item.weight_lb + 1e-6 for item in supporters):
        return False
    covers = [
        (item.x_in, item.y_in, item.x_in + item.length_in, item.y_in + item.width_in)
        for item in supporters
    ]
    return covered_fraction(x, y, length, width, covers) + 1e-6 >= limits.support_ratio


def _emit_full(piece: Piece, height_cap: float, limits: Limits, slice_full: bool):
    if not slice_full or piece.sku.pallet_share:
        return [_pallet_from_full(piece, limits)], None
    sliced = _slice_full(piece, height_cap, limits)
    if sliced:
        return sliced, None
    deck = limits.deck_height_in if limits.deck_height_in > 0 else 0.0
    rated = piece.height_in + deck + can_quote_extra_height_in(piece.length_in, piece.width_in)
    return [], f"{piece.sku.sku}: {rated:g} in does not fit within the {height_cap:g} in cap"


def _slice_full(piece: Piece, height_cap: float, limits: Limits) -> list[Pallet]:
    tare = limits.pallet_tare_lb if limits.pallet_tare_lb > 0 else 0.0
    deck = limits.deck_height_in if limits.deck_height_in > 0 else 0.0
    # The quote adds 5.5 in after the product is placed. Hold that back on a
    # can pallet so the billed height stays inside this cap. Deck and tare
    # stay whatever the limits say (0 by default). A standard pallet reserves none.
    extra = can_quote_extra_height_in(piece.length_in, piece.width_in)
    # A half pallet on the can footprint is not sliced for the 64 in safe cap.
    # It is still held to the existing upper end, so a taller stack can split.
    cap = height_cap
    if extra > 0 and (piece.handling_unit == "half_pallet" or is_can_pallet(piece.sku)):
        cap = max(height_cap, limits.upper_height_in)
    product_cap = max(0.0, cap - deck - extra)
    goods_cap = limits.max_weight_lb - tare
    per_layer = max(1, piece.cases_per_layer)
    case_height = piece.case_height_in
    case_weight = piece.weight_lb / piece.case_count if piece.case_count else piece.weight_lb
    # One case already taller than the room left for product cannot be sliced
    # down. Dropping only that stack would leave the other goods quotable, so
    # the caller marks the whole plan unavailable.
    if extra > 0 and case_height > product_cap + 1e-6:
        return []
    if case_height <= product_cap:
        by_height = max(1, int(product_cap // case_height)) * per_layer
    else:
        by_height = 1
    if case_weight <= goods_cap:
        by_weight = max(1, int(goods_cap // case_weight)) if case_weight > 0 else piece.case_count
    else:
        by_weight = 1
    chunk = max(1, min(piece.case_count, by_height, by_weight))
    if chunk >= piece.case_count:
        return [_pallet_from_full(piece, limits)]
    pallets: list[Pallet] = []
    remaining = piece.case_count
    while remaining > 0:
        take = min(chunk, remaining)
        layers = math.ceil(take / per_layer)
        sliced = replace(
            piece,
            case_count=take,
            height_in=layers * case_height,
            weight_lb=round(take * case_weight, 6),
        )
        pallets.append(_pallet_from_full(sliced, limits, intact=False))
        remaining -= take
    return pallets


def _pallet_from_full(piece: Piece, limits: Limits, intact: bool = True) -> Pallet:
    per_pallet = piece.sku.cases_per_pallet or 0
    orientation = resolve_orientation(piece.sku)
    tare = limits.pallet_tare_lb if limits.pallet_tare_lb > 0 else 0.0
    deck = limits.deck_height_in if limits.deck_height_in > 0 else 0.0
    extra = can_quote_extra_height_in(piece.length_in, piece.width_in)
    if piece.sku.pallet_share:
        extra = max(extra, SHARE_DECK_HEIGHT_IN - deck)
    rated_height = piece.height_in + deck + extra
    rated_weight = round(piece.weight_lb + tare, 6)
    item = PlacedItem(
        sku=piece.sku.sku,
        x_in=0.0,
        y_in=0.0,
        z_in=0.0,
        length_in=piece.length_in,
        width_in=piece.width_in,
        height_in=piece.height_in,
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
        layers=piece.layers,
        share_height_in=float(piece.sku.height_in) if piece.sku.pallet_share else 0.0,
    )
    return Pallet(
        length_in=piece.length_in,
        width_in=piece.width_in,
        height_in=rated_height,
        weight_lb=rated_weight,
        freight_class=pallet_freight_class(
            rated_weight, piece.length_in, piece.width_in, rated_height, (item,)
        ),
        handling_unit=piece.handling_unit,
        items=(item,),
        full_single_sku=intact and piece.case_count == per_pallet and per_pallet > 0,
    )


def _finish(
    name,
    pallets,
    warnings,
    limits,
    height_limit,
    accessorials,
    extra,
    upper_band=False,
    heavy_on_light=False,
) -> PalletPlan:
    notes = list(warnings)
    notes.extend(extra)
    if limits.pallet_tare_lb > 0:
        notes.append(f"pallet tare {limits.pallet_tare_lb:g} lb")
    elif limits.pallet_tare_lb < 0:
        notes.append("pallet tare ignored; value was below 0")
    if limits.deck_height_in > 0:
        notes.append(f"deck height {limits.deck_height_in:g} in")
    elif limits.deck_height_in < 0:
        notes.append("deck height ignored; value was below 0")
    if any(pallet.pallet_type == "can" for pallet in pallets):
        notes.append(
            f"can pallet height includes an extra {CAN_QUOTE_EXTRA_HEIGHT_IN:g} in for the LTL quote"
        )
    if upper_band and any(
        pallet.height_in > limits.max_height_in + 1e-6 and not _share_only(pallet) for pallet in pallets
    ):
        notes.append(
            f"stack height above {limits.max_height_in:g} in uses the {limits.upper_height_in:g} in upper end"
        )
    for pallet in pallets:
        notes.extend(pallet.warnings)
    violations = _collect_violations(pallets, limits, height_limit, heavy_on_light=heavy_on_light)
    return PalletPlan(
        name=name,
        pallets=tuple(pallets),
        warnings=tuple(_unique(notes)),
        handoff=_handoff(pallets, accessorials),
        violations=tuple(violations),
    )


def _collect_violations(pallets, limits, height_limit, *, heavy_on_light=False) -> list[str]:
    found: list[str] = []
    for index, pallet in enumerate(pallets, start=1):
        limit = height_limit
        if pallet.pallet_type == "can":
            limit = max(height_limit, limits.upper_height_in)
        if _share_only(pallet):
            # A full pallet of nested trays or flat boxes ships at its own height.
            limit = max(limit, *(item.share_height_in for item in pallet.items))
        for message in validate_pallet(
            pallet, limits, height_limit=limit, heavy_on_light=heavy_on_light
        ):
            found.append(f"pallet {index}: {message}")
    return found


def _share_only(pallet: Pallet) -> bool:
    return bool(pallet.items) and all(item.share_height_in for item in pallet.items)


def _handoff(pallets: Sequence[Pallet], accessorials: tuple[str, ...]) -> tuple[HandoffRecord, ...]:
    if not pallets:
        return ()
    if any(pallet.weight_lb is None or pallet.weight_lb == 0 or pallet.freight_class is None for pallet in pallets):
        return ()
    return tuple(
        HandoffRecord(
            length_in=pallet.length_in,
            width_in=pallet.width_in,
            height_in=pallet.height_in,
            weight_lb=pallet.weight_lb,
            freight_class=pallet.freight_class,
            handling_unit=pallet.handling_unit,
            accessorials=accessorials,
        )
        for pallet in pallets
    )


def _empty(name: str, warnings: tuple[str, ...]) -> PalletPlan:
    return PalletPlan(name=name, pallets=(), warnings=warnings, handoff=(), violations=())


def _unique(items) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered
