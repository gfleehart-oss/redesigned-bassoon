"""Read an Odoo order PDF into the fields on the quote form.

The package stays free of PDF code. These files are wkhtmltopdf pages with a
text layer (subset Lato fonts and a ToUnicode map), not scans. No OCR.
"""

from __future__ import annotations

import re
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from palletquote.packing.units import ends_per_sleeve, is_dunnage_sku

_ORDER = re.compile(r"\b(SO|WBS)\s*([0-9]{3,})\b", re.IGNORECASE)
_CODE = re.compile(r"\[([^\[\]]+)\]")
_CITY = re.compile(
    r"^(?P<city>[A-Za-z][A-Za-z .'-]*?)\s+(?P<state>[A-Za-z]{2})\s+(?P<zip>\d{5})(?:-\d{4})?$"
)
_OUR_ZIPS = {"23005", "14527", "08037"}
_OUR_STREET = ("lakeridge", "north avenue", "white horse")
_LABELS = ("shipping address", "delivery address", "invoicing address", "invoice address", "accounting")
_SHIP_LABELS = ("shipping address", "delivery address")


class PdfReadError(ValueError):
    """The file had no text layer, or no SO / WBS number. The form stays as it was."""


@dataclass(frozen=True)
class SkippedLine:
    text: str
    reason: str


@dataclass(frozen=True)
class ParsedOrder:
    order_number: str
    customer_name: str
    street: str
    city: str
    state: str
    zip: str
    lines: tuple[tuple, ...]
    skipped: tuple[SkippedLine, ...]
    warnings: tuple[str, ...]

    def lines_text(self) -> str:
        rows = []
        for line in self.lines:
            if len(line) >= 3 and line[2] == "units":
                rows.append(f"{line[0]} {line[1]} units")
            else:
                rows.append(f"{line[0]} {line[1]}")
        return "\n".join(rows)


def parse_order_pdf(
    data: bytes,
    units_per_case: Mapping[str, int] | Callable[[str], int | None] | None = None,
    ordered_by_unit: Callable[[str], bool] | None = None,
) -> ParsedOrder:
    """Order number, ship-to, and SKU lines. Shipping rows are returned as skipped."""

    rows = _rows(data)
    if not rows:
        raise PdfReadError("That PDF has no text layer, so the form was left as it was.")
    order_number = _order_number(rows)
    if not order_number:
        raise PdfReadError("That PDF has no SO or WBS number, so the form was left as it was.")
    customer, street, city, state, zip_code = _ship_to(rows)
    products, skipped, notes = _products(rows)
    warnings: list[str] = list(notes)
    lines: list[tuple] = []
    for sku, count, unit in products:
        whole = int(round(count))
        if (
            ordered_by_unit is not None and whole > 0 and abs(count - whole) <= 0.001
            and re.search(r"\bunits?\b", unit.lower()) and ordered_by_unit(sku)
        ):
            # The order check applies the minimum, multiple, and partial-pack rules.
            lines.append((sku, whole, "units"))
            continue
        qty, note, measure = _to_cases(sku, count, unit, units_per_case)
        if note:
            warnings.append(note)
        if not qty or qty <= 0:
            if not note:
                warnings.append(f"{sku}: the quantity could not be read.")
            continue
        lines.append((sku, qty, "units") if measure == "units" else (sku, qty))
    if not customer:
        warnings.append("The ship-to company was not found. Enter the customer name.")
    if not zip_code:
        warnings.append("The ship-to ZIP was not found. Enter it before building pallets.")
    return ParsedOrder(
        order_number=order_number,
        customer_name=customer,
        street=street,
        city=city,
        state=state,
        zip=zip_code,
        lines=tuple(lines),
        skipped=tuple(skipped),
        warnings=tuple(warnings),
    )


def _lookup(units_per_case, sku: str) -> int | None:
    if units_per_case is None:
        return None
    if callable(units_per_case):
        value = units_per_case(sku)
    else:
        value = units_per_case.get(sku)
        if value is None:
            value = units_per_case.get(sku.upper())
    if value is None:
        return None
    try:
        count = int(value)
    except (TypeError, ValueError):
        return None
    return count if count > 0 else None


def _to_cases(sku: str, count: float, unit: str, units_per_case) -> tuple[int | None, str, str]:
    """``(quantity, note, "cases" or "units")`` for the quote form.

    The form stores cases, and the planner multiplies that by ``units_per_case``. A remainder
    cannot be stored there: flooring it would drop loose units, and keeping the unit count
    would price those units as cases. The line is left out instead.

    A unit count for a SKU that is not on file stays on the line as units. It becomes cases
    only after that SKU's units per case is saved. Nothing here invents that number.
    """

    whole = int(round(count))
    if abs(count - whole) > 0.001 or whole <= 0:
        return None, f"{sku}: quantity {count:g} is not a whole number, so the line was left out.", "cases"
    lowered = unit.lower()
    if "case of" in lowered:
        return whole, "", "cases"
    if re.search(r"\bunits?\b", lowered):
        sleeve = ends_per_sleeve(sku)
        if sleeve:
            cases, leftover = divmod(whole, sleeve)
            if leftover or cases <= 0:
                return None, (
                    f"{sku}: {whole} units are not an even number of {sleeve}-unit sleeves, "
                    "so the line was left out."
                ), "cases"
            return cases, "", "cases"
        per = _lookup(units_per_case, sku)
        if per is None:
            return whole, (
                f"{sku} is not in the SKU master. {whole} units stay units until its units per case "
                "is saved. Fill in its length, width, height, and weight before a pallet can be built. "
                "No weight, dimensions, or freight class were guessed."
            ), "units"
        cases, leftover = divmod(whole, per)
        if leftover:
            return None, (
                f"{sku}: {whole} units are {cases} full case(s) and {leftover} loose unit(s). "
                "The line was left out so those units are not dropped or priced as cases."
            ), "cases"
        return cases, "", "cases"
    return whole, "", "cases"


def _order_number(rows) -> str:
    for row in rows:
        if row["size"] < 24:
            continue
        match = _ORDER.search(row["text"])
        if not match:
            continue
        low = row["text"].lower()
        if "confirmation" in low or "quotation" in low:
            return f"{match.group(1).upper()}{match.group(2)}"
    return ""


def _ship_to(rows):
    """The block under Shipping Address or Delivery Address.

    A quotation prints the invoice on the left and the ship-to on the right.
    An order that has only one customer block still uses that block.
    """

    cities = []
    for row in rows:
        for run in row["runs"]:
            match = _CITY.match(run["text"].strip())
            if match and match.group("zip") not in _OUR_ZIPS:
                cities.append((run["x"], row["y"], match))
    ordered = _prefer_ship_column(cities, _column_x(rows, _SHIP_LABELS))
    seen: list[float] = []
    for x, city_y, match in ordered:
        if any(abs(x - earlier) < 40 for earlier in seen):
            continue
        seen.append(x)
        company, street = _address_block(rows, x, city_y)
        if not street or _our_hit(street):
            continue
        if not company:
            company = _company_in_band(rows, city_y)
        if not company:
            continue
        return (
            company, street, _title(match.group("city").strip(" ,")),
            match.group("state").upper(), match.group("zip"),
        )
    return "", "", "", "", ""


def _column_x(rows, names: tuple[str, ...]) -> float | None:
    hits = []
    for row in rows:
        for run in row["runs"]:
            low = run["text"].lower().strip(" :")
            if any(low == name or low.startswith(name) for name in names):
                hits.append(run["x"])
    if not hits:
        return None
    hits.sort()
    return hits[len(hits) // 2]


def _prefer_ship_column(cities, ship_x: float | None):
    if ship_x is None:
        return sorted(cities)
    near = [city for city in cities if abs(city[0] - ship_x) <= 80]
    if not near:
        return sorted(cities)
    near.sort(key=lambda city: (abs(city[0] - ship_x), city[0]))
    return near


def _company_in_band(rows, city_y: float) -> str:
    """A name printed beside the ship-to when that column has a street and no company line."""

    names = []
    for row in rows:
        if not (city_y < row["y"] < city_y + 120):
            continue
        for run in row["runs"]:
            text = run["text"].strip()
            if _noise(text) or re.search(r"\d", text) or _CITY.match(text):
                continue
            if _our_hit(text):
                continue
            names.append((row["y"], _title(text)))
    names.sort()
    return names[0][1] if names else ""


def _address_block(rows, x: float, city_y: float) -> tuple[str, str]:
    above = []
    for row in rows:
        if city_y < row["y"] < city_y + 90:
            for run in row["runs"]:
                if abs(run["x"] - x) <= 40:
                    above.append((row["y"], run["text"].strip()))
    above.sort()
    street = ""
    street_y = city_y
    for y, text in above:
        if _noise(text):
            continue
        if re.search(r"\d", text):
            street = _title(text)
            street_y = y
            break
    company = ""
    for y, text in above:
        if y <= street_y or _noise(text) or re.search(r"\d", text):
            continue
        company = _title(text)
        break
    return company, street


def _products(rows):
    skipped: list[SkippedLine] = []
    notes: list[str] = []
    products: list[tuple[str, float, str]] = []
    current: dict | None = None

    def close():
        nonlocal current
        if current and current["count"] is not None:
            products.append((current["sku"], current["count"], current["unit"]))
        current = None

    for row in rows:
        left, qty, unit = _measure(row)
        if _header(left):
            continue
        reason = _skip_reason(left)
        code = _code(left)
        if not reason and code:
            reason = _skip_reason(code)
        if reason and (code or qty is not None or _bare_shipping(left)):
            close()
            skipped.append(SkippedLine(left, reason))
            continue
        if code and is_dunnage_sku(code):
            close()
            skipped.append(SkippedLine(left or f"[{code}]", "dunnage"))
            continue
        if code:
            close()
            current = {"sku": code.strip(), "count": qty, "unit": unit}
            continue
        if current is not None and qty is None:
            if not current["unit"] and unit:
                current["unit"] = unit
            continue
        if current is not None and qty is not None and current["count"] is None:
            current["count"] = qty
            if unit:
                current["unit"] = unit
            continue
        if qty is not None and left:
            close()
            notes.append(f"A row had no SKU code: {left} ({qty:g} {unit}).".strip())
    close()
    return products, skipped, notes


def _measure(row) -> tuple[str, float | None, str]:
    """Description, the three-decimal quantity, and the unit. Prices use four decimals."""

    left: list[str] = []
    qty = None
    unit = ""
    for run in row["runs"]:
        text = run["text"].strip()
        if not text:
            continue
        match = re.match(r"^(\d{1,3}(?:,\d{3})+|\d+)\.(\d{3})(?:\s+(.*))?$", text)
        if match and run["x"] > 120:
            if qty is None:
                qty = float(f"{match.group(1).replace(',', '')}.{match.group(2)}")
                unit = (match.group(3) or "").strip()
            continue
        if run["x"] < 300:
            left.append(text)
            continue
        if (
            not unit
            and run["x"] < 520
            and re.search(r"[A-Za-z]", text)
            and "tax" not in text.lower()
            and not text.startswith("$")
        ):
            unit = text
    return " ".join(left).strip(), qty, unit


def _code(text: str) -> str:
    match = _CODE.search(text or "")
    return match.group(1).strip() if match else ""


def _noise(text: str) -> bool:
    low = (text or "").lower().strip(" :")
    if not low or low in _LABELS or any(low.startswith(label) for label in _LABELS):
        return True
    if low.startswith("united states") or "powered by" in low or "@" in low:
        return True
    match = _CITY.match(text.strip())
    if match and match.group("zip") in _OUR_ZIPS:
        return True
    return False


def _skip_reason(text: str) -> str:
    low = (text or "").lower()
    if "fee-screen print" in low or "screen print" in low:
        return "not a product line"
    if "wbs delivery fee" in low or "wbs truck" in low or "delivery insurance" in low or "savedby" in low:
        return "shipping"
    if "[fuel]" in low or low.strip() in {"fuel", "[fuel]"}:
        return "shipping"
    if "[pickup]" in low or low.strip() in {"pickup", "[pickup]"}:
        return "shipping"
    if re.fullmatch(r"ltl", low.strip()):
        return "shipping"
    return ""


def _bare_shipping(text: str) -> bool:
    return bool(_skip_reason(text)) and "[" not in (text or "")


def _header(text: str) -> bool:
    low = text.lower()
    return low.startswith("description") or low.startswith("order date") or low.startswith("quotation date")


def _our_hit(text: str) -> bool:
    low = (text or "").lower()
    return any(part in low for part in _OUR_STREET)


_DIRECTIONS = {"NE", "NW", "SE", "SW"}


def _title(text: str) -> str:
    words = []
    for word in text.split():
        if word in _DIRECTIONS:
            words.append(word)
        elif word.isupper():
            words.append(word.title())
        else:
            words.append(word)
    return " ".join(words)


def _rows(data: bytes) -> list[dict]:
    glyphs = _glyphs(data)
    if not glyphs:
        return []
    glyphs.sort(key=lambda item: (-item[0], item[1]))
    lines: list[list] = []
    for y, x, size, text in glyphs:
        if not lines or abs(lines[-1][0][0] - y) > 2.2:
            lines.append([(y, x, size, text)])
        else:
            lines[-1].append((y, x, size, text))
    rows = []
    for line in lines:
        line.sort(key=lambda item: item[1])
        runs = []
        bucket = [line[0]]
        for item in line[1:]:
            prev = bucket[-1]
            gap = item[1] - prev[1]
            limit = max(18.0, prev[2] * 1.3)
            if gap > limit:
                runs.append(_run(bucket))
                bucket = [item]
            else:
                bucket.append(item)
        runs.append(_run(bucket))
        text = " ".join(run["text"] for run in runs if run["text"]).strip()
        if not text:
            continue
        rows.append({"y": line[0][0], "size": max(item[2] for item in line), "text": text, "runs": runs})
    return rows


def _run(bucket) -> dict:
    return {"x": bucket[0][1], "text": "".join(item[3] for item in bucket).strip(), "size": bucket[0][2]}


# A number is short and possessive, so a long run of digits fails in one step
# instead of the engine retrying every shorter split.
_NUM = r"[\d.\-]{1,24}+"
_GLYPHS = re.compile(
    r"/F(\d{1,4}+)\s++(" + _NUM + r")\s++Tf"
    r"|(" + _NUM + r")\s++(" + _NUM + r")\s++(" + _NUM + r")\s++(" + _NUM + r")\s++("
    + _NUM + r")\s++(" + _NUM + r")\s++Tm"
    r"|(" + _NUM + r")\s++(" + _NUM + r")\s++Td"
    r"|<([0-9A-Fa-f]{1,8}+)>\s*+Tj"
)


def _glyphs(data: bytes):
    streams = _streams(data)
    fonts = _font_maps(data, streams)
    content = [blob.decode("latin1", "ignore") for blob in streams if blob.count(b"Tj") > 10]
    if not content:
        return []
    glyphs = []
    for page, text in enumerate(content):
        shift = page * 4000
        x = y = 0.0
        size = 12.0
        cmap = {}
        for tok in _GLYPHS.finditer(text):
            if tok.group(1):
                cmap = fonts.get(f"F{tok.group(1)}", {})
                size = float(tok.group(2))
            elif tok.group(3) is not None:
                x = float(tok.group(7))
                y = float(tok.group(8)) - shift
            elif tok.group(9) is not None:
                x += float(tok.group(9))
                y += float(tok.group(10))
            else:
                chars = []
                hexes = tok.group(11)
                for index in range(0, len(hexes), 4):
                    code = int(hexes[index:index + 4], 16)
                    point = cmap.get(code, 0)
                    if not point or point > 0xFFFF:
                        continue
                    chars.append(chr(point))
                if chars:
                    glyphs.append((y, x, size, "".join(chars)))
    return glyphs


def _font_maps(data: bytes, streams: list[bytes]) -> dict[str, dict[int, int]]:
    cmaps = [_cmap(blob) for blob in streams if b"beginbfrange" in blob and b"CIDInit" in blob]
    unique: list[dict[int, int]] = []
    for cmap in cmaps:
        if not unique or cmap != unique[-1]:
            unique.append(cmap)
    tags = sorted({int(match.group(1)) for match in re.finditer(rb"/F(\d+)\s+\d+\s+0 R", data)})
    return {f"F{tag}": cmap for tag, cmap in zip(tags, unique)}


# ToUnicode ranges in these order PDFs are a few dozen codes wide. A range such as
# <00000000> <FFFFFFFF> is refused before the loop, and the map stops growing past this size.
_MAX_CMAP_CODE = 0xFFFF
_MAX_CMAP_WIDTH = 256
_MAX_CMAP_ENTRIES = 4096


def _cmap_span(mapping: dict[int, int], start: int, end: int) -> range | None:
    if start > _MAX_CMAP_CODE or end > _MAX_CMAP_CODE or end < start:
        return None
    width = end - start + 1
    if width > _MAX_CMAP_WIDTH or len(mapping) + width > _MAX_CMAP_ENTRIES:
        return None
    return range(start, end + 1)


def _cmap(blob: bytes) -> dict[int, int]:
    text = blob.decode("latin1", "ignore")
    mapping: dict[int, int] = {}
    for block in re.finditer(r"beginbfrange\s*(.*?)\s*endbfrange", text, re.S):
        for item in re.finditer(
            r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[(.*?)\])",
            block.group(1),
            re.S,
        ):
            span = _cmap_span(mapping, int(item.group(1), 16), int(item.group(2), 16))
            if span is None:
                continue
            if item.group(3) is not None:
                dest = int(item.group(3), 16)
                for offset, code in enumerate(span):
                    mapping[code] = dest + offset
            else:
                dests = re.findall(r"<([0-9A-Fa-f]+)>", item.group(4) or "")
                for offset, code in enumerate(span):
                    if offset < len(dests):
                        mapping[code] = int(dests[offset], 16)
    return mapping


# The upload itself is capped at 3 MB. These stop a small compressed stream from expanding
# without bound. The sample orders expand to well under either number.
_MAX_STREAM = 1_000_000
_MAX_STREAMS = 4_000_000


def _inflate(raw: bytes) -> bytes:
    decoder = zlib.decompressobj()
    try:
        out = decoder.decompress(raw, _MAX_STREAM)
    except zlib.error:
        return raw
    if decoder.unconsumed_tail or len(out) > _MAX_STREAM:
        raise PdfReadError("That PDF is too large to read, so the form was left as it was.")
    return out


def _streams(data: bytes) -> list[bytes]:
    found = []
    total = 0
    for match in re.finditer(rb"stream\r?\n", data):
        start = match.end()
        end = data.find(b"endstream", start)
        raw = data[start:end]
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith(b"\n"):
            raw = raw[:-1]
        blob = _inflate(raw)
        total += len(blob)
        if total > _MAX_STREAMS:
            raise PdfReadError("That PDF is too large to read, so the form was left as it was.")
        found.append(blob)
    return found
