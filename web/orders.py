"""Order numbers and pasted order lines. The order source is swappable: today a person pastes
the lines; later an Odoo reader can return the same ``OrderData``."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

KINDS = {"SO": "direct sale", "WBS": "website sale"}
_ORDER = re.compile(r"^(SO|WBS)([-_/ ]?)([A-Z0-9][A-Z0-9-]{0,30})$")
_GENERIC_ORDER = re.compile(r"^[A-Z0-9][A-Z0-9 ._/:-]{0,39}$")
_ZIP = re.compile(r"^\d{5}$")


class OrderError(ValueError):
    pass


@dataclass(frozen=True)
class OrderRef:
    number: str  # as the person typed it, upper case, spaces trimmed
    kind: str  # "direct sale" or "website sale"


@dataclass(frozen=True)
class OrderData:
    ref: OrderRef
    lines: tuple[tuple[str, int], ...]  # (sku, quantity in cases); a 12oz line may also carry 10 or 11
    dest_zip: str
    problems: tuple[str, ...] = field(default=())


class OrderSource(Protocol):
    def fetch(self, ref: OrderRef) -> OrderData: ...


def parse_order_number(text: str | None, profile: str = "wbs") -> OrderRef:
    value = " ".join((text or "").upper().split())
    if profile != "wbs":
        if not _GENERIC_ORDER.match(value):
            raise OrderError("Enter an order number, such as PO-1001.")
        return OrderRef(number=value, kind="order")
    match = _ORDER.match(value)
    if not match:
        raise OrderError("Enter an order number that starts with SO (direct sale) or WBS (website sale), such as SO12345.")
    return OrderRef(number=value, kind=KINDS[match.group(1)])


def parse_zip(text: str | None) -> str:
    value = (text or "").strip()
    if "-" in value:  # ZIP+4: the first five digits are what carriers rate on
        value = value.split("-", 1)[0]
    if not _ZIP.match(value):
        raise OrderError("Enter the five-digit ship-to ZIP code.")
    return value


def parse_lines(text: str | None) -> tuple[list[tuple], list[str]]:
    """Read ``SKU quantity`` lines. The last token is the quantity; tab, comma, or spaces separate.

    A 12oz line may name the layer in front of the quantity: ``CAN12 10 2`` is two 10-layer units.
    Returns ``(lines, errors)``. A line is ``(sku, quantity)`` or ``(sku, quantity, layer)``.
    A bad line is reported with its number and never skipped silently.
    """

    lines: list[tuple] = []
    errors: list[str] = []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        row = raw.strip()
        if not row or row.startswith("#"):
            continue
        parsed, problem = _parse_line(row)
        if problem:
            errors.append(f"Line {number}: {problem}")
            continue
        lines.append(parsed)
    if not lines and not errors:
        errors.append("Paste at least one line with a SKU and a quantity.")
    return lines, errors


def _parse_line(row: str) -> tuple[tuple | None, str | None]:
    tokens = row.split()
    if len(tokens) >= 3 and tokens[-1].lower() in {"unit", "units"} and tokens[-2].isdigit():
        sku = " ".join(tokens[:-2]).strip()
        if not sku:
            return None, "expected a SKU and a quantity, such as ABC-123 12."
        return (sku, int(tokens[-2]), "units"), None
    if len(tokens) >= 3 and tokens[-1].lower() in {"pack", "packs", "case", "cases"} and tokens[-2].isdigit():
        return (" ".join(tokens[:-2]).strip(), int(tokens[-2]), "packs"), None
    parts = [p for p in re.split(r"[\t,]+|\s{2,}", row) if p.strip()]
    if len(parts) < 2:
        # A single-spaced "CODE 10 2" may be a 12oz layer. A tab, comma, or wider gap
        # keeps a real SKU whose name ends in 10 or 11, such as "Widget 10\t4".
        tokens = row.split()
        if len(tokens) >= 3 and tokens[-2] in {"10", "11"} and tokens[-1].isdigit():
            return (" ".join(tokens[:-2]), int(tokens[-1]), int(tokens[-2])), None
        parts = row.rsplit(None, 1)
    if len(parts) < 2:
        return None, "expected a SKU and a quantity, such as ABC-123 12."
    sku, qty = parts[0].strip(), parts[-1].strip()
    if len(parts) > 2:
        sku = " ".join(p.strip() for p in parts[:-1])
    if not re.fullmatch(r"\d+", qty):
        return None, f"the quantity {qty!r} must be a whole number of cases."
    return (sku, int(qty)), None


class PastedOrderSource:
    """The order a person typed in."""

    def __init__(self, ref: OrderRef, lines, dest_zip: str):
        self._data = OrderData(ref=ref, lines=tuple(lines), dest_zip=dest_zip)

    def fetch(self, ref: OrderRef) -> OrderData:
        if ref != self._data.ref:
            raise OrderError("That order was not pasted.")
        return self._data
