"""The 16oz can catalog file, the SKU master's pallet footprint, and what the planner hands to rating."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("flask")

from palletquote import OrderLine, build_plans  # noqa: E402
from web.db import init_db  # noqa: E402
from web.skus import clean_sku, parse_csv, row_to_sku  # noqa: E402

CATALOG = Path(__file__).resolve().parent.parent / "data" / "sku_catalog_cans_16oz.csv"
BASE = {"sku": "X1", "length_in": "10", "width_in": "10", "height_in": "10", "weight_lb": "5"}


def load_catalog():
    rows, errors, _skipped = parse_csv(CATALOG.read_text(encoding="utf-8"))
    assert errors == []
    return {row["sku"]: row_to_sku(row) for row in rows}


def test_pallet_footprint_needs_both_numbers_or_neither():
    values, errors = clean_sku(dict(BASE))
    assert errors == [] and values["pallet_length_in"] is None and values["pallet_width_in"] is None
    values, errors = clean_sku({**BASE, "pallet_length_in": "56", "pallet_width_in": "44"})
    assert errors == [] and (values["pallet_length_in"], values["pallet_width_in"]) == (56.0, 44.0)
    for partial in ({"pallet_length_in": "56"}, {"pallet_width_in": "44"}):
        _values, errors = clean_sku({**BASE, **partial})
        assert any("go together" in e for e in errors)
    for bad in ("0", "-4", "abc"):
        _values, errors = clean_sku({**BASE, "pallet_length_in": bad, "pallet_width_in": "44"})
        assert errors


def test_an_existing_database_gets_the_footprint_columns(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE skus (sku TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', length_in REAL NOT NULL,"
        " width_in REAL NOT NULL, height_in REAL NOT NULL, weight_lb REAL NOT NULL,"
        " units_per_case INTEGER NOT NULL DEFAULT 1, cases_per_pallet INTEGER, cases_per_layer INTEGER,"
        " nmfc_class TEXT, fragile INTEGER NOT NULL DEFAULT 0, stackable INTEGER NOT NULL DEFAULT 1,"
        " upright_only INTEGER NOT NULL DEFAULT 0, orientation TEXT NOT NULL DEFAULT 'yaw_only',"
        " updated_by INTEGER, updated_at TEXT NOT NULL);"
        "INSERT INTO skus (sku, length_in, width_in, height_in, weight_lb, updated_at) VALUES ('KEEP', 1, 1, 1, 1, 'x');"
    )
    old.commit()
    old.close()
    init_db(str(path))
    init_db(str(path))  # running twice is harmless
    conn = sqlite3.connect(path)
    names = {row[1] for row in conn.execute("PRAGMA table_info(skus)")}
    kept = conn.execute("SELECT sku, pallet_length_in FROM skus").fetchall()
    conn.close()
    assert {"pallet_length_in", "pallet_width_in"} <= names
    assert kept == [("KEEP", None)]


def test_the_catalog_imports_and_describes_one_standard_can_unit():
    skus = load_catalog()
    assert sorted(skus) == ["CN23BK-16OZ", "CN23SV-16OZ", "CN26SV-16OZ"]
    for sku in skus.values():
        assert (sku.length_in, sku.width_in, sku.height_in, sku.weight_lb) == (56, 44, 64, 300)
        assert (sku.pallet_length_in, sku.pallet_width_in) == (56, 44)
        assert sku.units_per_case == 3112 == 389 * 8
        assert sku.cases_per_pallet == 1 and sku.nmfc_class == "250"
        assert "half pallet" not in sku.name.lower()  # the name must not flip the handling unit


@pytest.mark.parametrize("sku_code,cans,units", [
    ("CN23SV-16OZ", 171160, 55),  # 2026 delivered quantities: each is a whole number of units
    ("CN23BK-16OZ", 77800, 25),
    ("CN26SV-16OZ", 24896, 8),
])
def test_2026_can_volumes_divide_into_whole_units_and_hand_off_the_standard_pallet(sku_code, cans, units):
    sku = load_catalog()[sku_code]
    assert cans == units * 3112
    bundle = build_plans([OrderLine(sku, cans)])
    assert not bundle.rejected
    # The catalog unit is 64 in. The LTL quote adds 5.5 in, so compact hands off 69.5.
    # A can pallet may be stacked to 92 in, so safe rates the same pallets (Greg, 2026-12-14).
    assert len(bundle.compact.handoff) == units
    assert {(h.length_in, h.width_in, h.height_in, h.weight_lb, h.freight_class, h.handling_unit)
            for h in bundle.compact.handoff} == {(56.0, 44.0, 69.5, 300.0, "250", "pallet")}
    assert not any("stray" in w for w in bundle.compact.warnings)
    assert bundle.safe.handoff == bundle.compact.handoff


def test_cans_short_of_a_pallet_are_flagged_and_not_packed():
    sku = load_catalog()["CN23SV-16OZ"]
    bundle = build_plans([OrderLine(sku, 3112 + 500)])
    assert not bundle.rejected
    plan = bundle.compact
    assert len(plan.handoff) == 1
    assert (plan.handoff[0].length_in, plan.handoff[0].width_in, plan.handoff[0].height_in,
            plan.handoff[0].weight_lb, plan.handoff[0].freight_class) == (56.0, 44.0, 69.5, 300.0, "250")
    assert any("500 unit(s) are short of one full pallet (3112 per pallet) and were flagged" in w for w in plan.warnings)
    assert not any(item.kind == "repack" for pallet in plan.pallets for item in pallet.items)
