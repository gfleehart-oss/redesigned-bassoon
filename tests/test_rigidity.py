"""Per-SKU rigidity (soft, normal, rigid) sets the heavy-on-light tolerance."""

from palletquote import Limits, OrderLine, Sku, build_plans
from palletquote.models import Pallet, PlacedItem, resolve_rigidity, rigidity_problem
from palletquote.packing.validate import stacking_issues, validate_pallet


def _sku(code="S", **overrides) -> Sku:
    values = dict(sku=code, name=code, length_in=12.0, width_in=10.0, height_in=8.0, weight_lb=20.0,
                  cases_per_pallet=10, cases_per_layer=5)
    values.update(overrides)
    return Sku(**values)


def _item(**overrides) -> PlacedItem:
    values = dict(
        sku="S", x_in=0.0, y_in=0.0, z_in=0.0, length_in=10.0, width_in=10.0, height_in=10.0,
        weight_lb=10.0, upright_only=False, fragile=False, stackable=True, kind="case", case_count=1,
        case_length_in=10.0, case_width_in=10.0, case_height_in=10.0, cases_per_layer=1,
        original_length_in=10.0, original_width_in=10.0, original_height_in=10.0,
    )
    values.update(overrides)
    return PlacedItem(**values)


def _pallet(lower_lb, upper_lb, rigidity="normal", limits=None, **lower):
    base = _item(sku="LOW", weight_lb=lower_lb, rigidity=rigidity, **lower)
    top = _item(sku="TOP", z_in=10.0, weight_lb=upper_lb)
    return Pallet(length_in=48, width_in=40, height_in=20, weight_lb=lower_lb + upper_lb,
                  freight_class="100", handling_unit="pallet", items=(base, top))


def _issues(lower_lb, upper_lb, rigidity, limits=None):
    return stacking_issues([_pallet(lower_lb, upper_lb, rigidity)], limits)


# --- reading the flag ---------------------------------------------------------


def test_the_flag_defaults_to_normal_and_is_case_insensitive():
    assert resolve_rigidity(_sku()) == "normal"
    assert resolve_rigidity(_sku(rigidity=None)) == "normal"
    assert resolve_rigidity(_sku(rigidity="  ")) == "normal"
    assert resolve_rigidity(_sku(rigidity="SOFT")) == "soft"
    assert resolve_rigidity(_sku(rigidity=" Rigid ")) == "rigid"


def test_the_common_misspelling_ridgid_is_accepted():
    assert resolve_rigidity(_sku(rigidity="ridgid")) == "rigid"
    assert rigidity_problem(_sku(rigidity="ridgid")) is None


def test_an_unknown_value_is_treated_as_the_strictest_and_warned():
    sku = _sku("PAK", rigidity="sturdy")
    assert resolve_rigidity(sku) == "soft"
    assert rigidity_problem(sku) == "PAK: unknown rigidity 'sturdy'; treated as soft (use soft, normal, or rigid)"
    assert rigidity_problem(_sku()) is None and rigidity_problem(_sku(rigidity="soft")) is None


def test_default_tolerances_by_class():
    limits = Limits()
    assert limits.tolerance("soft") == (0.0, 0.0)
    assert limits.tolerance("normal") == (5.0, 5.0)
    assert limits.tolerance("rigid") == (25.0, 15.0)
    assert limits.tolerance("anything else") == (5.0, 5.0)
    custom = Limits(soft_tolerance_lb=2.0, soft_tolerance_pct=1.0, rigid_tolerance_lb=40.0, rigid_tolerance_pct=30.0)
    assert custom.tolerance("soft") == (2.0, 1.0) and custom.tolerance("rigid") == (40.0, 30.0)


# --- the lower item decides ---------------------------------------------------


def test_anything_heavier_on_a_soft_item_is_a_violation():
    (issue,) = _issues(216, 220, "soft")
    assert (issue.level, issue.kind) == ("violation", "heavy_on_light")
    assert issue.message == "pallet 1: TOP (220 lb) sits on lighter LOW (216 lb) [soft]"
    (issue,) = _issues(216, 216.5, "soft")
    assert issue.level == "violation"


def test_the_same_gap_on_a_normal_item_is_only_a_question():
    (issue,) = _issues(216, 220, "normal")
    assert (issue.level, issue.kind) == ("question", "within_tolerance")
    assert "for normal LOW" in issue.message and "5 lb / 5%" in issue.message


def test_a_rigid_item_carries_a_bigger_gap_without_any_question():
    assert _issues(100, 125, "rigid") == ()  # inside 25 lb
    assert _issues(100, 110, "rigid") == ()
    (issue,) = _issues(100, 126, "rigid")
    assert issue.level == "violation" and issue.message.endswith("[rigid]")


def test_rigid_percent_allowance_beats_the_pound_floor_on_heavy_items():
    assert _issues(400, 460, "rigid") == ()  # 15% of 400 is 60 lb
    assert _issues(400, 461, "rigid")[0].level == "violation"


def test_a_soft_class_with_a_tolerance_asks_instead_of_flagging():
    lenient = Limits(soft_tolerance_lb=5.0, soft_tolerance_pct=2.0)
    (issue,) = _issues(216, 220, "soft", lenient)
    assert issue.level == "question" and "for soft LOW" in issue.message
    assert "within the 5 lb / 2% tolerance for soft LOW" in issue.message  # the soft numbers, not normal's
    odd = Limits(soft_tolerance_lb=7.0, soft_tolerance_pct=3.0)
    assert "within the 7 lb / 3% tolerance for soft LOW" in _issues(216, 220, "soft", odd)[0].message
    assert _issues(216, 230, "soft", lenient)[0].level == "violation"


def test_the_upper_items_rigidity_does_not_matter():
    base = _item(sku="LOW", weight_lb=216)
    top = _item(sku="TOP", z_in=10.0, weight_lb=220, rigidity="soft")
    pallet = Pallet(length_in=48, width_in=40, height_in=20, weight_lb=436, freight_class="100",
                    handling_unit="pallet", items=(base, top))
    (issue,) = stacking_issues([pallet])
    assert issue.level == "question"


def test_validate_pallet_uses_the_same_class_tolerance():
    def weight_messages(rigidity, upper):
        messages = validate_pallet(_pallet(100, upper, rigidity), Limits(), height_limit=84, heavy_on_light=True)
        return [m for m in messages if m.startswith("weight:")]

    assert weight_messages("soft", 101) == ["weight: TOP (101 lb) sits on lighter LOW (100 lb) [soft]"]
    assert weight_messages("normal", 104) == []
    assert weight_messages("normal", 106) == ["weight: TOP (106 lb) sits on lighter LOW (100 lb)"]
    assert weight_messages("rigid", 125) == []
    assert weight_messages("rigid", 126) != []


def test_fragile_ignores_rigidity():
    base = _item(sku="LOW", weight_lb=100, fragile=True, rigidity="rigid")
    top = _item(sku="TOP", z_in=10.0, weight_lb=101)
    pallet = Pallet(length_in=48, width_in=40, height_in=20, weight_lb=201, freight_class="100",
                    handling_unit="pallet", items=(base, top))
    assert any(i.kind == "fragile" for i in stacking_issues([pallet]))


# --- in a plan ----------------------------------------------------------------


def _mixed(can_rigidity):
    cans = Sku("CAN24", "24-pack cans", 16, 12, 8, 24, cases_per_pallet=54, cases_per_layer=9, rigidity=can_rigidity)
    grain = Sku("GRAIN", "Specialty grain, 55 lb bag", 22, 14, 6, 55, cases_per_pallet=40, cases_per_layer=4)
    return [OrderLine(cans, 20), OrderLine(grain, 10)]


def test_grain_on_soft_cans_is_a_violation_and_offers_the_splits():
    bundle = build_plans(_mixed("soft"))
    assert bundle.compact.violations == ("pallet 1: weight: GRAIN (220 lb) sits on lighter CAN24 (216 lb) [soft]",)
    review = bundle.stacking_review
    assert review.required and review.issues[0].level == "violation"
    assert [option.plan for option in review.options] == ["compact", "safe", "split"]
    assert review.options[0].violations == 1 and review.options[2].violations == 0
    assert len(bundle.split.pallets) == 2


def test_grain_on_normal_cans_is_a_question_and_on_rigid_cans_is_silent():
    normal = build_plans(_mixed("normal"))
    assert normal.compact.violations == ()
    assert normal.stacking_review.issues[0].level == "question"
    rigid = build_plans(_mixed("rigid"))
    assert rigid.compact.violations == ()
    assert not rigid.stacking_review.required
    assert rigid.plan_for() is rigid.compact


def test_an_unknown_rigidity_is_warned_on_every_plan_and_treated_as_soft():
    bundle = build_plans(_mixed("sturdy"))
    note = "CAN24: unknown rigidity 'sturdy'; treated as soft (use soft, normal, or rigid)"
    for plan in (bundle.compact, bundle.safe, bundle.split):
        assert note in plan.warnings
    assert bundle.stacking_review.issues[0].level == "violation"


def test_a_line_that_ships_nothing_does_not_warn_about_its_rigidity():
    odd = _sku("ODD", rigidity="sturdy")
    real = _sku("REAL")
    bundle = build_plans([OrderLine(odd, 0), OrderLine(real, 5)])
    assert not any("unknown rigidity" in note for note in bundle.compact.warnings)


def test_the_flag_reaches_full_pallets_too():
    sku = _sku("FULL", rigidity="rigid", cases_per_pallet=10, cases_per_layer=5)
    bundle = build_plans([OrderLine(sku, 10)])
    (item,) = bundle.compact.pallets[0].items
    assert item.kind == "full_pallet" and item.rigidity == "rigid"
    case = build_plans([OrderLine(_sku("C", rigidity="soft"), 3)]).compact.pallets[0].items[0]
    assert case.rigidity == "soft"
