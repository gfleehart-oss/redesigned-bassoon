"""Parse quote-sheet rows. Unreadable dimension strings are not guessed."""

from __future__ import annotations

import csv
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

# A pallet axis above this is not a size from the sheet (for example 481).
_MAX_IN = 120.0
_AXIS = re.compile(r"\s*[xX×]\s*")


@dataclass(frozen=True, slots=True)
class DimensionGroup:
    """One handling-unit size inside a dimension string.

    ``pallet_count`` is None when that group was written without a count.
    The count is not filled in.
    """

    length_in: float
    width_in: float
    height_in: float
    pallet_count: int | None


@dataclass(frozen=True, slots=True)
class HistoryRow:
    raw_dimensions: str
    length_in: float | None
    width_in: float | None
    height_in: float | None
    pallet_count: int | None
    weight_lb: float | None
    freight_class: str | None
    parsed: bool
    groups: tuple[DimensionGroup, ...] = ()


@dataclass(frozen=True, slots=True)
class ParseResult:
    rows: tuple[HistoryRow, ...]
    cleanup: tuple[str, ...]


def parse_dimension_groups(value: str | None) -> tuple[DimensionGroup, ...] | None:
    """Parse one cell into one or more groups.

    ``LxWxHxN`` and ``LxWxH`` (count left as None) are one group. Commas
    separate groups. ``HxN`` reuses the previous length and width, as in
    ``72x2``. A non-integer count, an empty piece, or an axis above 120 in
    returns None.
    """

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    parts = [part.strip() for part in text.split(",")]
    if any(not part for part in parts):
        return None
    groups: list[DimensionGroup] = []
    footprint: tuple[float, float] | None = None
    for part in parts:
        tokens = _AXIS.split(part)
        if any(not token for token in tokens):
            return None
        parsed = _group(tokens, footprint)
        if parsed is None:
            return None
        group, footprint = parsed
        groups.append(group)
    return tuple(groups)


def parse_dimension_string(value: str | None) -> tuple[float, float, float, int | None] | None:
    """Parse the first group of a dimension string.

    The fourth value is the count, or None when the group has no count.
    """

    groups = parse_dimension_groups(value)
    if not groups:
        return None
    first = groups[0]
    return first.length_in, first.width_in, first.height_in, first.pallet_count


def parse_weight(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip().lower().replace(",", "").replace("lb", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_row(record: Mapping[str, object]) -> HistoryRow:
    raw = _field(record, "dimensions", "dimension", "dims", "pallet_dimensions") or ""
    groups = parse_dimension_groups(str(raw) if raw is not None else "")
    weight = parse_weight(_field(record, "weight", "weight_lb", "wgt"))
    freight = _field(record, "class", "freight_class", "nmfc")
    freight_class = str(freight).strip() if freight not in (None, "") else None
    raw_text = "" if raw is None else str(raw).strip()
    if not groups:
        return HistoryRow(
            raw_dimensions=raw_text,
            length_in=None,
            width_in=None,
            height_in=None,
            pallet_count=None,
            weight_lb=weight,
            freight_class=freight_class,
            parsed=False,
        )
    first = groups[0]
    return HistoryRow(
        raw_dimensions=raw_text,
        length_in=first.length_in,
        width_in=first.width_in,
        height_in=first.height_in,
        pallet_count=first.pallet_count,
        weight_lb=weight,
        freight_class=freight_class,
        parsed=True,
        groups=groups,
    )


def parse_records(records: Sequence[Mapping[str, object]]) -> ParseResult:
    rows = tuple(parse_row(record) for record in records)
    cleanup = tuple(row.raw_dimensions for row in rows if not row.parsed)
    return ParseResult(rows=rows, cleanup=cleanup)


def parse_sheet(path: str | Path) -> ParseResult:
    """Read a CSV export. There is no production sheet in this repo."""

    with Path(path).open(newline="") as handle:
        return parse_records(list(csv.DictReader(handle)))


def _group(
    tokens: list[str],
    footprint: tuple[float, float] | None,
) -> tuple[DimensionGroup, tuple[float, float]] | None:
    if len(tokens) == 4:
        length, width, height = _axis(tokens[0]), _axis(tokens[1]), _axis(tokens[2])
        count = _count(tokens[3])
        if length is None or width is None or height is None or count is None:
            return None
    elif len(tokens) == 3:
        length, width, height = _axis(tokens[0]), _axis(tokens[1]), _axis(tokens[2])
        count = None
        if length is None or width is None or height is None:
            return None
    elif len(tokens) == 2 and footprint is not None:
        length, width = footprint
        height = _axis(tokens[0])
        count = _count(tokens[1])
        if height is None or count is None:
            return None
    else:
        return None
    return DimensionGroup(length, width, height, count), (length, width)


def _axis(token: str) -> float | None:
    try:
        value = float(token)
    except ValueError:
        return None
    if value <= 0 or value > _MAX_IN:
        return None
    return value


def _count(token: str) -> int | None:
    if not token.isdigit():
        return None
    value = int(token)
    if value <= 0:
        return None
    return value


def _field(record: Mapping[str, object], *names: str) -> object | None:
    folded = {str(key).strip().lower(): value for key, value in record.items() if key is not None}
    for name in names:
        if name in folded:
            return folded[name]
    return None
