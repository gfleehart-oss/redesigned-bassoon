"""Stray units that do not fill a case are repacked into an estimated box."""

from palletquote.models import OrderLine, Sku
from palletquote.packing.plans import build_plans
from palletquote.packing.repack import RepackSettings, estimate_box


def _sku(code="PACK", **overrides) -> Sku:
    # A 24-pack: 16x12x8 in, 24 lb, so one unit is 1 lb and 64 cubic inches.
    values = dict(
        sku=code,
        name=code,
        length_in=16.0,
        width_in=12.0,
        height_in=8.0,
        weight_lb=24.0,
        units_per_case=24,
        cases_per_pallet=54,
        cases_per_layer=9,
    )
    values.update(overrides)
    return Sku(**values)


def _items(bundle, plan="compact"):
    return [item for pallet in getattr(bundle, plan).pallets for item in pallet.items]


# --- the estimate ------------------------------------------------------------


def test_no_box_for_zero_units_or_a_single_unit_case():
    assert estimate_box(_sku(), 0) is None
    assert estimate_box(_sku(units_per_case=1), 3) is None


def test_few_units_get_a_box_smaller_than_the_case():
    box = estimate_box(_sku(), 5)
    assert box.source == "estimated box"
    assert (box.length_in, box.width_in, box.height_in) == (14.0, 6.0, 10.0)
    assert box.units == 5
    assert box.unit_weight_lb == 1.0
    assert box.weight_lb == 6.0  # 5 units at 1 lb, plus 1 lb box and packing


def test_a_box_as_big_as_the_case_is_replaced_by_the_case():
    box = estimate_box(_sku(), 20)
    assert box.source == "original case"
    assert (box.length_in, box.width_in, box.height_in) == (16.0, 12.0, 8.0)
    assert box.weight_lb == 21.0


def test_the_original_case_keeps_its_axes_when_the_sku_cannot_turn():
    sku = _sku(
        length_in=40.0,
        width_in=48.0,
        height_in=8.0,
        upright_only=True,
        pallet_length_in=40.0,
        pallet_width_in=48.0,
        cases_per_pallet=4,
        cases_per_layer=1,
    )
    box = estimate_box(sku, 5)
    assert box.source == "original case"
    assert (box.length_in, box.width_in, box.height_in) == (40.0, 48.0, 8.0)
    bundle = build_plans([OrderLine(sku, 5)])
    assert not bundle.rejected
    (item,) = _items(bundle)
    assert item.kind == "repack"
    assert (item.length_in, item.width_in) == (40.0, 48.0)
    assert bundle.compact.violations == ()


def test_every_estimate_holds_its_units_and_never_exceeds_the_case():
    sku = _sku()
    settings = RepackSettings()
    pad = 2 * settings.padding_in
    case_volume = 16 * 12 * 8
    previous_weight = 0.0
    for units in range(1, 24):
        box = estimate_box(sku, units, settings)
        volume = box.length_in * box.width_in * box.height_in
        assert volume <= case_volume
        if box.source == "original case":
            # The units came out of this case, so it always holds them.
            assert (box.length_in, box.width_in, box.height_in) == (16.0, 12.0, 8.0)
        else:
            assert volume >= (case_volume / 24) * units * (1 + settings.airspace_pct) - 1e-6
            floor = sorted((16 * units / 24 + pad, 12 + pad), reverse=True)
            assert box.length_in >= floor[0] - 1e-9 and box.width_in >= floor[1] - 1e-9
            assert box.height_in >= 8 + pad
        assert box.weight_lb == round(units * 1.0 + settings.box_tare_lb, 6)
        assert box.weight_lb > previous_weight
        previous_weight = box.weight_lb


def test_the_catalog_and_the_padding_are_honored():
    only_one = RepackSettings(boxes=((14.0, 8.0, 10.0),))
    box = estimate_box(_sku(), 5, only_one)
    assert (box.length_in, box.width_in, box.height_in) == (14.0, 8.0, 10.0)
    snug = estimate_box(_sku(), 5, RepackSettings(padding_in=0.0))
    padded = estimate_box(_sku(), 5, RepackSettings(padding_in=2.0))
    assert snug.length_in * snug.width_in * snug.height_in <= 14 * 6 * 10
    assert padded.length_in * padded.width_in * padded.height_in >= 14 * 6 * 10


def test_airspace_and_tare_change_the_estimate():
    airy = estimate_box(_sku(), 5, RepackSettings(airspace_pct=10.0))
    assert airy.source == "original case"
    heavy_box = estimate_box(_sku(), 5, RepackSettings(box_tare_lb=4.0))
    assert heavy_box.weight_lb == 9.0


def test_unit_weight_comes_from_the_case_weight_over_units_per_case():
    box = estimate_box(_sku(weight_lb=36.0, units_per_case=12, length_in=12.0, width_in=10.0), 4)
    assert box.unit_weight_lb == 3.0
    assert box.weight_lb == 13.0


# --- in a plan ---------------------------------------------------------------


def test_a_units_only_order_ships_one_repacked_box():
    bundle = build_plans([OrderLine(_sku(), 5)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 1
    pallet = bundle.compact.pallets[0]
    (item,) = pallet.items
    assert item.kind == "repack"
    assert item.units == 5
    assert (item.length_in, item.width_in, item.height_in) == (14.0, 6.0, 10.0)
    assert pallet.weight_lb == 6.0
    assert pallet.freight_class
    assert len(bundle.compact.handoff) == 1
    assert bundle.compact.handoff[0].weight_lb == 6.0
    note = next(n for n in bundle.compact.warnings if "stray" in n)
    assert "14x6x10 in estimated box" in note
    assert "confirm box size" in note


def test_stray_units_ride_with_whole_cases():
    bundle = build_plans([OrderLine(_sku(), 24 * 3 + 7)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 1
    kinds = sorted(item.kind for item in _items(bundle))
    assert kinds == ["case", "case", "case", "repack"]
    repack = next(item for item in _items(bundle) if item.kind == "repack")
    assert repack.units == 7
    expected = 3 * 24 + repack.weight_lb
    assert bundle.compact.pallets[0].weight_lb == expected
    for plan in (bundle.compact, bundle.safe, bundle.split):
        assert plan.violations == ()


def test_stray_units_from_several_lines_of_one_sku_add_up():
    # 5 + 20 units is one whole case and one stray unit, not two dropped partials.
    bundle = build_plans([OrderLine(_sku(), 5), OrderLine(_sku(), 20)])
    items = _items(bundle)
    assert sorted(item.kind for item in items) == ["case", "repack"]
    assert next(item for item in items if item.kind == "repack").units == 1


def test_each_sku_gets_its_own_box():
    bundle = build_plans([OrderLine(_sku("A"), 5), OrderLine(_sku("B"), 7)])
    repacks = [item for item in _items(bundle) if item.kind == "repack"]
    assert sorted((item.sku, item.units) for item in repacks) == [("A", 5), ("B", 7)]


def test_no_stray_units_means_no_box():
    bundle = build_plans([OrderLine(_sku(), 24 * 3)])
    assert not any(item.kind == "repack" for item in _items(bundle))
    assert not any("stray" in note for note in bundle.compact.warnings)


def test_whole_case_quantities_are_unchanged_for_single_unit_cases():
    sku = _sku(units_per_case=1, cases_per_layer=9)
    bundle = build_plans([OrderLine(sku, 4)])
    assert [item.kind for item in _items(bundle)] == ["case"] * 4


def test_settings_reach_the_plan():
    bundle = build_plans([OrderLine(_sku(), 5)], repack=RepackSettings(box_tare_lb=5.0))
    assert bundle.compact.pallets[0].weight_lb == 10.0


def test_an_upright_sku_keeps_its_repacked_box_upright():
    bundle = build_plans([OrderLine(_sku(upright_only=True), 5)])
    (item,) = _items(bundle)
    assert item.kind == "repack"
    assert item.upright_only
    assert item.height_in == 10.0
    assert bundle.compact.violations == ()


def test_a_fragile_sku_is_never_loaded_under_something_heavier():
    sku = _sku(fragile=True, weight_lb=60.0, units_per_case=12, length_in=14.0, width_in=10.0, cases_per_layer=12)
    bundle = build_plans([OrderLine(sku, 12 * 20 + 5)])
    for plan in (bundle.compact, bundle.safe, bundle.split):
        assert not any("fragile" in message for message in plan.violations)


def test_a_zero_quantity_order_is_still_rejected():
    bundle = build_plans([OrderLine(_sku(), 0)])
    assert bundle.rejected
    assert "nothing to ship" in bundle.input_errors[0]
