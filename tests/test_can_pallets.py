"""Can pallets: a published 16oz row is one 56x44 pallet, and quantity is in cans.

OrderLine.quantity is sellable units. On these rows units_per_case is 3112, so
3112 cans is one pallet. A count that does not fill a pallet is flagged and
left unpacked. Nothing here invents a height, a weight, or a 12oz specification.
"""

import csv
from dataclasses import replace
from pathlib import Path

import pytest

from palletquote.models import OrderLine, Sku
from palletquote.packing.plans import build_plans

CATALOG = Path(__file__).resolve().parent.parent / "data" / "sku_catalog_cans_16oz.csv"
CANS_PER_PALLET = 3112
# The item is 64 in; the LTL quote adds 5.5 in to a 56x44 pallet, so the quoted height is 69.5.
PALLET = (56.0, 44.0, 69.5, 300.0, "250", "pallet")


def catalog() -> dict[str, Sku]:
    with CATALOG.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    loaded = {}
    for row in rows:
        loaded[row["sku"]] = Sku(
            sku=row["sku"],
            name=row["name"],
            length_in=float(row["length_in"]),
            width_in=float(row["width_in"]),
            height_in=float(row["height_in"]),
            weight_lb=float(row["weight_lb"]),
            cases_per_pallet=int(row["cases_per_pallet"]),
            cases_per_layer=int(row["cases_per_layer"]),
            units_per_case=int(row["units_per_case"]),
            nmfc_class=row["nmfc_class"] or None,
            pallet_length_in=float(row["pallet_length_in"]),
            pallet_width_in=float(row["pallet_width_in"]),
            orientation=row["orientation"] or "yaw_only",
            fragile=row["fragile"] == "1",
            stackable=row["stackable"] != "0",
            upright_only=row["upright_only"] == "1",
        )
    return loaded


def _specs(plan):
    return [
        (p.length_in, p.width_in, p.height_in, p.weight_lb, p.freight_class, p.handling_unit)
        for p in plan.pallets
    ]


@pytest.mark.parametrize("code", ["CN23SV-16OZ", "CN23BK-16OZ", "CN26SV-16OZ"])
def test_one_pallet_of_cans_is_one_full_pallet(code):
    sku = catalog()[code]
    assert sku.units_per_case == CANS_PER_PALLET
    assert sku.cases_per_pallet == 1
    bundle = build_plans([OrderLine(sku, CANS_PER_PALLET)])
    assert not bundle.rejected
    # A can pallet may be stacked to 92 in, so safe rates it too (Greg, 2026-12-14).
    for plan in (bundle.compact, bundle.safe, bundle.split):
        assert _specs(plan) == [PALLET]
        assert [(h.length_in, h.width_in, h.height_in, h.weight_lb, h.freight_class, h.handling_unit)
                for h in plan.handoff] == [PALLET]
        pallet = plan.pallets[0]
        assert pallet.full_single_sku
        item = pallet.items[0]
        assert item.kind == "full_pallet"
        assert item.layers == 8
        assert item.case_count == 1
        assert (item.length_in, item.width_in, item.height_in, item.weight_lb) == (56.0, 44.0, 64.0, 300.0)
        assert any(f"{code}: can pallet 56x44, 64 in, 300 lb, 8 layers" == note for note in plan.warnings)
        assert not any("48x40" in note for note in plan.warnings)
        assert not any("tare" in note or "deck" in note for note in plan.warnings)


def test_two_pallets_stay_two_separate_full_pallets():
    sku = catalog()["CN23SV-16OZ"]
    bundle = build_plans([OrderLine(sku, CANS_PER_PALLET * 2)])
    assert not bundle.rejected
    assert _specs(bundle.compact) == [PALLET, PALLET]
    assert _specs(bundle.safe) == [PALLET, PALLET]
    assert _specs(bundle.split) == [PALLET, PALLET]
    assert all(item.kind == "full_pallet" and item.layers == 8
               for pallet in bundle.compact.pallets for item in pallet.items)
    assert sum(pallet.weight_lb for pallet in bundle.compact.pallets) == 600


def test_each_can_is_not_its_own_pallet(monkeypatch):
    sku = catalog()["CN26SV-16OZ"]

    def refuse_packer(*_args, **_kwargs):
        raise AssertionError("a full can pallet must not enter the 3D packer")

    monkeypatch.setattr("palletquote.packing.plans.pack_pieces", refuse_packer)
    one = build_plans([OrderLine(sku, CANS_PER_PALLET)])
    two = build_plans([OrderLine(sku, 2)])
    assert len(one.compact.pallets) == 1
    assert two.compact.pallets == ()
    assert two.compact.handoff == ()


def test_a_short_remainder_is_flagged_and_not_packed(monkeypatch):
    sku = catalog()["CN23SV-16OZ"]

    def refuse_packer(*_args, **_kwargs):
        raise AssertionError("a short can remainder must not be packed")

    monkeypatch.setattr("palletquote.packing.plans.pack_pieces", refuse_packer)
    short = build_plans([OrderLine(sku, 500)])
    assert not short.rejected
    for plan in (short.compact, short.safe, short.split):
        assert plan.pallets == ()
        assert plan.handoff == ()
        assert plan.violations == ()
        note = next(item for item in plan.warnings if "flagged" in item)
        assert note == (
            "CN23SV-16OZ: 500 unit(s) are short of one full pallet (3112 per pallet) "
            "and were flagged; not packed, and no height or weight was guessed"
        )

    mixed = build_plans([OrderLine(sku, CANS_PER_PALLET + 500)])
    assert _specs(mixed.compact) == [PALLET]
    assert len(mixed.compact.handoff) == 1
    assert any("500 unit(s) are short of one full pallet" in note for note in mixed.compact.warnings)
    assert not any("stray" in note or "confirm box size" in note for note in mixed.compact.warnings)
    assert not any(item.kind == "repack" for pallet in mixed.compact.pallets for item in pallet.items)


def test_lines_of_the_same_can_add_up_in_cans():
    sku = catalog()["CN23BK-16OZ"]
    bundle = build_plans([OrderLine(sku, 2000), OrderLine(sku, CANS_PER_PALLET + 1112)])
    # 2000 + 4224 = 6224 = two pallets exactly.
    assert _specs(bundle.compact) == [PALLET, PALLET]
    assert not any("flagged" in note for note in bundle.compact.warnings)


def test_a_wide_pallet_uses_its_own_height_and_weight():
    sku = Sku(
        "WIDE-OTHER",
        "other 56x44 unit",
        56,
        44,
        50,
        180,
        cases_per_pallet=1,
        cases_per_layer=1,
        units_per_case=10,
        pallet_length_in=56,
        pallet_width_in=44,
        nmfc_class="125",
    )
    bundle = build_plans([OrderLine(sku, 10)])
    pallet = bundle.compact.pallets[0]
    assert (pallet.length_in, pallet.width_in, pallet.height_in, pallet.weight_lb) == (56.0, 44.0, 55.5, 180.0)
    assert pallet.freight_class == "125"
    assert pallet.items[0].kind == "full_pallet"
    assert pallet.items[0].layers == 0
    assert any("can pallet 56x44, 50 in, 180 lb" in note for note in bundle.compact.warnings)
    assert not any("8 layers" in note or "300 lb" in note for note in bundle.compact.warnings)

    short = build_plans([OrderLine(sku, 4)])
    assert short.compact.pallets == ()
    assert any("4 unit(s) are short of one full pallet (10 per pallet)" in note for note in short.compact.warnings)


def test_half_pallet_names_stay_48_by_20_and_the_default_stays_48_by_40():
    half = Sku("ALE16", "16 oz (2HP)", 12, 10, 8, 20, cases_per_pallet=8, cases_per_layer=4)
    half_plan = build_plans([OrderLine(half, 8)])
    assert (half_plan.compact.pallets[0].length_in, half_plan.compact.pallets[0].width_in) == (48, 20)
    assert half_plan.compact.pallets[0].handling_unit == "half_pallet"

    plain = Sku("BOX", "Box 4c/p", 12, 10, 8, 20, cases_per_pallet=4, cases_per_layer=2)
    plain_plan = build_plans([OrderLine(plain, 4)])
    assert (plain_plan.compact.pallets[0].length_in, plain_plan.compact.pallets[0].width_in) == (48, 40)
    assert plain_plan.compact.pallets[0].handling_unit == "pallet"


def test_a_can_row_without_pallet_fields_still_uses_56_by_44():
    sku = replace(catalog()["CN23SV-16OZ"], pallet_length_in=None, pallet_width_in=None)
    bundle = build_plans([OrderLine(sku, CANS_PER_PALLET)])
    pallet = bundle.compact.pallets[0]
    assert (pallet.length_in, pallet.width_in, pallet.height_in, pallet.weight_lb) == (56.0, 44.0, 69.5, 300.0)
    assert pallet.items[0].kind == "full_pallet"
    assert not any("48x40" in note for note in bundle.compact.warnings)


def test_a_hint_of_48x40_does_not_shrink_a_can_pallet():
    sku = catalog()["CN23SV-16OZ"]
    bundle = build_plans([OrderLine(sku, CANS_PER_PALLET)], footprint_hint="48x40")
    assert (bundle.compact.pallets[0].length_in, bundle.compact.pallets[0].width_in) == (56.0, 44.0)


def test_missing_weight_or_size_rejects_a_can_sku_without_guessing():
    sku = catalog()["CN23SV-16OZ"]
    for field in ("weight_lb", "length_in", "width_in", "height_in"):
        bundle = build_plans([OrderLine(replace(sku, **{field: None}), CANS_PER_PALLET)])
        assert bundle.rejected
        assert bundle.compact.pallets == ()
        assert bundle.compact.handoff == ()
        assert bundle.missing_data
        assert "300" not in " ".join(bundle.missing_data)
        assert "64" not in " ".join(bundle.missing_data)

    nameless = Sku("CN12", "12oz can", None, None, None, None)
    refused = build_plans([OrderLine(nameless, 8169)])
    assert refused.rejected
    assert refused.compact.handoff == ()


def test_compact_safe_and_split_still_run_for_a_can_pallet():
    sku = catalog()["CN23BK-16OZ"]
    bundle = build_plans([OrderLine(sku, CANS_PER_PALLET)])
    assert bundle.compact.violations == ()
    assert bundle.safe.violations == ()
    assert any("split not applied; compact meets limits" in note for note in bundle.split.warnings)
    assert _specs(bundle.split) == _specs(bundle.compact)
    assert any("height cap 64 in" in note for note in bundle.safe.warnings)
    assert any("lighter tops" in note for note in bundle.safe.warnings)
