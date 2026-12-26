"""Order PDFs fill the quote form. Shipping is left out. The drop does not guess a weight."""

import time

from synthetic_pdf import order_pdf, simple_order
from web.odoo_pdf import PdfReadError, _glyphs, parse_order_pdf

# The 16 oz can is the one SKU these samples name a case size for.
CAN = {"CN23SV-16OZ": 3112}


def _read(pdf: bytes):
    return parse_order_pdf(pdf, CAN)


def test_a_long_digit_run_does_not_stall_the_reader():
    payload = b"9" * 20000 + b" " + (b"<0000> Tj " * 11)
    started = time.monotonic()
    glyphs = _glyphs(b"stream\n" + payload + b"\nendstream")
    assert time.monotonic() - started < 1
    assert glyphs == []


def test_shipping_address_is_used():
    parsed = _read(simple_order(
        order="SO96047",
        company="Crooked Run Fermentation",
        street="22455 Davis Dr #120",
        city_line="Sterling VA 20164",
        lines=(
            ("[CN23SV-16OZ] Cans", "8.000", "Case"),
            ("[CN23SV-202LOE] Lids", "40.000", "Case"),
            ("[PAKTECH-BK-4-750] Pack", "3.000", "Case"),
            ("[PAKTECH-YL-4-750] Pack", "3.000", "Case"),
            ("[PAKTECH-WH-4] Pack", "1.000", "Case"),
        ),
        extra=(
            "WBS Delivery Fee",
            "[CN23-FRAME] Frame",
            "[CN23-PALLET] Pallet",
            "[CN23-SLIP] Slip",
        ),
    ))
    assert parsed.order_number == "SO96047"
    assert parsed.customer_name == "Crooked Run Fermentation"
    assert (parsed.street, parsed.city, parsed.state, parsed.zip) == (
        "22455 Davis Dr #120", "Sterling", "VA", "20164",
    )
    assert parsed.lines == (
        ("CN23SV-16OZ", 8),
        ("CN23SV-202LOE", 40),
        ("PAKTECH-BK-4-750", 3),
        ("PAKTECH-YL-4-750", 3),
        ("PAKTECH-WH-4", 1),
    )
    skipped = " ".join(skip.text for skip in parsed.skipped)
    assert "WBS Delivery Fee" in skipped
    for sku in ("CN23-FRAME", "CN23-PALLET", "CN23-SLIP"):
        assert sku in skipped and sku not in parsed.lines_text()
        assert any(skip.reason == "dunnage" and sku in skip.text for skip in parsed.skipped)
    assert "CN23SV-202LOE" not in " ".join(parsed.warnings)


def test_shipping_rows_are_left_out():
    parsed = _read(simple_order(
        order="SO96947",
        company="Waygone Brewery",
        street="10610 Patterson Ave",
        city_line="Henrico VA 23238",
        lines=(("[CN23SV-16OZ] Cans", "1.000", "Case"),),
        extra=("[CN23-PALLET] Pallet", "[CN23-FRAME] Frame", "[CN23-SLIP] Slip", "WBS Truck", "Fuel"),
    ))
    assert parsed.order_number == "SO96947"
    assert parsed.customer_name == "Waygone Brewery"
    assert parsed.zip == "23238"
    assert parsed.city == "Henrico" and parsed.state == "VA"
    assert parsed.street == "10610 Patterson Ave"
    assert parsed.lines == (("CN23SV-16OZ", 1),)
    for sku in ("CN23-PALLET", "CN23-FRAME", "CN23-SLIP"):
        assert sku not in parsed.lines_text()
        assert any(skip.reason == "dunnage" and sku in skip.text for skip in parsed.skipped)
    skipped = " ".join(skip.text for skip in parsed.skipped)
    assert "WBS Truck" in skipped and "Fuel" in skipped
    assert "Fuel" not in parsed.lines_text() and "Truck" not in parsed.lines_text()


def test_printed_counts_are_kept():
    parsed = _read(simple_order(
        order="SO96949",
        company="Chubby Squirrel Brewing Company",
        street="10382 Willard Way",
        city_line="Fairfax VA 22030",
        lines=(
            ("[MLT-MM-BASE] Malt", "10.000", "Bag"),
            ("[MLT-MM-PILS] Malt", "10.000", "Bag"),
            ("[MLT-RB-CHIT-50] Malt", "4.000", "Bag"),
            ("[HOPS-CLS-CASHMERE-2024] Hops", "1.000", "Bag"),
            ("[HOPS-YQH-CENTENNIAL-2025] Hops", "1.000", "Bag"),
            ("[HOPS-YQH-CASCADE-2025] Hops", "1.000", "Bag"),
            ("[YST-WHC-LAX] Yeast", "2.000", "Each"),
            ("[YST-WHC-SATURATED] Yeast", "1.000", "Each"),
            ("[YST-WHC-EINSTEIN] Yeast", "1.000", "Each"),
        ),
        extra=("WBS Truck", "Fuel"),
    ))
    assert parsed.order_number == "SO96949"
    assert parsed.customer_name == "Chubby Squirrel Brewing Company"
    assert (parsed.street, parsed.city, parsed.state, parsed.zip) == (
        "10382 Willard Way", "Fairfax", "VA", "22030",
    )
    assert parsed.lines == (
        ("MLT-MM-BASE", 10),
        ("MLT-MM-PILS", 10),
        ("MLT-RB-CHIT-50", 4),
        ("HOPS-CLS-CASHMERE-2024", 1),
        ("HOPS-YQH-CENTENNIAL-2025", 1),
        ("HOPS-YQH-CASCADE-2025", 1),
        ("YST-WHC-LAX", 2),
        ("YST-WHC-SATURATED", 1),
        ("YST-WHC-EINSTEIN", 1),
    )
    skipped = " ".join(skip.text for skip in parsed.skipped)
    assert "WBS Truck" in skipped and "Fuel" in skipped
    assert parsed.warnings == ()


def test_website_order_number_and_missing_sku_note():
    parsed = parse_order_pdf(order_pdf([
        (40, 740, 28, "Order Confirmation WBS11157"),
        (40, 700, 12, "Shipping Address"),
        (40, 680, 12, "Iron Pipe Alewerks"),
        (40, 664, 12, "12070 Proctor Ct"),
        (40, 648, 12, "Culpeper VA 22701"),
        (40, 600, 12, "Description"),
        (40, 580, 12, "[CN23SV-16OZ] Cans"),
        (360, 580, 12, "1.000"),
        (430, 580, 12, "Case"),
        (40, 560, 12, "Sleeve wrap"),
        (360, 560, 12, "1.000"),
        (40, 540, 12, "ltl"),
        (40, 520, 12, "SavedBy"),
    ]), CAN)
    assert parsed.order_number == "WBS11157"
    assert parsed.customer_name == "Iron Pipe Alewerks"
    assert "Speelman" not in parsed.customer_name
    assert (parsed.street, parsed.city, parsed.state, parsed.zip) == (
        "12070 Proctor Ct", "Culpeper", "VA", "22701",
    )
    assert parsed.lines == (("CN23SV-16OZ", 1),)
    skipped = " ".join(skip.text for skip in parsed.skipped)
    assert "ltl" in skipped and "SavedBy" in skipped
    assert "ltl" not in parsed.lines_text()
    assert any("no SKU code" in note and "Sleeve" in note for note in parsed.warnings)


def test_quotation_uses_the_delivery_address():
    parsed = parse_order_pdf(simple_order(
        order="SO96114",
        company="Outback Brew House",
        street="7995 Thomas Nelson Hwy",
        city_line="Lovingston VA 22949",
        lines=(("[GW11L1-3817] Glasses", "72.000", "Unit(s)"),),
        extra=("Fee-Screen Print", "PICKUP"),
    ))
    assert parsed.order_number == "SO96114"
    assert parsed.customer_name == "Outback Brew House"
    assert (parsed.street, parsed.city, parsed.state, parsed.zip) == (
        "7995 Thomas Nelson Hwy", "Lovingston", "VA", "22949",
    )
    assert parsed.zip != "23005"
    assert parsed.lines == (("GW11L1-3817", 72, "units"),)
    assert "GW11L1-3817 72 units" in parsed.lines_text()
    assert any(
        "GW11L1-3817" in note and "not in the SKU master" in note and "before a pallet can be built" in note
        for note in parsed.warnings
    )
    assert not any("freight class" in note and "guessed" in note and "50" in note for note in parsed.warnings)
    reasons = {skip.reason: skip.text for skip in parsed.skipped}
    assert "not a product line" in reasons and "Fee-Screen Print" in reasons["not a product line"]
    assert "shipping" in reasons and "PICKUP" in reasons["shipping"]
    assert "Fee-Screen Print" not in parsed.lines_text()
    assert "PICKUP" not in parsed.lines_text()


def test_quotation_prefers_the_shipping_column():
    pdf = order_pdf([
        (40, 740, 28, "Quotation SO98799"),
        (40, 700, 12, "Invoice Address"),
        (40, 680, 12, "Other Half Brewing Co."),
        (40, 664, 12, "195 Centre St"),
        (40, 648, 12, "Brooklyn NY 11231"),
        (320, 700, 12, "Shipping Address"),
        (320, 680, 12, "Other Half Brewing Co."),
        (320, 664, 12, "1401 Okie St NE"),
        (320, 648, 12, "Washington DC 20002"),
        (40, 600, 12, "Description"),
        (40, 580, 12, "[BTB10AB-FUNK] Bottles"),
        (360, 580, 12, "384.000"),
        (430, 580, 12, "Case"),
        (40, 560, 12, "WBS Truck"),
        (40, 540, 12, "Fuel"),
    ])
    parsed = _read(pdf)
    assert parsed.order_number == "SO98799"
    assert parsed.customer_name == "Other Half Brewing Co."
    assert (parsed.street, parsed.city, parsed.state, parsed.zip) == (
        "1401 Okie St NE", "Washington", "DC", "20002",
    )
    assert parsed.street != "195 Centre St"
    assert parsed.zip != "11231"
    assert parsed.city != "Brooklyn"
    assert parsed.lines == (("BTB10AB-FUNK", 384),)
    skipped = " ".join(skip.text for skip in parsed.skipped)
    assert "WBS Truck" in skipped and "Fuel" in skipped
    assert "Fuel" not in parsed.lines_text() and "Truck" not in parsed.lines_text()


def test_unit_counts_are_not_stored_as_cases():
    from web.odoo_pdf import _to_cases

    qty, note, measure = _to_cases("CAN", 30, "Unit(s)", {"CAN": 24})
    assert qty is None and measure == "cases" and "6 loose" in note and "left out" in note
    qty, note, measure = _to_cases("CAN", 6, "Unit(s)", {"CAN": 24})
    assert qty is None and measure == "cases" and "priced as cases" in note
    qty, note, measure = _to_cases("CAN", 48, "Unit(s)", {"CAN": 24})
    assert (qty, note, measure) == (2, "", "cases")
    qty, note, measure = _to_cases("CAN", 8, "Unit(s)", None)
    assert (qty, measure) == (8, "units") and "not in the SKU master" in note and "weight" in note
    assert _to_cases("PAK", 3, "Case of 750", {"PAK": 750}) == (3, "", "cases")
    assert _to_cases("HOPS", 1, "Bag", None) == (1, "", "cases")


def test_a_huge_character_range_is_not_expanded():
    from web.odoo_pdf import _cmap

    bomb = b"CIDInit\nbeginbfrange\n<00000000> <FFFFFFFF> <0000>\nendbfrange\n"
    assert _cmap(bomb) == {}
    small = b"CIDInit\nbeginbfrange\n<0001> <0003> <0041>\nendbfrange\n"
    assert _cmap(small) == {1: 0x41, 2: 0x42, 3: 0x43}


def test_an_expanded_pdf_stream_past_the_cap_is_refused():
    import zlib

    payload = zlib.compress(b"A" * 1_000_001)
    data = b"stream\n" + payload + b"\nendstream"
    try:
        parse_order_pdf(data)
    except PdfReadError as error:
        assert "too large" in str(error)
    else:
        raise AssertionError("an expanded stream past the cap should be refused")


def test_a_file_with_no_text_does_not_invent_an_order():
    try:
        parse_order_pdf(b"this is not a pdf")
    except PdfReadError as error:
        assert "no text" in str(error)
    else:
        raise AssertionError("a file with no text should be refused")
