"""SKU sell rules, the order check, stacking on can pallets, and loose boxes on the WBS truck."""

from palletquote import OrderLine, Sku, build_plans
from web import sellrules
from web.wbs import loose_stragglers

from test_web import add_sku, app, fake, make_app, new_quote, page, rep, sleeps  # noqa: F401

TRAY = {"order_by": "units", "unit_name": "tray", "min_order_qty": "100", "order_multiple": "100",
        "pack_type": "bundle", "units_per_case": "100", "length_in": "29.5", "width_in": "16.6",
        "height_in": "12.5", "weight_lb": "34.7"}


def test_orders_round_up_to_the_minimum_and_multiple_never_down():
    row = {"min_order_qty": 100, "order_multiple": 100, "unit_name": "tray"}
    assert sellrules.round_order(row, 250)[0] == 300
    assert sellrules.round_order(row, 3)[0] == 100
    assert sellrules.round_order(row, 300) == (300, "")
    assert sellrules.round_order({}, 250) == (250, "")


def test_a_bare_quantity_on_a_unit_sku_is_units_and_rounds_up(rep):
    add_sku(rep, "TRAY", **TRAY)
    new_quote(rep, lines="TRAY 250")
    html = page(rep, "/quotes/1")
    assert "300 units" in html and "3 bundles" in html and "rounded up to 300" in html


def test_packs_can_still_be_typed(rep):
    add_sku(rep, "TRAY", **TRAY)
    new_quote(rep, lines="TRAY 3 packs")
    html = page(rep, "/quotes/1")
    assert "3 bundles" in html and "rounded" not in html


def test_a_partial_pack_ships_only_when_the_sku_allows_it(rep):
    add_sku(rep, "TRAY", **{**TRAY, "order_multiple": "50"})
    new_quote(rep, lines="TRAY 250")
    assert "not an even number" in page(rep, "/quotes/1")
    add_sku(rep, "TRAY", **{**TRAY, "order_multiple": "50", "partial_pack_ok": "1"})
    html = page(rep, "/quotes/1")
    assert "2 full bundles + 50 loose" in html and "confirm the box size" in html


def _order():
    can = Sku("CAN", "can", 56, 44, 64, 300, cases_per_pallet=1, cases_per_layer=1, units_per_case=1200,
              nmfc_class="250", pallet_length_in=56, pallet_width_in=44)
    box = Sku("BOX", "box", 24, 11, 17, 24.5, orientation="yaw_only")
    return build_plans([OrderLine(can, 1200), OrderLine(box, 4)])


def test_other_goods_ride_on_top_of_a_can_pallet_up_to_92_inches():
    bundle = _order()
    for plan in (bundle.compact, bundle.safe):
        assert len(plan.pallets) == 1
        assert plan.pallets[0].height_in == 86.5
        assert plan.violations == ()


def test_up_to_two_boxes_and_50_lb_ride_loose():
    box = Sku("BOX", "box", 24, 11, 17, 24.5)
    big = Sku("BIG", "big", 48, 40, 50, 500, cases_per_pallet=1, cases_per_layer=1)
    plan = build_plans([OrderLine(big, 1), OrderLine(box, 2)]).compact
    kept, boxes, pounds = loose_stragglers(plan)
    assert (len(plan.pallets), len(kept.pallets), boxes, pounds) == (2, 1, 2, 49.0)
    three = build_plans([OrderLine(big, 1), OrderLine(box, 3)]).compact
    assert loose_stragglers(three)[1] == 0
    alone = build_plans([OrderLine(box, 1)]).compact
    assert loose_stragglers(alone)[1] == 0  # the only pallet still pays
