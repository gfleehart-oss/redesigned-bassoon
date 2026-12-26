"""Compare a parsed quote sheet with planned pallets.

Match rates cover pallet count, dimensions, and weight. Rows whose dimension
string did not parse stay on the cleanup list and are left out of the rates.
A parsed row with no pallet count is left out of the count rate and is not
scored as a count miss.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from palletquote.training.history import ParseResult


@dataclass(frozen=True, slots=True)
class PlannedShipment:
    """One planned shipment lined up with one parsed history row.

    ``weight_lb`` is the shipment total, the same figure the sheet stores,
    not the weight of a single pallet.
    """

    pallet_count: int
    length_in: float
    width_in: float
    height_in: float
    weight_lb: float


@dataclass(frozen=True, slots=True)
class BacktestReport:
    parsed_rows: int
    cleanup: tuple[str, ...]
    count_match_rate: float
    dimension_match_rate: float
    weight_match_rate: float
    rows_without_count: int


def backtest(
    parsed: ParseResult,
    planned: Sequence[PlannedShipment],
    *,
    weight_tolerance_pct: float = 10.0,
    dimension_tolerance_in: float = 2.0,
) -> BacktestReport:
    """Score parsable rows against a same-length sequence of planned shipments.

    Weight may differ by ``weight_tolerance_pct`` percent of the sheet total.
    Each axis may differ by ``dimension_tolerance_in``.
    """

    rows = [row for row in parsed.rows if row.parsed]
    if len(planned) != len(rows):
        raise ValueError(
            f"planned shipments ({len(planned)}) must align with parsable rows ({len(rows)})"
        )
    without_count = sum(1 for row in rows if row.pallet_count is None)
    if not rows:
        return BacktestReport(0, parsed.cleanup, 0.0, 0.0, 0.0, 0)

    count_hits = 0
    countable = 0
    dimension_hits = 0
    weight_hits = 0
    for row, plan in zip(rows, planned):
        if row.pallet_count is not None:
            countable += 1
            if row.pallet_count == plan.pallet_count:
                count_hits += 1
        if (
            _close(row.length_in, plan.length_in, dimension_tolerance_in)
            and _close(row.width_in, plan.width_in, dimension_tolerance_in)
            and _close(row.height_in, plan.height_in, dimension_tolerance_in)
        ):
            dimension_hits += 1
        if _weight_close(row.weight_lb, plan.weight_lb, weight_tolerance_pct):
            weight_hits += 1
    total = len(rows)
    return BacktestReport(
        parsed_rows=total,
        cleanup=parsed.cleanup,
        count_match_rate=count_hits / countable if countable else 0.0,
        dimension_match_rate=dimension_hits / total,
        weight_match_rate=weight_hits / total,
        rows_without_count=without_count,
    )


def _weight_close(sheet: float | None, planned: float, tolerance_pct: float) -> bool:
    if sheet is None:
        return False
    return abs(sheet - planned) <= abs(sheet) * (tolerance_pct / 100.0)


def _close(left: float | None, right: float, tolerance: float) -> bool:
    if left is None:
        return False
    return abs(left - right) <= tolerance
