"""A person decides how to handle stacking before the order is quoted."""

import pytest

from palletquote import (
    Limits,
    OrderLine,
    Sku,
    StackingDecisionRequired,
    build_plans,
)
from palletquote.models import Pallet, PlacedItem
from palletquote.packing.validate import stacking_issues


def _mixed():
    cans = Sku("CAN24", "24-pack cans", 16, 12, 8, 24, cases_per_pallet=54, cases_per_layer=9)
    grain = Sku("GRAIN", "Specialty grain, 55 lb bag", 22, 14, 6, 55, cases_per_pallet=40, cases_per_layer=4)
    return [OrderLine(cans, 20), OrderLine(grain, 10)]


def _sku(code, **overrides):
    values = dict(
        sku=code, name=code, length_in=12.0, width_in=10.0, height_in=8.0, weight_lb=20.0,
        cases_per_pallet=10, cases_per_layer=5,
    )
    values.update(overrides)
    return Sku(**values)


# --- the review ---------------------------------------------------------------


def test_a_within_tolerance_gap_is_a_question_not_a_violation():
    bundle = build_plans(_mixed())
    assert bundle.compact.violations == ()
    review = bundle.stacking_review
    assert review.required and bundle.needs_stacking_decision
    (issue,) = review.issues
    assert (issue.level, issue.kind) == ("question", "within_tolerance")
    assert (issue.upper_sku, issue.lower_sku, issue.pallet) == ("GRAIN", "CAN24", 1)
    assert (issue.upper_lb, issue.lower_lb) == (220.0, 216.0)
    assert issue.message.startswith("pallet 1: GRAIN (220 lb) sits on slightly lighter CAN24 (216 lb)")
    assert "5 lb / 5% tolerance" in issue.message and "can carry it" in issue.message


def test_options_describe_each_plan_and_recommend_the_safe_split():
    review = build_plans(_mixed()).stacking_review
    assert [option.plan for option in review.options] == ["compact", "safe"]
    compact, safe = review.options
    assert (compact.pallets, compact.weight_lb, compact.recommended) == (1, 1030.0, False)
    assert (safe.pallets, safe.weight_lb, safe.recommended) == (2, 1030.0, True)
    assert "together" in compact.label and "lighter items ride on top" in safe.label
    assert review.recommended == "safe"


def test_a_split_that_differs_from_both_is_offered_too():
    strict = Limits(heavy_on_light_tolerance_lb=0.0, heavy_on_light_tolerance_pct=0.0)
    review = build_plans(_mixed(), strict).stacking_review
    assert [option.plan for option in review.options] == ["compact", "safe", "split"]
    compact, _, split = review.options
    assert compact.violations == 1 and split.violations == 0
    assert review.issues[0].level == "violation" and review.issues[0].kind == "heavy_on_light"


def test_an_order_with_nothing_to_check_needs_no_decision():
    bundle = build_plans([OrderLine(_sku("A"), 5)])
    assert not bundle.stacking_review.required and not bundle.needs_stacking_decision
    assert bundle.stacking_review.issues == () and bundle.stacking_review.options == ()
    assert bundle.stacking_review.recommended is None
    assert bundle.plan_for() is bundle.compact


def test_a_clear_violation_is_a_violation_level_issue():
    light = _sku("LIGHT", length_in=48, width_in=40, height_in=10, weight_lb=10, cases_per_pallet=None, cases_per_layer=1)
    heavy = _sku("HEAVY", length_in=10, width_in=10, height_in=10, weight_lb=100, cases_per_pallet=None, cases_per_layer=1)
    bundle = build_plans([OrderLine(light, 1), OrderLine(heavy, 1)])
    review = bundle.stacking_review
    assert review.required
    assert [(i.level, i.kind) for i in review.issues] == [("violation", "heavy_on_light")]
    assert review.options[0].violations == 1
    assert review.options[1].plan == "safe" and review.options[1].violations == 0


def test_a_rejected_order_has_no_review():
    bundle = build_plans([])
    assert bundle.rejected and not bundle.stacking_review.required


# --- choosing -----------------------------------------------------------------


def test_a_plan_cannot_be_taken_until_someone_chooses():
    bundle = build_plans(_mixed())
    with pytest.raises(StackingDecisionRequired) as raised:
        bundle.plan_for()
    assert "compact, safe" in str(raised.value)


def test_the_choice_selects_that_plan():
    bundle = build_plans(_mixed())
    assert bundle.plan_for("compact") is bundle.compact
    assert bundle.plan_for("safe") is bundle.safe
    assert len(bundle.plan_for("safe").pallets) == 2
    assert bundle.plan_for(bundle.stacking_review.recommended) is bundle.safe


def test_an_unknown_choice_or_a_rejected_order_is_an_error():
    bundle = build_plans(_mixed())
    with pytest.raises(ValueError):
        bundle.plan_for("cheapest")
    with pytest.raises(ValueError):
        build_plans([]).plan_for("compact")


# --- the other stacking rules -------------------------------------------------


def _item(**overrides) -> PlacedItem:
    values = dict(
        sku="S", x_in=0.0, y_in=0.0, z_in=0.0, length_in=10.0, width_in=10.0, height_in=10.0,
        weight_lb=10.0, upright_only=False, fragile=False, stackable=True, kind="case", case_count=1,
        case_length_in=10.0, case_width_in=10.0, case_height_in=10.0, cases_per_layer=1,
        original_length_in=10.0, original_width_in=10.0, original_height_in=10.0,
    )
    values.update(overrides)
    return PlacedItem(**values)


def _pallet(*items):
    return Pallet(length_in=48, width_in=40, height_in=20, weight_lb=sum(i.weight_lb for i in items),
                  freight_class="100", handling_unit="pallet", items=tuple(items))


def test_fragile_and_non_stackable_are_reported_as_violations():
    base = _item(sku="LOW", fragile=True, stackable=False, weight_lb=10)
    top = _item(sku="TOP", z_in=10.0, weight_lb=12)
    kinds = {(i.kind, i.level) for i in stacking_issues([_pallet(base, top)])}
    assert ("fragile", "violation") in kinds and ("non_stackable", "violation") in kinds


def test_one_issue_per_pair_keeps_the_largest_gap():
    base_a = _item(sku="LOW", weight_lb=100, x_in=0.0)
    base_b = _item(sku="LOW", weight_lb=98, x_in=10.0)
    top = _item(sku="TOP", z_in=10.0, weight_lb=103, length_in=20.0)
    (issue,) = stacking_issues([_pallet(base_a, base_b, top)])
    assert (issue.lower_lb, issue.upper_lb) == (98.0, 103.0)  # the larger gap of 3 and 5 lb
    heavy_gap = _item(sku="LOW", weight_lb=50, x_in=10.0)
    kinds = sorted(i.kind for i in stacking_issues([_pallet(base_a, heavy_gap, top)]))
    assert kinds == ["heavy_on_light", "within_tolerance"]  # different kinds are kept apart


def test_lighter_on_heavier_and_equal_are_fine():
    base = _item(sku="LOW", weight_lb=50)
    assert stacking_issues([_pallet(base, _item(sku="TOP", z_in=10.0, weight_lb=40))]) == ()
    assert stacking_issues([_pallet(base, _item(sku="TOP", z_in=10.0, weight_lb=50))]) == ()
