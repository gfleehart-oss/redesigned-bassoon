"""NMFC density class from the prototype table.

The table and ``density_pcf`` follow the uploaded prototype. Do not reorder
the rows: ``suggest_class`` returns the first minimum the density meets.
"""

from __future__ import annotations

VALID_CLASSES = ["50", "55", "60", "65", "70", "77.5", "85", "92.5", "100", "110", "125", "150", "175", "200", "250", "300", "400", "500"]
_DENSITY_TABLE = [(50, "50"), (35, "55"), (30, "60"), (22.5, "65"), (15, "70"), (13.5, "77.5"), (12, "85"), (10.5, "92.5"), (9, "100"), (8, "110"), (7, "125"), (6, "150"), (5, "175"), (4, "200"), (3, "250"), (2, "300"), (1, "400"), (0, "500")]


def density_pcf(weight, l, w, h, quantity=1):
    cubic_feet = (l * w * h) / 1728 * max(quantity, 1)
    return 0 if cubic_feet <= 0 else (weight * max(quantity, 1)) / cubic_feet


def suggest_class(weight, l, w, h, quantity=1):
    """Return the NMFC class, or None when weight or any dimension is missing or zero."""

    if weight is None or l is None or w is None or h is None:
        return None
    if weight == 0 or l == 0 or w == 0 or h == 0:
        return None
    density = round(density_pcf(weight, l, w, h, quantity), 4)
    for minimum, label in _DENSITY_TABLE:
        if density >= minimum:
            return label
    return "500"


def freight_class(weight, length, width, height, nmfc_override=None):
    """Class for one handling unit.

    A missing or zero weight or dimension yields no class, even when the SKU
    carries an NMFC override. Otherwise the override replaces the density class.
    """

    suggested = suggest_class(weight, length, width, height)
    if suggested is None:
        return None
    if nmfc_override:
        return str(nmfc_override)
    return suggested
