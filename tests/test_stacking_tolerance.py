"""A heavier item on a lighter one is a violation only beyond a small tolerance."""

from palletquote.models import Limits, OrderLine, Pallet, PlacedItem, Sku
from palletquote.packing.plans import build_plans
from palletquote.packing.validate import validate_pallet


def _item(**overrides) -> PlacedItem:
    values = dict(
        sku="S", x_in=0.0, y_in=0.0, z_in=0.0, length_in=10.0, width_in=10.0, height_in=10.0,
        weight_lb=10.0, upright_only=False, fragile=False, stackable=True, kind="case", case_count=1,
        case_length_in=10.0, case_width_in=10.0, case_height_in=10.0, cases_per_layer=1,
        original_length_in=10.0, original_width_in=10.0, original_height_in=10.0,
    )
    values.update(overrides)
    return PlacedItem(**values)


def _stack(lower_lb, upper_lb, **lower_overrides):
    base = _item(sku="LOW", weight_lb=lower_lb, **lower_overrides)
    top = _item(sku="TOP", z_in=10.0, weight_lb=upper_lb)
    pallet = Pallet(
        length_in=48, width_in=40, height_in=20, weight_lb=lower_lb + upper_lb,
        freight_class="100", handling_unit="pallet", items=(base, top),
    )
    return pallet


def _weight_messages(lower, upper, limits=None, **lower_overrides):
    pallet = _stack(lower, upper, **lower_overrides)
    messages = validate_pallet(pallet, limits or Limits(), height_limit=84, heavy_on_light=True)
    return [m for m in messages if m.startswith("weight:")]


def test_a_gap_inside_the_tolerance_is_not_a_violation():
    assert _weight_messages(216, 220) == []  # 4 lb, 1.9%: the mixed order that started this


def test_a_gap_beyond_the_tolerance_is_a_violation():
    messages = _weight_messages(10, 100)
    assert messages == ["weight: TOP (100 lb) sits on lighter LOW (10 lb)"]


def test_the_pound_allowance_edge():
    assert _weight_messages(20, 25) == []  # exactly 5 lb
    assert _weight_messages(20, 25.5) != []


def test_the_percent_allowance_edge_applies_to_the_lighter_weight():
    assert _weight_messages(400, 420) == []  # exactly 5% of 400
    assert _weight_messages(400, 421) != []


def test_the_larger_allowance_wins():
    # 5% of 1000 is 50 lb, more than the 5 lb floor.
    assert _weight_messages(1000, 1049) == []
    assert _weight_messages(1000, 1051) != []


def test_zero_tolerance_restores_the_strict_rule():
    strict = Limits(heavy_on_light_tolerance_lb=0.0, heavy_on_light_tolerance_pct=0.0)
    assert _weight_messages(216, 220, strict) != []
    assert _weight_messages(216, 216.0000001, strict) == []  # float noise is still ignored


def test_each_allowance_can_be_set_on_its_own():
    only_lb = Limits(heavy_on_light_tolerance_lb=10.0, heavy_on_light_tolerance_pct=0.0)
    assert _weight_messages(100, 110, only_lb) == []
    assert _weight_messages(100, 111, only_lb) != []
    only_pct = Limits(heavy_on_light_tolerance_lb=0.0, heavy_on_light_tolerance_pct=20.0)
    assert _weight_messages(100, 120, only_pct) == []
    assert _weight_messages(100, 121, only_pct) != []


def test_the_fragile_rule_never_gets_the_tolerance():
    messages = validate_pallet(_stack(216, 220, fragile=True), Limits(), height_limit=84, heavy_on_light=True)
    assert any(m.startswith("fragile:") for m in messages)


def test_the_check_is_still_off_when_heavy_on_light_is_not_requested():
    messages = validate_pallet(_stack(10, 100), Limits(), height_limit=84)
    assert not any(m.startswith("weight:") for m in messages)


# --- in a plan ----------------------------------------------------------------


def _mixed():
    cans = Sku("CAN24", "24-pack cans", 16, 12, 8, 24, cases_per_pallet=54, cases_per_layer=9)
    grain = Sku("GRAIN", "Specialty grain, 55 lb bag", 22, 14, 6, 55, cases_per_pallet=40, cases_per_layer=4)
    return [OrderLine(cans, 20), OrderLine(grain, 10)]


def test_the_mixed_order_no_longer_flags_a_220_lb_layer_on_a_216_lb_layer():
    bundle = build_plans(_mixed())
    assert bundle.compact.violations == ()
    assert len(bundle.compact.pallets) == 1
    # Nothing to improve, so split is compact.
    assert bundle.split.pallets == bundle.compact.pallets
    # The safe plan still keeps lighter items on top and so still uses two pallets.
    assert len(bundle.safe.pallets) == 2


def test_strict_limits_bring_the_old_violation_back():
    strict = Limits(heavy_on_light_tolerance_lb=0.0, heavy_on_light_tolerance_pct=0.0)
    bundle = build_plans(_mixed(), strict)
    assert bundle.compact.violations == ("pallet 1: weight: GRAIN (220 lb) sits on lighter CAN24 (216 lb)",)
    assert len(bundle.split.pallets) == 2
    assert bundle.split.violations == ()
