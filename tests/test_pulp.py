"""Pulp inserts, boxes, and sets: a share of a full pallet (Greg 2026-12-14)."""

from __future__ import annotations

import pytest

from palletquote import OrderLine, Sku, build_plans
from tests.test_web import (  # noqa: F401 - fixtures
    add_sku, app, fake, make_app, new_quote, page, rep, sleeps,
)
from web import sets
from web.skus import clean_sku


def share(code="INSERT-PULP-1SVP-1", weight=0.217, per=1500):
    return Sku(sku=code, length_in=48, width_in=40, height_in=97, weight_lb=weight,
               cases_per_pallet=per, pallet_share=True)


def plan(*lines):
    return build_plans([OrderLine(sku, qty) for sku, qty in lines])


@pytest.mark.parametrize("name", ["compact", "safe", "split"])
def test_full_pallet_is_97_in_with_no_warning(name):
    result = getattr(plan((share(), 1500)), name)
    (pallet,) = result.pallets
    assert (pallet.length_in, pallet.width_in, pallet.height_in) == (48, 40, 97)
    assert pallet.weight_lb == pytest.approx(325.5)
    assert result.violations == ()
    assert not any("upper end" in note for note in result.warnings)


def test_half_order_takes_half_the_height():
    (pallet,) = plan((share(), 750)).compact.pallets
    assert pallet.height_in == pytest.approx(45.8 + 5.5)
    assert pallet.weight_lb == pytest.approx(750 * 0.217)


def test_tall_partial_rides_alone_without_a_violation():
    bundle = plan((share(), 1400))
    for result in (bundle.compact, bundle.safe):
        assert len(result.pallets) == 1
        assert result.violations == ()


def test_full_and_remainder_and_light_stacks_share_a_pallet():
    bundle = plan((share("BOX-4SHP-1", 0.81, 500), 500), (share(), 2000))
    pallets = bundle.compact.pallets
    assert sorted(round(p.height_in, 1) for p in pallets) == [36.0, 97, 97]
    assert bundle.compact.violations == ()


def test_pulp_goes_on_top_of_heavy_goods():
    malt = Sku(sku="MALT", length_in=48, width_in=40, height_in=7, weight_lb=300, cases_per_layer=1)
    (pallet,) = plan((malt, 2), (share(), 300)).compact.pallets
    top = max(pallet.items, key=lambda item: item.z_in)
    assert top.sku == "INSERT-PULP-1SVP-1" and top.z_in == 14
    assert pallet.height_in == pytest.approx(14 + 18.3 + 5.5)


def test_share_sku_without_a_pallet_count_is_refused():
    bundle = plan((share(per=None), 10))
    assert bundle.rejected


def test_set_parts():
    assert sets.parts("set-4shp+pulp") == (("BOX-4SHP-1", 1), ("INSERT-PULP-1SVP-1", 4))
    assert sets.parts("SET-12SHP+PULP-TX") == (("BOX-12SHP-3", 1), ("INSERT-PULP-3SHP-TX", 5))
    assert sets.parts("SET-1SVP+PULP") is None


def test_form_needs_count_and_each():
    raw = {"sku": "X", "length_in": 48, "width_in": 40, "height_in": 97, "weight_lb": 1,
           "pallet_share": "1", "units_per_case": "10"}
    _values, errors = clean_sku(raw)
    assert len(errors) == 2


def _pulp(client, sku, weight, per, unit):
    add_sku(client, sku, name=sku, length_in="48", width_in="40", height_in="97", weight_lb=weight,
            units_per_case="1", cases_per_pallet=str(per), cases_per_layer="", pallet_share="1", unit_name=unit)


def test_a_set_line_builds_boxes_and_inserts(rep):
    _pulp(rep, "BOX-4SHP-1", "0.81", 500, "carton")
    _pulp(rep, "INSERT-PULP-1SVP-1", "0.217", 1500, "insert")
    text = page(rep, new_quote(rep, lines="SET-4SHP+PULP 500"))
    assert "500 x BOX-4SHP-1 + 2,000 x INSERT-PULP-1SVP-1" in text
    assert "48 x 40 x 97" in text and "Carrier rates" in text


def test_a_set_with_a_missing_box_waits(rep):
    _pulp(rep, "INSERT-PULP-1SVP-1", "0.217", 1500, "insert")
    text = page(rep, new_quote(rep, lines="SET-4SHP+PULP 10"))
    assert "Not in the SKU master" in text and "BOX-4SHP-1" in text and "Carrier rates" not in text
