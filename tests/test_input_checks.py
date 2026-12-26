"""Impossible layer counts, split vs compact limits, and unusable orders."""

from palletquote.models import OrderLine, Sku
from palletquote.packing.layers import layer_count_errors, max_cases_by_area
from palletquote.packing.plans import build_plans, input_errors


def _sku(code, **overrides) -> Sku:
    values = dict(
        sku=code,
        name=code,
        length_in=12.0,
        width_in=10.0,
        height_in=8.0,
        weight_lb=20.0,
        cases_per_pallet=10,
        cases_per_layer=5,
    )
    values.update(overrides)
    return Sku(**values)


def _assert_rejected_empty(bundle):
    assert bundle.rejected
    for plan in (bundle.compact, bundle.safe, bundle.split):
        assert plan.pallets == ()
        assert plan.handoff == ()
        assert plan.violations == ()


# --- cases_per_layer that cannot fit ---------------------------------------


def test_impossible_cases_per_layer_rejects_the_order():
    sku = _sku("OVER", weight_lb=5.0, cases_per_pallet=400, cases_per_layer=100)
    bundle = build_plans([OrderLine(sku, 150)])
    _assert_rejected_empty(bundle)
    assert bundle.missing_data == ()
    assert len(bundle.input_errors) == 1
    assert "cases_per_layer 100 cannot fit" in bundle.input_errors[0]
    assert "at most 16 case footprints" in bundle.input_errors[0]


def test_area_bound_follows_orientation():
    yaw = _sku("YAW")
    anyway = _sku("ANY", orientation="any")
    assert max_cases_by_area(yaw, 48, 40) == 16
    assert max_cases_by_area(anyway, 48, 40) == 24


def test_supplied_layer_above_the_bound_is_rejected_for_yaw_only_but_not_for_any():
    yaw = _sku("YAW", cases_per_pallet=400, cases_per_layer=20)
    tippable = _sku("ANY", cases_per_pallet=400, cases_per_layer=20, orientation="any")
    assert layer_count_errors([OrderLine(yaw, 20)])
    assert layer_count_errors([OrderLine(tippable, 20)]) == []


def test_layer_count_between_grid_and_area_bound_is_kept_and_warned():
    # 15x11 cases: a simple grid fits 9, area allows 11. A pinwheel can hold 10.
    sku = _sku("PINWHEEL", length_in=15.0, width_in=11.0, cases_per_pallet=100, cases_per_layer=10)
    bundle = build_plans([OrderLine(sku, 10)])
    assert not bundle.rejected
    assert any("above the 9 a simple grid" in note for note in bundle.compact.warnings)
    layer = bundle.compact.pallets[0].items[0]
    assert layer.kind == "layer"
    assert layer.case_count == 10
    # The layer is sized as the whole footprint, never as one 15x11 case.
    assert (layer.length_in, layer.width_in, layer.height_in) == (48.0, 40.0, 8.0)


def test_layer_count_within_the_grid_is_not_warned():
    sku = _sku("GRID", cases_per_pallet=100, cases_per_layer=16)
    bundle = build_plans([OrderLine(sku, 20)])
    assert not bundle.rejected
    assert not any("simple grid" in note for note in bundle.compact.warnings)


def test_layer_count_is_not_checked_for_a_line_that_ships_nothing():
    sku = _sku("OVER", cases_per_pallet=400, cases_per_layer=100)
    real = _sku("REAL")
    bundle = build_plans([OrderLine(sku, 0), OrderLine(real, 5)])
    assert not bundle.rejected


# --- split must agree with compact when it is the compact plan --------------


def test_split_matches_compact_for_a_stack_in_the_upper_band():
    # 8 layers of 11 in is 88 in: above 84, inside the 92 in upper end.
    sku = _sku("TALL", height_in=11.0, cases_per_pallet=64, cases_per_layer=8)
    bundle = build_plans([OrderLine(sku, 64)])
    assert bundle.compact.pallets[0].height_in == 88
    assert bundle.compact.violations == ()
    assert bundle.split.pallets == bundle.compact.pallets
    assert bundle.split.violations == ()
    assert any("compact meets limits" in note for note in bundle.split.warnings)
    assert any("upper end" in note for note in bundle.split.warnings)


def test_split_keeps_compact_violations_when_it_cannot_improve():
    tall = _sku("TALL", height_in=11.0, cases_per_pallet=64, cases_per_layer=8)
    heavy = _sku("HEAVY", weight_lb=3000.0, cases_per_pallet=1000, cases_per_layer=5)
    bundle = build_plans([OrderLine(tall, 64), OrderLine(heavy, 1)])
    assert bundle.compact.violations
    assert any("did not reduce" in note for note in bundle.split.warnings)
    assert bundle.split.pallets == bundle.compact.pallets
    assert bundle.split.violations == bundle.compact.violations


def test_an_applied_split_is_still_held_to_84_inches():
    tall = _sku("TALL", height_in=11.0, cases_per_pallet=96, cases_per_layer=8)
    bundle = build_plans([OrderLine(tall, 96)])  # 12 layers, 132 in
    assert bundle.compact.violations
    assert any("split reduced" in note for note in bundle.split.warnings)
    assert all(pallet.height_in <= 84 for pallet in bundle.split.pallets)
    assert bundle.split.violations == ()


# --- orders that cannot be planned ------------------------------------------


def test_order_with_no_lines_is_rejected():
    bundle = build_plans([])
    _assert_rejected_empty(bundle)
    assert bundle.input_errors == ("order has no lines",)


def test_zero_quantity_order_is_rejected():
    bundle = build_plans([OrderLine(_sku("A"), 0)])
    _assert_rejected_empty(bundle)
    assert "nothing to ship" in bundle.input_errors[0]


def test_negative_quantity_is_rejected_even_beside_a_good_line():
    bundle = build_plans([OrderLine(_sku("A"), 5), OrderLine(_sku("B"), -3)])
    _assert_rejected_empty(bundle)
    assert bundle.input_errors == ("B: quantity -3 is negative",)


def test_missing_quantity_is_rejected():
    bundle = build_plans([OrderLine(_sku("A"), None)])
    _assert_rejected_empty(bundle)
    assert bundle.input_errors == ("A: quantity is missing",)


def test_units_that_never_fill_a_case_are_planned_as_a_repacked_box():
    sku = _sku("PACK", units_per_case=12, cases_per_pallet=50, cases_per_layer=5)
    bundle = build_plans([OrderLine(sku, 5)])
    assert not bundle.rejected
    kinds = [item.kind for pallet in bundle.compact.pallets for item in pallet.items]
    assert kinds == ["repack"]
    assert any("5 stray unit(s)" in note for note in bundle.compact.warnings)


def test_a_zero_line_beside_a_real_line_is_fine():
    bundle = build_plans([OrderLine(_sku("A"), 5), OrderLine(_sku("B"), 0)])
    assert not bundle.rejected
    assert bundle.input_errors == ()
    assert len(bundle.compact.pallets) == 1


def test_missing_data_still_wins_over_input_errors():
    bad = _sku("BAD", weight_lb=None)
    bundle = build_plans([OrderLine(bad, 0)])
    assert bundle.rejected
    assert bundle.missing_data == ("BAD: missing weight",)
    assert bundle.input_errors == ()


def test_input_errors_is_empty_for_a_normal_order():
    assert input_errors([OrderLine(_sku("A"), 5)]) == []
