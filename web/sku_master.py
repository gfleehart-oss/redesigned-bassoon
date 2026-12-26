"""Load the SKU master CSV into the ``skus`` table.

The table is the app's copy of the master. The same columns are what moves
to Supabase when quoting is hosted on Google Cloud. A blank measure stays
blank. Nothing here invents a weight, a size, a class, or a pack count.
"""

from __future__ import annotations

import csv
from pathlib import Path

from web.db import connect, init_db, now

CATALOG = Path(__file__).resolve().parents[1] / "data" / "sku_master.csv"


def _blank(value) -> str:
    return "" if value is None else str(value).strip()


def _number(value) -> float | None:
    text = _blank(value)
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if number <= 0 or number != number or number == float("inf"):
        return None
    return number


def _count(value) -> int | None:
    text = _blank(value)
    if not text.isdigit() or int(text) < 1:
        return None
    return int(text)


def _flag(value, default: int) -> int:
    text = _blank(value).lower()
    if text == "":
        return default
    return 1 if text in ("1", "true", "yes", "y", "on") else 0


def seed_sku_master(path: str, catalog: Path | None = None) -> int:
    """Insert master rows that are not already stored. Returns how many were added.

    A SKU already in the table is left as it was, so a later edit is kept.
    """

    catalog = Path(catalog) if catalog is not None else CATALOG
    if not catalog.is_file():
        return 0
    init_db(path)
    added = 0
    conn = connect(path)
    try:
        present = {row[0].casefold() for row in conn.execute("SELECT sku FROM skus")}
        stamp = now()
        with catalog.open(newline="", encoding="utf-8-sig") as handle:
            for raw in csv.DictReader(handle):
                sku = " ".join(_blank(raw.get("sku")).split())
                if not sku or sku.casefold() in present:
                    continue
                length = _number(raw.get("pallet_length_in"))
                width = _number(raw.get("pallet_width_in"))
                if length is None or width is None:
                    length, width = None, None
                conn.execute(
                    """
                    INSERT INTO skus (
                        sku, name, length_in, width_in, height_in, weight_lb, units_per_case,
                        cases_per_pallet, cases_per_layer, nmfc_class, fragile, stackable,
                        upright_only, orientation, pallet_length_in, pallet_width_in,
                        ship_mode, source, source_url, confidence, note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sku,
                        _blank(raw.get("name") or raw.get("product_name")),
                        _number(raw.get("length_in")),
                        _number(raw.get("width_in")),
                        _number(raw.get("height_in")),
                        _number(raw.get("weight_lb")),
                        _count(raw.get("units_per_case")),
                        _count(raw.get("cases_per_pallet")),
                        _count(raw.get("cases_per_layer")),
                        _blank(raw.get("nmfc_class")) or None,
                        _flag(raw.get("fragile"), 0),
                        _flag(raw.get("stackable"), 1),
                        _flag(raw.get("upright_only"), 0),
                        _blank(raw.get("orientation")) or "yaw_only",
                        length,
                        width,
                        _blank(raw.get("ship_mode")) or None,
                        _blank(raw.get("source")) or None,
                        _blank(raw.get("source_url")) or None,
                        _blank(raw.get("confidence")) or None,
                        _blank(raw.get("note")) or None,
                        stamp,
                    ),
                )
                present.add(sku.casefold())
                added += 1
        conn.commit()
    finally:
        conn.close()
    return added
