"""The dimensions research file loads, keeps the 16oz units, and explains every estimate."""

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIMS = ROOT / "data" / "sku_dimensions.csv"
CATALOG = ROOT / "data" / "sku_catalog_cans_16oz.csv"
COLUMNS = [
    "sku", "name", "weight_lb", "length_in", "width_in", "height_in",
    "cases_per_pallet", "cases_per_layer", "source", "source_url", "note",
]
SHIPPING = ("length_in", "width_in", "height_in", "weight_lb", "cases_per_pallet", "cases_per_layer")


def _rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return list(reader.fieldnames or []), list(reader)


def test_dimensions_file_loads_and_every_estimate_has_a_note():
    fields, rows = _rows(DIMS)
    assert fields == COLUMNS
    assert rows
    seen = set()
    for row in rows:
        assert row["sku"] and row["sku"] not in seen
        seen.add(row["sku"])
        assert row["source"] in {"published", "estimated"}
        if row["source"] == "estimated":
            assert row["note"].strip(), row["sku"]
        if row["source"] == "published":
            assert row["source_url"].startswith("https://"), row["sku"]


def test_the_three_16oz_rows_keep_the_catalog_shipping_unit():
    _, catalog = _rows(CATALOG)
    _, dims = _rows(DIMS)
    by_sku = {row["sku"]: row for row in dims}
    assert set(by_sku) >= {row["sku"] for row in catalog}
    for row in catalog:
        kept = by_sku[row["sku"]]
        assert kept["name"] == row["name"]
        assert kept["source"] == "published"
        assert tuple(kept[column] for column in SHIPPING) == tuple(row[column] for column in SHIPPING)
