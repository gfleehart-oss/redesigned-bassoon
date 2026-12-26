"""Pulp shipper sets: one order code that ships as its box plus its inserts.

Inserts per box follow the website grid (Greg 2026-12-14). The single-bottle insert
folds to make one shipper. There is no 1 bottle set here: no box SKU is on file for it.
"""

from __future__ import annotations

_SINGLE, _TRIPLE, _TEXAS = "INSERT-PULP-1SVP-1", "INSERT-PULP-3SHP-3", "INSERT-PULP-3SHP-TX"
_BOXES = {
    2: "BOX-2SHP-1", 3: "BOX-3SHP-3", 4: "BOX-4SHP-1",
    6: "BOX-6SHP-3", 9: "BOX-9SHP-3", 12: "BOX-12SHP-3",
}
_INSERTS = {2: (_SINGLE, 2), 3: (_TRIPLE, 2), 4: (_SINGLE, 4), 6: (_TRIPLE, 3), 9: (_TRIPLE, 4), 12: (_TRIPLE, 5)}

SETS: dict[str, tuple[tuple[str, int], ...]] = {
    f"SET-{bottles}SHP+PULP": ((_BOXES[bottles], 1), _INSERTS[bottles]) for bottles in _BOXES
}
SETS.update({
    f"SET-{bottles}SHP+PULP-TX": ((_BOXES[bottles], 1), (_TEXAS, _INSERTS[bottles][1]))
    for bottles in (3, 6, 9, 12)
})


def parts(code: str) -> tuple[tuple[str, int], ...] | None:
    """``((sku, pieces per set), ...)`` for a set code, or ``None``."""

    return SETS.get((code or "").strip().upper())
