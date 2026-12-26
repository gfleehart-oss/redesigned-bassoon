"""Synthetic orders: full pallets, layers, mixed loads, flags, and rejection."""

from dataclasses import replace

from palletquote.models import Limits, OrderLine, Sku
from palletquote.packing.classify import suggest_class
from palletquote.packing.plans import build_plans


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


def test_one_sku_full_pallet_is_not_packed_as_cases():
    sku = _sku("ALE", name="Widget 112c/p", cases_per_pallet=None, cases_per_layer=16)
    bundle = build_plans([OrderLine(sku, 112)], accessorials=("lift_gate",))
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 1
    pallet = bundle.compact.pallets[0]
    assert pallet.full_single_sku
    assert len(pallet.items) == 1
    assert pallet.items[0].kind == "full_pallet"
    assert pallet.items[0].case_count == 112
    assert (pallet.length_in, pallet.width_in, pallet.height_in) == (48, 40, 56)
    assert pallet.weight_lb == 2240
    assert pallet.handling_unit == "pallet"
    assert pallet.freight_class
    assert bundle.compact.violations == ()
    assert len(bundle.compact.handoff) == 1
    handoff = bundle.compact.handoff[0]
    assert handoff.freight_class == pallet.freight_class
    assert handoff.accessorials == ("lift_gate",)
    assert handoff.weight_lb == 2240
    assert any("parsed from name" in note for note in bundle.compact.warnings)
    assert any("48x40" in note for note in bundle.compact.warnings)


def test_remainder_becomes_layers_and_loose_cases():
    sku = _sku("ALE", name="Widget 112c/p", cases_per_pallet=None, cases_per_layer=16)
    bundle = build_plans([OrderLine(sku, 112 + 16 + 3)])
    kinds = [item.kind for pallet in bundle.compact.pallets for item in pallet.items]
    assert kinds.count("full_pallet") == 1
    assert kinds.count("layer") == 1
    assert kinds.count("case") == 3
    full = next(pallet for pallet in bundle.compact.pallets if pallet.full_single_sku)
    assert full.items[0].case_count == 112
    layer = next(item for pallet in bundle.compact.pallets for item in pallet.items if item.kind == "layer")
    assert layer.case_count == 16
    assert len(bundle.compact.pallets) == 2


def test_mixed_order_shares_one_pallet():
    ale = _sku("ALE", name="Ale 20c/p", cases_per_pallet=None, cases_per_layer=8, weight_lb=15)
    lager = _sku("LAGER", name="Lager 20c/p", cases_per_pallet=None, cases_per_layer=8, weight_lb=18)
    bundle = build_plans([OrderLine(ale, 3), OrderLine(lager, 3)])
    assert len(bundle.compact.pallets) == 1
    pallet = bundle.compact.pallets[0]
    assert not pallet.full_single_sku
    assert {item.sku for item in pallet.items} == {"ALE", "LAGER"}
    assert len(bundle.compact.handoff) == 1


def test_upright_case_is_not_rotated_to_make_it_fit():
    sku = _sku(
        "UP",
        name="Tall 10c/p",
        cases_per_pallet=None,
        cases_per_layer=1,
        length_in=50,
        width_in=10,
        height_in=10,
        weight_lb=10,
        upright_only=True,
    )
    bundle = build_plans([OrderLine(sku, 1)])
    item = bundle.compact.pallets[0].items[0]
    assert item.upright_only
    assert item.height_in == 10
    assert item.length_in == 50
    assert item.original_height_in == 10
    assert any("overhang" in message for message in bundle.compact.violations)


def test_fragile_load_does_not_put_the_heavy_case_on_top():
    fragile = _sku(
        "FRAG",
        name="Glass 10c/p",
        cases_per_pallet=None,
        cases_per_layer=1,
        length_in=48,
        width_in=40,
        height_in=10,
        weight_lb=5,
        fragile=True,
    )
    heavy = _sku(
        "HEAVY",
        name="Keg 10c/p",
        cases_per_pallet=None,
        cases_per_layer=1,
        length_in=20,
        width_in=20,
        height_in=10,
        weight_lb=80,
    )
    bundle = build_plans([OrderLine(fragile, 1), OrderLine(heavy, 1)])
    assert len(bundle.compact.pallets) == 2
    assert not any("fragile:" in message for message in bundle.compact.violations)
    for pallet in bundle.compact.pallets:
        for item in pallet.items:
            if item.sku != "HEAVY":
                continue
            below = [other for other in pallet.items if other.z_in + other.height_in == item.z_in]
            assert not any(other.fragile and other.weight_lb < item.weight_lb for other in below)


def test_safe_plan_keeps_lighter_items_on_top_and_stacks_lower():
    light = _sku(
        "LIGHT",
        name="Light 10c/p",
        cases_per_pallet=None,
        cases_per_layer=1,
        length_in=48,
        width_in=40,
        height_in=10,
        weight_lb=10,
    )
    heavy = _sku(
        "HEAVY",
        name="Heavy 10c/p",
        cases_per_pallet=None,
        cases_per_layer=1,
        length_in=10,
        width_in=10,
        height_in=10,
        weight_lb=100,
    )
    bundle = build_plans([OrderLine(light, 1), OrderLine(heavy, 1)])
    assert len(bundle.compact.pallets) == 1
    compact_items = bundle.compact.pallets[0].items
    heavy_item = next(item for item in compact_items if item.sku == "HEAVY")
    light_item = next(item for item in compact_items if item.sku == "LIGHT")
    assert heavy_item.z_in > light_item.z_in
    assert any(
        message.startswith("pallet 1: weight: HEAVY (100 lb) sits on lighter LIGHT (10 lb)")
        for message in bundle.compact.violations
    )
    assert not any("sits on lighter" in message for message in bundle.safe.violations)
    assert len(bundle.safe.pallets) == 2
    assert any("lighter tops" in note for note in bundle.safe.warnings)

    tall = _sku("TALL", height_in=36, cases_per_pallet=8, cases_per_layer=4, weight_lb=20)
    tall_plans = build_plans([OrderLine(tall, 8)])
    assert len(tall_plans.compact.pallets) == 1
    assert tall_plans.compact.pallets[0].height_in == 72
    assert len(tall_plans.safe.pallets) == 2
    assert all(pallet.height_in <= 64 for pallet in tall_plans.safe.pallets)


def test_zero_weight_rejects_the_order_with_no_class_or_handoff():
    sku = _sku("EMPTY", weight_lb=0)
    bundle = build_plans([OrderLine(sku, 10), OrderLine(_sku("GOOD"), 4)])
    assert bundle.rejected
    assert bundle.missing_data == ("EMPTY: missing weight",)
    for plan in (bundle.compact, bundle.safe, bundle.split):
        assert plan.pallets == ()
        assert plan.handoff == ()
        assert any("no class" in note for note in plan.warnings)


def test_missing_dimension_is_rejected():
    sku = _sku("NODIM", length_in=None)
    bundle = build_plans([OrderLine(sku, 2)])
    assert bundle.missing_data == ("NODIM: missing length",)
    assert bundle.compact.handoff == ()


def test_derived_cases_per_layer_is_warned():
    sku = _sku("BOX", name="Box 10c/p", cases_per_pallet=None, cases_per_layer=None)
    bundle = build_plans([OrderLine(sku, 1)])
    assert any("cases_per_layer derived as 16" in note for note in bundle.compact.warnings)


def test_wide_footprint_only_from_sku_or_history():
    standard = build_plans([OrderLine(_sku("STD", cases_per_pallet=4, cases_per_layer=2), 4)])
    assert standard.compact.pallets[0].length_in == 48
    assert standard.compact.pallets[0].width_in == 40

    wide = _sku("WIDE", cases_per_pallet=4, cases_per_layer=2, pallet_length_in=56, pallet_width_in=44)
    from_sku = build_plans([OrderLine(wide, 4)])
    assert (from_sku.compact.pallets[0].length_in, from_sku.compact.pallets[0].width_in) == (56, 44)

    hinted = build_plans(
        [OrderLine(_sku("HINT", cases_per_pallet=4, cases_per_layer=2), 4)],
        footprint_hint="56x44",
    )
    assert (hinted.compact.pallets[0].length_in, hinted.compact.pallets[0].width_in) == (56, 44)


def test_nmfc_override_wins_on_the_pallet():
    sku = _sku(
        "NMFC",
        name="Rated 10c/p",
        cases_per_pallet=None,
        cases_per_layer=1,
        length_in=12,
        width_in=12,
        height_in=12,
        weight_lb=100,
        nmfc_class="70",
    )
    bundle = build_plans([OrderLine(sku, 1)])
    assert bundle.compact.pallets[0].freight_class == "70"
    assert bundle.compact.handoff[0].freight_class == "70"


def test_split_breaks_an_overweight_full_pallet():
    sku = _sku("HEAVY", weight_lb=200, cases_per_pallet=10, cases_per_layer=10, height_in=8)
    bundle = build_plans([OrderLine(sku, 10)], limits=Limits(max_weight_lb=1000))
    assert len(bundle.compact.pallets) == 1
    assert bundle.compact.pallets[0].full_single_sku
    assert bundle.compact.pallets[0].weight_lb == 2000
    assert any(message.startswith("pallet 1: weight:") for message in bundle.compact.violations)
    assert len(bundle.split.pallets) == 2
    assert all(pallet.weight_lb <= 1000 for pallet in bundle.split.pallets)
    assert not any("weight:" in message for message in bundle.split.violations)
    assert any("split reduced" in note for note in bundle.split.warnings)


def test_default_orientation_does_not_tip_onto_a_side():
    sku = _sku(
        "TIP",
        length_in=24,
        width_in=16,
        height_in=30,
        weight_lb=10,
        cases_per_pallet=10,
        cases_per_layer=5,
    )
    limits = Limits(max_height_in=20, upper_height_in=20, safe_height_in=20)
    upright = build_plans([OrderLine(sku, 1)], limits=limits)
    item = upright.compact.pallets[0].items[0]
    assert item.orientation == "yaw_only"
    assert item.height_in == 30
    assert any("does not fit" in note for note in upright.compact.warnings)

    tipped = build_plans([OrderLine(replace(sku, orientation="any"), 1)], limits=limits)
    placed = tipped.compact.pallets[0].items[0]
    assert placed.orientation == "any"
    assert placed.height_in == 16
    assert placed.original_height_in == 30
    assert not any("height:" in message for message in tipped.compact.violations)


def test_half_pallet_name_uses_a_48_by_20_footprint():
    sku = _sku(
        "ALE16",
        name="lager (2HP)",
        cases_per_pallet=8,
        cases_per_layer=4,
        length_in=12,
        width_in=10,
        height_in=8,
        weight_lb=20,
    )
    bundle = build_plans([OrderLine(sku, 16)])
    assert len(bundle.compact.pallets) == 2
    assert all(pallet.handling_unit == "half_pallet" for pallet in bundle.compact.pallets)
    assert all((pallet.length_in, pallet.width_in) == (48, 20) for pallet in bundle.compact.pallets)
    assert all(pallet.full_single_sku for pallet in bundle.compact.pallets)
    assert all(record.handling_unit == "half_pallet" for record in bundle.compact.handoff)
    assert any("half pallet footprint 48x20" in note for note in bundle.compact.warnings)
    assert any("half pallet count parsed from name: 2" in note for note in bundle.compact.warnings)


def test_tare_moves_class_one_step_and_deck_adds_to_billed_height():
    goods = 166.6667
    sku = _sku(
        "CUBE",
        length_in=48,
        width_in=40,
        height_in=60,
        weight_lb=goods,
        cases_per_pallet=1,
        cases_per_layer=1,
    )
    bare = build_plans([OrderLine(sku, 1)])
    assert bare.compact.pallets[0].freight_class == "300"
    assert bare.compact.pallets[0].height_in == 60
    assert bare.compact.pallets[0].weight_lb == goods

    billed = build_plans([OrderLine(sku, 1)], limits=Limits(pallet_tare_lb=45))
    pallet = billed.compact.pallets[0]
    assert pallet.weight_lb == round(goods + 45, 6)
    assert pallet.height_in == 60
    assert pallet.freight_class == "250"
    assert suggest_class(pallet.weight_lb, 48, 40, 60) == "250"
    assert any("pallet tare 45 lb" in note for note in billed.compact.warnings)

    with_deck = build_plans([OrderLine(sku, 1)], limits=Limits(deck_height_in=6))
    decked = with_deck.compact.pallets[0]
    assert decked.height_in == 66
    assert decked.weight_lb == goods
    assert decked.freight_class == suggest_class(goods, 48, 40, 66)
    assert any("deck height 6 in" in note for note in with_deck.compact.warnings)


def test_split_breaks_a_stack_above_the_upper_height():
    sku = _sku("TALL", height_in=48, cases_per_pallet=2, cases_per_layer=1, weight_lb=10, length_in=20, width_in=20)
    bundle = build_plans([OrderLine(sku, 2)])
    assert bundle.compact.pallets[0].height_in == 96
    assert any("height:" in message for message in bundle.compact.violations)
    assert len(bundle.split.pallets) == 2
    assert all(pallet.height_in <= 84 for pallet in bundle.split.pallets)
    assert not any("height:" in message for message in bundle.split.violations)
