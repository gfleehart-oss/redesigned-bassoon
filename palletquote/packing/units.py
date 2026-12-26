"""Expand order lines into cases and read cases-per-pallet from names."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from palletquote.models import OrderLine, Sku

# 112c/p, 99c/p, and 2400/p. The optional "c" is the case marker.
_CASES_PER_PALLET = re.compile(r"(\d+)\s*c?\s*/\s*p\b", re.IGNORECASE)
# Slack writes half pallets as "16 oz (2HP)" or "2 HP".
_HALF_PALLET = re.compile(r"(\d+)\s*hp\b", re.IGNORECASE)
_HALF_PALLET_WORD = re.compile(r"\bhalf\s+pallet\b", re.IGNORECASE)
# FRAME, PALLET, and SLIP are already in the published can-pallet weight.
_DUNNAGE = {"FRAME", "PALLET", "SLIP"}
# Can ends ship as sleeves. The printed unit count is sleeves times this number:
# 624 on the Ardagh 202 ends, 384 on the 300 crowler ends. The web kit is one
# crowler sleeve that is ordered as one unit, so its count is 1. The other web
# kits and the Shopify sleeve are ordered the same way.
CAN_ENDS_PER_SLEEVE = {
    "CN23SV-202LOE": 624,
    "CN24SV-300LOE": 384,
    "CN24SV-300LOE-WEBKIT OF 384": 1,
    "CN23SV-202LOE-NI": 624,
    "CN23BK-202LOE": 624,
    "CN23SV-202LOE-SHOP": 1,
    "CN23SV-202LOE-WEBKIT OF 624": 1,
    "CN27BK-202LOE500-BPANI": 500,
    "CN27GD-202LOE500-BPANI": 500,
    "CN27GD-202LOE480-BPANI": 480,
    "CN27BK-202LOE480-BPANI": 480,
    "CN27GD-202LOE480-BPANI-WEBKIT OF 480": 1,
    "CN27SV-202LOE-BPANI": 480,
    "CN22SV-202LOE-BPANI": 580,
}


def is_dunnage_sku(sku: str) -> bool:
    """True for FRAME, PALLET, or SLIP, including CN23-FRAME and the same with a hyphen."""

    parts = re.findall(r"[A-Za-z0-9]+", sku or "")
    return bool(parts) and parts[-1].upper() in _DUNNAGE


def is_can_ends(sku: str) -> bool:
    return (sku or "").strip().upper() in CAN_ENDS_PER_SLEEVE


def ends_per_sleeve(sku: str) -> int | None:
    return CAN_ENDS_PER_SLEEVE.get((sku or "").strip().upper())


def parse_cases_per_pallet(name: str) -> int | None:
    """Return the cases-per-pallet figure written in a product name, if any."""

    if not name:
        return None
    match = _CASES_PER_PALLET.search(name)
    if match is None:
        return None
    value = int(match.group(1))
    if value <= 0:
        return None
    return value


def parse_half_pallet_count(name: str) -> int | None:
    """Return the half-pallet count in a name such as ``(2HP)``.

    ``half pallet`` with no number counts as one. Names that never mention a
    half pallet return None.
    """

    if not name:
        return None
    match = _HALF_PALLET.search(name)
    if match is not None:
        value = int(match.group(1))
        return value if value > 0 else None
    if _HALF_PALLET_WORD.search(name):
        return 1
    return None


@dataclass(frozen=True, slots=True)
class CaseDemand:
    sku: Sku
    case_count: int
    warnings: tuple[str, ...] = ()
    leftover_units: int = 0


def lines_to_cases(lines: Sequence[OrderLine]) -> tuple[CaseDemand, ...]:
    """Convert each line's quantity into a whole-case count.

    ``quantity`` is in sellable units. ``units_per_case`` defaults to 1, so a
    line that is already in cases passes through. A published 16oz can row
    stores 3112 in ``units_per_case``, so a can count divides into pallets of
    that many cans. Units that do not fill a case are carried in
    ``leftover_units``. A can pallet leaves that remainder flagged and unpacked;
    every other SKU is repacked into a box later. A cases-per-pallet figure
    missing from the SKU is taken from the product name.
    """

    demands: list[CaseDemand] = []
    for line in lines:
        warnings: list[str] = []
        sku = line.sku
        if sku.cases_per_pallet is None:
            parsed = parse_cases_per_pallet(sku.name)
            if parsed is not None:
                sku = replace(sku, cases_per_pallet=parsed)
                warnings.append(f"{sku.sku}: cases_per_pallet parsed from name: {parsed}")
        if sku.handling_unit == "pallet":
            half = parse_half_pallet_count(sku.name)
            if half is not None:
                sku = replace(sku, handling_unit="half_pallet")
                warnings.append(f"{sku.sku}: half pallet count parsed from name: {half}")
        units = sku.units_per_case if sku.units_per_case and sku.units_per_case > 0 else 1
        quantity = line.quantity if line.quantity and line.quantity > 0 else 0
        demands.append(
            CaseDemand(
                sku=sku,
                case_count=quantity // units,
                warnings=tuple(warnings),
                leftover_units=quantity % units,
            )
        )
    return tuple(demands)
