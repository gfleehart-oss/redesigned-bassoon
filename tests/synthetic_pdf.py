"""Build a tiny text-layer PDF the order reader can parse. Not a customer document."""

from __future__ import annotations


def _hex_text(text: str) -> str:
    return "".join(f"{ord(char):04X}" for char in text)


def _cmap_stream() -> bytes:
    return (
        b"/CIDInit /ProcSet findresource begin\n"
        b"12 dict begin\nbegincmap\n"
        b"1 beginbfrange\n<0020> <007E> <0020>\nendbfrange\n"
        b"endcmap\nend\nend\n"
    )


def order_pdf(rows: list[tuple[float, float, float, str]]) -> bytes:
    """``rows`` are ``(x, y, size, text)`` in PDF user space."""

    parts = ["/F1 12 Tf"]
    for x, y, size, text in rows:
        parts.append(f"/F1 {size:g} Tf")
        parts.append(f"1 0 0 1 {x:g} {y:g} Tm")
        # The reader captures at most 8 hex digits per Tj, so each glyph is its own operator.
        for char in text:
            parts.append(f"<{_hex_text(char)}> Tj")
            parts.append("4 0 Td")
    # The reader ignores a stream with 10 or fewer Tj operators.
    while sum(1 for part in parts if part.endswith(" Tj")) <= 10:
        parts.append("1 0 0 1 10 10 Tm")
        parts.append("<0020> Tj")
    content = ("\n".join(parts) + "\n").encode("latin1")
    cmap = _cmap_stream()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(cmap) + cmap + b"endstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{index} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def simple_order(
    order="SO12345",
    company="Acme Cellars",
    street="10 Dock St",
    city_line="Richmond VA 23219",
    lines=(("[CAN24] Case goods", "4.000", "Case"),),
    extra=(),
) -> bytes:
    rows = [
        (40, 740, 28, f"Order Confirmation {order}"),
        (40, 700, 12, "Shipping Address"),
        (40, 680, 12, company),
        (40, 664, 12, street),
        (40, 648, 12, city_line),
        (40, 600, 12, "Description"),
    ]
    y = 580
    for desc, qty, unit in lines:
        rows.append((40, y, 12, desc))
        rows.append((360, y, 12, qty))
        rows.append((430, y, 12, unit))
        y -= 18
    for desc in extra:
        rows.append((40, y, 12, desc))
        y -= 18
    return order_pdf(rows)
