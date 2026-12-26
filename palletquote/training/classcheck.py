"""Score sheet freight class against density, with tare and deck as hypotheses.

The real quote history is not in this repo. Point ``parse_sheet`` at
``quote_history_sanitized.csv`` and pass the result here. Each compared row
uses shipment weight divided by pallet count.

* billed: the sheet cube and the per-pallet weight, unchanged
* tare: that weight plus ``tare_lb`` (the sheet weight left the pallet out)
* deck: sheet height minus ``deck_in`` (the sheet height includes the deck)
* both: tare added and deck removed
"""

from __future__ import annotations

from dataclasses import dataclass

from palletquote.packing.classify import suggest_class
from palletquote.training.history import ParseResult


@dataclass(frozen=True, slots=True)
class ClassScore:
    compared: int
    billed_matches: int
    tare_matches: int
    deck_matches: int
    tare_and_deck_matches: int


def score_sheet_classes(
    parsed: ParseResult,
    *,
    tare_lb: float = 0.0,
    deck_in: float = 0.0,
) -> ClassScore:
    """Count how many parsed rows match the sheet class under each reading."""

    billed = tare = deck = both = compared = 0
    for row in parsed.rows:
        if not row.parsed or row.weight_lb is None or not row.pallet_count or not row.freight_class:
            continue
        if row.length_in is None or row.width_in is None or row.height_in is None:
            continue
        per_pallet = row.weight_lb / row.pallet_count
        sheet = str(row.freight_class).strip()
        compared += 1
        if suggest_class(per_pallet, row.length_in, row.width_in, row.height_in) == sheet:
            billed += 1
        if suggest_class(per_pallet + tare_lb, row.length_in, row.width_in, row.height_in) == sheet:
            tare += 1
        goods_height = row.height_in - deck_in
        if suggest_class(per_pallet, row.length_in, row.width_in, goods_height) == sheet:
            deck += 1
        if suggest_class(per_pallet + tare_lb, row.length_in, row.width_in, goods_height) == sheet:
            both += 1
    return ClassScore(
        compared=compared,
        billed_matches=billed,
        tare_matches=tare,
        deck_matches=deck,
        tare_and_deck_matches=both,
    )
