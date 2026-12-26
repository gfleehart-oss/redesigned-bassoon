"""WBS truck zones, fleet fit, cold chain, and piggyback discounts."""

import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from palletquote.models import OrderLine, Pallet, PalletPlan, Sku
from palletquote.packing.plans import build_plans
from palletquote.quoting.fleet import PENDING_DATA, Truck, assign_truck, default_fleet, load_fits
from palletquote.quoting.piggyback import (
    ManualRoute,
    PiggybackConfig,
    RouteStop,
    haversine_miles,
)
from palletquote.quoting.piggyback import piggyback_routes as _listed_routes
from palletquote.quoting.rank import markup_for


def piggyback_routes(*args, **kwargs):
    """Keep the Nov 20 fixtures inside the window they were written for."""

    kwargs.setdefault("today", date(2026, 11, 15))
    return _listed_routes(*args, **kwargs)
from palletquote.quoting.wbs_truck import (
    DELIVERY_RADIUS_MILES,
    DeliveryZone,
    ShipTo,
    WbsRateConfig,
    default_served_origins,
    lookup_zone,
    wbs_delivery_quote,
    wbs_tier_quote,
    wbs_truck_quote,
)


def _pallet(length, width, weight=100.0) -> Pallet:
    return Pallet(
        length_in=length,
        width_in=width,
        height_in=48,
        weight_lb=weight,
        freight_class="100",
        handling_unit="pallet",
        items=(),
    )


def _plan(*pallets) -> PalletPlan:
    return PalletPlan(name="compact", pallets=tuple(pallets))


def _sku(code, **overrides) -> Sku:
    values = dict(
        sku=code,
        name=code,
        length_in=12.0,
        width_in=10.0,
        height_in=8.0,
        weight_lb=20.0,
        cases_per_pallet=4,
        cases_per_layer=2,
    )
    values.update(overrides)
    return Sku(**values)


def _rates() -> WbsRateConfig:
    return WbsRateConfig(
        initial_pallet_fee=40,
        per_mile_rate=2,
        extra_pallet_fee=15,
        fuel_surcharge_percent=7,
        zones=(
            DeliveryZone("07030", "NJ", 12.5),
            DeliveryZone("15222", "Pittsburgh/PA", 6),
        ),
    )


def _fit_all(pair=(1, 0)):
    return {truck.name: [pair] for truck in default_fleet()}


def test_each_pallet_reports_standard_or_can():
    standard = build_plans([OrderLine(_sku("STD"), 4)])
    assert standard.compact.pallets[0].pallet_type == "standard"
    assert (_pallet(48, 40).pallet_type, _pallet(40, 48).pallet_type) == ("standard", "standard")

    wide = _sku("WIDE", pallet_length_in=56, pallet_width_in=44)
    can = build_plans([OrderLine(wide, 4)])
    assert can.compact.pallets[0].pallet_type == "can"
    assert _pallet(44, 56).pallet_type == "can"

    half = build_plans(
        [OrderLine(_sku("LAGER", name="lager (2HP)", cases_per_pallet=8, cases_per_layer=4), 16)]
    )
    assert all(pallet.pallet_type is None for pallet in half.compact.pallets)
    assert _pallet(48, 20).pallet_type is None


def test_zone_hit_returns_a_wbs_quote():
    config = _rates()
    zone = lookup_zone("nj", "07030-1234", config.zones)
    assert zone is not None
    assert zone.miles == 12.5
    quote = wbs_truck_quote(_plan(_pallet(48, 40)), "NJ", ShipTo(zip="07030"), config)
    assert quote is not None
    assert quote.carrier == "WBS Truck"
    assert quote.label == "WBS Delivery available"
    assert quote.miles == 12.5
    assert quote.zip == "07030"


def test_delivery_area_quotes_the_three_warehouses_and_refuses_the_rest():
    raw = json.loads(Path("config/wbs_rates.json").read_text())
    assert raw["initial_pallet_fee"] == 150
    assert raw["per_mile_rate"] == 0.65
    assert raw["extra_pallet_fee"] == 30
    assert raw["fuel_surcharge_percent"] == 30.5
    assert raw["delivery_radius_miles"] == DELIVERY_RADIUS_MILES == 150
    tiers = {row["region"]: row["first_pallet"] for row in raw["fleet_tiers"]}
    assert tiers == {
        "Richmond City Local": 75,
        "Central Virginia": 150,
        "Chesapeake Bay": 150,
        "Hampton Roads": 150,
        "Northern Neck": 150,
        "Northern Virginia": 175,
        "Eastern Virginia": 175,
        "Southern Virginia": 175,
        "Shenandoah Valley": 200,
        "Virginia Mountains": 200,
        "Blue Ridge Mountains": 225,
        "Heart of Appalachia": 275,
    }
    names = [name for row in raw["fleet_tiers"] for name in row["localities"]]
    assert len(names) == len(set(names)) == 133
    central = next(row for row in raw["fleet_tiers"] if row["region"] == "Central Virginia")
    assert "Charlottesville city" in central["localities"] and "Richmond city" not in central["localities"]
    assert "Estimate" in raw["notes"]["delivery_radius_miles"]
    assert "50 miles per hour" in raw["notes"]["delivery_radius_miles"]
    assert "Pittsburgh" not in raw["served_origins"]
    assert set(default_served_origins().values()) == {"Ashland", "Hammonton NJ", "Penn Yan NY"}
    config = WbsRateConfig(
        initial_pallet_fee=raw["initial_pallet_fee"],
        per_mile_rate=raw["per_mile_rate"],
        extra_pallet_fee=raw["extra_pallet_fee"],
        fuel_surcharge_percent=raw["fuel_surcharge_percent"],
        zones=(
            DeliveryZone("23219", "Ashland", 100),
            DeliveryZone("07030", "Hammonton NJ", 100),
            DeliveryZone("14527", "Penn Yan NY", 150),
            DeliveryZone("30301", "Ashland", 151),
            DeliveryZone("15222", "Pittsburgh/PA", 6),
        ),
    )
    one = wbs_delivery_quote(_plan(_pallet(48, 40)), "23219", config)
    three = wbs_delivery_quote(_plan(_pallet(48, 40), _pallet(48, 40), _pallet(56, 44)), "07030", config)
    edge = wbs_delivery_quote(_plan(_pallet(48, 40)), "14527", config)
    assert one is not None and three is not None and edge is not None
    assert one.origin == "Ashland" and one.miles == 100
    assert one.distance_charge == 65 and one.extra_pallet_fee == 0 and one.fuel_surcharge == 65.58
    assert one.price == 280.58
    assert three.origin == "Hammonton NJ"
    assert three.distance_charge == 65 and three.extra_pallet_fee == 60
    assert three.price == 358.88
    # Liftgate is not a rate part: pallet charges plus fuel and nothing else.
    assert three.price == pytest.approx(150 + 60 + 65 + 83.88)
    assert wbs_delivery_quote(_plan(_pallet(48, 40)), "30301", config) is None
    assert wbs_delivery_quote(_plan(_pallet(48, 40)), "15222", config) is None
    assert edge.price == 322.99


def test_region_tier_adds_extra_pallets_and_fuel_and_not_miles():
    quote = wbs_tier_quote(
        _plan(_pallet(48, 40), _pallet(48, 40)), "23219", _rates(),
        first_pallet=75, region="Richmond City Local", origin="Ashland",
    )
    assert quote is not None
    assert quote.price == 96.30
    assert quote.initial_pallet_fee == 75 and quote.extra_pallet_fee == 15 and quote.fuel_surcharge == 6.30
    assert quote.distance_charge == 0 and quote.miles == 0 and quote.region == "Richmond City Local"
    assert wbs_tier_quote(None, "23219", _rates(), first_pallet=75, region="Richmond City Local", origin="Ashland") is None


def test_zone_miss_returns_no_wbs_quote():
    config = _rates()
    plan = _plan(_pallet(48, 40))
    assert lookup_zone("NJ", "98101", config.zones) is None
    assert wbs_truck_quote(plan, "NJ", ShipTo(zip="98101"), config) is None
    assert wbs_truck_quote(plan, "VA", ShipTo(zip="07030"), config) is None
    assert wbs_truck_quote(plan, "NJ", ShipTo(address="1 Dock St"), config) is None


def test_four_part_price_adds_no_markup():
    plan = _plan(_pallet(48, 40), _pallet(48, 40), _pallet(56, 44))
    quote = wbs_truck_quote(plan, "NJ", "07030", _rates())
    assert quote is not None
    assert quote.pallet_count == 3
    assert quote.initial_pallet_fee == 40
    assert quote.distance_charge == 25
    assert quote.extra_pallet_fee == 30
    assert quote.fuel_surcharge == 6.65
    assert quote.price == 101.65
    assert quote.customer_price == quote.price
    assert quote.markup is None
    assert markup_for(quote.price) > 0
    assert quote.price == quote.initial_pallet_fee + quote.distance_charge + quote.extra_pallet_fee + quote.fuel_surcharge

    one = wbs_truck_quote(_plan(_pallet(48, 40)), "NJ", "07030", _rates())
    assert one is not None
    assert one.extra_pallet_fee == 0
    assert one.price == 69.55


def test_default_fleet_matches_the_stated_trucks():
    fleet = {truck.name: truck for truck in default_fleet()}
    assert set(fleet) == {"Semi", "905", "Reefer", "Hulk", "Newbie", "Sprinter"}
    assert (fleet["Semi"].max_standard, fleet["Semi"].max_can, fleet["Semi"].max_weight_lb) == (24, 20, 40000)
    assert (fleet["905"].max_standard, fleet["905"].max_can, fleet["905"].max_weight_lb) == (12, 10, 10000)
    assert fleet["Reefer"].refrigerated
    assert (fleet["Reefer"].max_standard, fleet["Reefer"].max_can, fleet["Reefer"].max_weight_lb) == (12, 10, 10000)
    assert fleet["Hulk"].max_weight_lb == 10000
    assert fleet["Newbie"].max_weight_lb == 8000
    assert fleet["Sprinter"].max_weight_lb == 3000
    assert fleet["Sprinter"].pallet_positions == 3
    assert fleet["Sprinter"].max_standard is None
    available = {truck.name for truck in default_fleet() if truck.available}
    assert available == {"Semi", "905", "Reefer"}
    assert all(truck.bed_length_in is None and truck.bed_width_in is None for truck in fleet.values())
    assert all(not truck.fit_table for truck in fleet.values())


def test_mixed_load_uses_the_pair_not_a_ratio():
    truck = next(item for item in default_fleet() if item.name == "905")
    assert truck.max_standard == 12 and truck.max_can == 10
    # 5/10 + 7/12 is about 1.08, so a ratio would reject 5 can + 7 standard.
    assert 5 / 10 + 7 / 12 > 1
    assert load_fits(truck, 7, 5, 2000, fit_table={(7, 5)})
    # 1/12 + 1/10 is under 1, so a ratio would accept a pair the table does not list.
    assert 1 / 12 + 1 / 10 < 1
    assert not load_fits(truck, 1, 1, 2000, fit_table={(7, 5)})
    assert not load_fits(truck, 7, 5, 2000, fit_table=set())

    placed = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=7,
        can=5,
        weight_lb=2000,
        cold_chain=False,
        fit_tables={"905": [(7, 5)]},
    )
    assert placed.placed
    assert placed.truck == "905"
    refused = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=7,
        can=5,
        weight_lb=2000,
        cold_chain=False,
    )
    assert refused.placed is False
    assert refused.truck is None


def test_single_type_loads_use_the_stated_caps():
    def pick(standard, can, weight=2000, **extra):
        return assign_truck(ship_to=ShipTo(zip="07030"), standard=standard, can=can, weight_lb=weight, **extra)

    assert pick(12, 0).truck == "905"
    assert pick(0, 10).truck == "905"
    assert pick(13, 0).truck == "Semi"
    assert pick(0, 11).truck == "Semi"
    assert pick(2, 0, cold_chain=True).truck == "Reefer"
    assert not pick(25, 0).placed
    assert not pick(0, 21).placed
    assert not pick(1, 1).placed
    # Once any table is supplied, a truck it does not list is not filled from its caps.
    assert not pick(2, 0, fit_tables={"Semi": [(3, 0)]}).placed


def test_bed_dimensions_fit_the_rectangles():
    side_by_side = Truck(
        "box",
        10000,
        True,
        max_standard=12,
        max_can=10,
        bed_length_in=104,
        bed_width_in=44,
    )
    assert load_fits(side_by_side, 1, 1, 100)
    assert not load_fits(side_by_side, 2, 1, 100)
    assert load_fits(Truck("flat", 10000, True, bed_length_in=96, bed_width_in=40), 2, 0, 100)
    assert not load_fits(Truck("small", 10000, True, bed_length_in=40, bed_width_in=40), 1, 0, 100)


def test_truck_without_bed_or_fit_table_cannot_be_assigned():
    sprinter = next(truck for truck in default_fleet() if truck.name == "Sprinter")
    ready = replace(sprinter, available=True)
    assert ready.bed_length_in is None
    assert not ready.fit_table
    assert not load_fits(ready, 1, 0, 100)
    decision = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=100,
        cold_chain=False,
        fleet=(ready,),
    )
    assert decision.placed is False
    assert decision.truck is None
    listed = replace(ready, fit_table=frozenset({(2, 2), (1, 0)}))
    assert not load_fits(listed, 2, 2, 100)
    assert load_fits(listed, 1, 0, 100)


def test_weight_cap_is_never_exceeded():
    nine_oh_five = next(truck for truck in default_fleet() if truck.name == "905")
    assert load_fits(nine_oh_five, 1, 0, 10000, fit_table={(1, 0)})
    assert not load_fits(nine_oh_five, 1, 0, 10000.01, fit_table={(1, 0)})
    decision = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=10001,
        cold_chain=False,
        fit_tables=_fit_all(),
    )
    assert decision.placed
    assert decision.truck == "Semi"


def test_unavailable_trucks_are_not_assigned():
    decision = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=500,
        cold_chain=False,
        fit_tables=_fit_all(),
    )
    assert decision.placed
    assert decision.truck == "905"
    assert decision.truck not in {"Hulk", "Newbie", "Sprinter"}

    parked = tuple(truck for truck in default_fleet() if not truck.available)
    held = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=500,
        cold_chain=False,
        fleet=parked,
        fit_tables=_fit_all(),
    )
    assert held.status == "UNASSIGNED"
    assert held.placed is False
    assert held.truck is None


def test_cold_chain_requires_the_reefer():
    decision = assign_truck(
        ship_to=ShipTo(zip="07030", address="1 Dock St"),
        standard=1,
        can=0,
        weight_lb=500,
        cold_chain=True,
        fit_tables=_fit_all(),
    )
    assert decision.placed
    assert decision.truck == "Reefer"

    fleet = tuple(
        replace(truck, available=False) if truck.name == "Reefer" else truck for truck in default_fleet()
    )
    held = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=500,
        cold_chain=True,
        fleet=fleet,
        fit_tables=_fit_all(),
    )
    assert held.placed is False
    assert held.truck is None

    wine = _sku("WINE-1", cold_chain=None)
    dry_by_default = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=500,
        lines=(OrderLine(wine, 1),),
        cold_chain_prefixes=(),
        fit_tables=_fit_all(),
    )
    assert dry_by_default.placed
    assert dry_by_default.truck == "905"
    assert dry_by_default.missing == ()

    flagged = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=500,
        lines=(OrderLine(replace(wine, cold_chain=True), 1),),
        cold_chain_prefixes=(),
        fit_tables=_fit_all(),
    )
    assert flagged.truck == "Reefer"

    prefixed = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=500,
        lines=(OrderLine(wine, 1),),
        cold_chain_prefixes=("WINE",),
        fit_tables=_fit_all(),
    )
    assert prefixed.truck == "Reefer"

    dry = assign_truck(
        ship_to=ShipTo(zip="07030"),
        standard=1,
        can=0,
        weight_lb=500,
        lines=(OrderLine(_sku("WINE-1", cold_chain=False), 1),),
        cold_chain_prefixes=(),
        fit_tables=_fit_all(),
    )
    assert dry.truck == "905"


def test_pending_data_needed_lists_missing_fields_and_is_not_placed():
    decision = assign_truck()
    assert decision.status == "PENDING: DATA NEEDED"
    assert decision.missing == ("ship-to", "pallet count", "weight", "pallet type")
    assert decision.placed is False
    assert decision.truck is None

    partial = assign_truck(
        ship_to=ShipTo(zip="07030"),
        pallet_count=2,
        weight_lb=400,
        cold_chain=False,
        fit_tables=_fit_all((2, 0)),
    )
    assert partial.status == PENDING_DATA
    assert partial.missing == ("pallet type",)
    assert partial.placed is False
    assert partial.truck is None


def _route(**overrides) -> ManualRoute:
    values = dict(
        date=date(2026, 11, 20),
        truck="905",
        origin="NJ",
        booked=True,
        stops=(
            RouteStop(
                distance_miles=25,
                customer="Cave Ridge",
                standard_pallets=1,
                can_pallets=0,
                weight_lb=400,
            ),
        ),
    )
    values.update(overrides)
    return ManualRoute(**values)


def _window(**overrides) -> PiggybackConfig:
    values = dict(
        radius_miles=25,
        window_start=date(2026, 11, 10),
        window_end=date(2026, 11, 20),
        discount_percent=10,
        discount_dollars=None,
    )
    values.update(overrides)
    return PiggybackConfig(**values)


def test_piggyback_match_uses_the_configured_discount():
    plan = _plan(_pallet(48, 40, 500))
    fit = {"905": [(2, 0)], "Reefer": [(2, 0)]}
    percent = piggyback_routes(
        plan,
        ShipTo(zip="07030"),
        (_route(),),
        _window(),
        price=200,
        fit_tables=fit,
        cold_chain=False,
    )
    assert len(percent) == 1
    assert percent[0].truck == "905"
    assert percent[0].distance_miles == 25
    assert percent[0].discount == 20
    assert percent[0].discounted_price == 180

    dollars = piggyback_routes(
        plan,
        ShipTo(zip="07030"),
        (_route(),),
        _window(discount_percent=None, discount_dollars=15),
        price=200,
        fit_tables=fit,
        cold_chain=False,
    )
    assert len(dollars) == 1
    assert dollars[0].discount == 15
    assert dollars[0].discounted_price == 185

    cold = piggyback_routes(
        plan,
        ShipTo(zip="07030"),
        (_route(), _route(truck="Reefer")),
        _window(discount_percent=None, discount_dollars=15),
        price=200,
        fit_tables=fit,
        cold_chain=True,
    )
    assert [offer.truck for offer in cold] == ["Reefer"]


def test_piggyback_misses_outside_radius_date_or_room():
    plan = _plan(_pallet(48, 40, 500))
    ship = ShipTo(zip="07030")
    config = _window()
    fit = {"905": [(2, 0)]}
    far = _route(stops=(RouteStop(distance_miles=40, standard_pallets=1, can_pallets=0, weight_lb=400),))
    assert piggyback_routes(plan, ship, (far,), config, price=200, fit_tables=fit, cold_chain=False) == ()

    late = _route(date=date(2026, 11, 21))
    assert piggyback_routes(plan, ship, (late,), config, price=200, fit_tables=fit, cold_chain=False) == ()

    # Still inside the Nov 10–20 window, but before today.
    yesterday = _route(date=date(2026, 11, 19))
    assert _listed_routes(
        plan, ship, (yesterday,), config, price=200, fit_tables=fit, cold_chain=False, today=date(2026, 11, 20),
    ) == ()
    kept = _listed_routes(
        plan, ship, (yesterday,), config, price=200, fit_tables=fit, cold_chain=False, today=date(2026, 11, 19),
    )
    assert len(kept) == 1 and kept[0].discount == 20 and kept[0].discounted_price == 180

    heavy = _route(stops=(RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=9600),))
    assert piggyback_routes(plan, ship, (heavy,), config, price=200, fit_tables=fit, cold_chain=False) == ()

    # Combined load is 2 standard. A ratio of 2/12 would pass; the table does not list it.
    tight = {"905": [(1, 0)]}
    assert piggyback_routes(plan, ship, (_route(),), config, price=200, fit_tables=tight, cold_chain=False) == ()

    unbooked = _route(booked=False)
    assert piggyback_routes(plan, ship, (unbooked,), config, price=200, fit_tables=fit, cold_chain=False) == ()

    hulk = _route(truck="Hulk")
    assert piggyback_routes(plan, ship, (hulk,), config, price=200, fit_tables={"Hulk": [(2, 0)]}, cold_chain=False) == ()

    blank = piggyback_routes(plan, ship, (_route(),), config, price=200, fit_tables=fit)
    assert len(blank) == 1 and blank[0].truck == "905"
    assert piggyback_routes(plan, ShipTo(), (_route(),), config, price=200, fit_tables=fit, cold_chain=False) == ()


def test_coordinate_distance_is_in_miles():
    miles = haversine_miles(40.0, -74.0, 41.0, -74.0)
    assert 68 < miles < 70


def test_same_zip_is_not_zero_miles():
    plan = _plan(_pallet(48, 40, 500))
    cargo = dict(standard_pallets=0, can_pallets=0, weight_lb=0.0)
    fit = {"905": [(1, 0)]}
    same_zip = _route(stops=(RouteStop(zip="07030", **cargo),))
    assert (
        piggyback_routes(
            plan,
            ShipTo(zip="07030"),
            (same_zip,),
            _window(radius_miles=1),
            price=200,
            fit_tables=fit,
            cold_chain=False,
        )
        == ()
    )
    assert (
        piggyback_routes(
            plan,
            {"zip": "07030"},
            (same_zip,),
            _window(),
            price=200,
            fit_tables=fit,
            cold_chain=False,
        )
        == ()
    )

    far = _route(stops=(RouteStop(lat=40.0, lon=-74.0, zip="07030", **cargo),))
    distant = ShipTo(lat=41.0, lon=-74.0, zip="07030")
    assert (
        piggyback_routes(
            plan,
            distant,
            (far,),
            _window(radius_miles=10),
            price=200,
            fit_tables=fit,
            cold_chain=False,
        )
        == ()
    )

    supplied = _route(stops=(RouteStop(distance_miles=5, zip="99999", **cargo),))
    matched = piggyback_routes(
        plan,
        ShipTo(zip="07030"),
        (supplied,),
        _window(),
        price=200,
        fit_tables=fit,
        cold_chain=False,
    )
    assert len(matched) == 1
    assert matched[0].distance_miles == 5


def test_dictionary_ship_to_matches_coordinates():
    plan = _plan(_pallet(48, 40, 500))
    route = _route(
        stops=(
            RouteStop(
                lat=40.0,
                lon=-74.0,
                zip="07030",
                standard_pallets=0,
                can_pallets=0,
                weight_lb=0.0,
            ),
        )
    )
    offers = piggyback_routes(
        plan,
        {"zip": "07030", "lat": 40.0, "lon": -74.0},
        (route,),
        _window(radius_miles=5),
        price=100,
        fit_tables={"905": [(1, 0)]},
        cold_chain=False,
    )
    assert len(offers) == 1
    assert offers[0].truck == "905"
    assert offers[0].distance_miles == 0

    same_point = piggyback_routes(
        plan,
        ShipTo(zip="07030", lat=40.0, lon=-74.0),
        (route,),
        _window(radius_miles=5),
        price=100,
        fit_tables={"905": [(1, 0)]},
        cold_chain=False,
    )
    assert len(same_point) == 1
    assert same_point[0].distance_miles == 0


def test_nonpositive_weight_is_not_a_known_load():
    nine_oh_five = next(truck for truck in default_fleet() if truck.name == "905")
    assert not load_fits(nine_oh_five, 1, 0, 0, fit_table={(1, 0)})
    assert not load_fits(nine_oh_five, 1, 0, -5, fit_table={(1, 0)})
    assert not load_fits(nine_oh_five, 1, 0, float("nan"), fit_table={(1, 0)})
    assert not load_fits(nine_oh_five, 1, 0, float("inf"), fit_table={(1, 0)})

    for weight in (0, -5, float("nan"), float("inf")):
        decision = assign_truck(
            ship_to=ShipTo(zip="07030"),
            standard=1,
            can=0,
            weight_lb=weight,
            cold_chain=False,
            fit_tables=_fit_all(),
        )
        assert decision.status == PENDING_DATA
        assert decision.missing == ("weight",)
        assert decision.placed is False
        assert decision.truck is None

    zero_pallet = assign_truck(
        ship_to=ShipTo(zip="07030"),
        plan=_plan(_pallet(48, 40, 0)),
        cold_chain=False,
        fit_tables=_fit_all(),
    )
    assert zero_pallet.status == PENDING_DATA
    assert zero_pallet.missing == ("weight",)
    assert zero_pallet.placed is False

    plan = _plan(_pallet(48, 40, 8000))
    fit = {"905": [(2, 0)]}
    hidden = _route(
        stops=(RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=-3000),)
    )
    assert (
        piggyback_routes(plan, ShipTo(zip="07030"), (hidden,), _window(), price=200, fit_tables=fit, cold_chain=False)
        == ()
    )
    zeroed = _route(stops=(RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=0),))
    assert (
        piggyback_routes(plan, ShipTo(zip="07030"), (zeroed,), _window(), price=200, fit_tables=fit, cold_chain=False)
        == ()
    )
    not_a_number = _route(
        stops=(RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=float("nan")),)
    )
    assert (
        piggyback_routes(
            plan,
            ShipTo(zip="07030"),
            (not_a_number,),
            _window(),
            price=200,
            fit_tables=fit,
            cold_chain=False,
        )
        == ()
    )


def test_empty_plan_is_not_priced_or_assigned():
    rejected = build_plans([OrderLine(_sku("BAD", weight_lb=None), 4)]).compact
    assert rejected.pallets == ()
    assert wbs_truck_quote(rejected, "NJ", "07030", _rates()) is None
    assert wbs_truck_quote(_plan(), "NJ", ShipTo(zip="07030"), _rates()) is None

    held = assign_truck(
        ship_to=ShipTo(zip="07030"),
        plan=rejected,
        cold_chain=False,
        fit_tables={"905": [(0, 0)]},
    )
    assert held.status == PENDING_DATA
    assert held.missing == ("pallet count", "weight", "pallet type")
    assert held.placed is False
    assert held.truck is None

    bed = Truck("box", 10000, True, max_standard=12, max_can=10, bed_length_in=96, bed_width_in=48)
    on_bed = assign_truck(
        ship_to=ShipTo(zip="07030"),
        plan=_plan(),
        cold_chain=False,
        fleet=(bed,),
    )
    assert on_bed.status == PENDING_DATA
    assert on_bed.placed is False

    plan = _plan(_pallet(48, 40, 500))
    fit = {"905": [(2, 0)]}
    ship = ShipTo(zip="07030")
    assert piggyback_routes(rejected, ship, (_route(),), _window(), price=200, fit_tables=fit, cold_chain=False) == ()
    assert piggyback_routes(_plan(), ship, (_route(),), _window(), price=200, fit_tables=fit, cold_chain=False) == ()
    still_offered = piggyback_routes(plan, ship, (_route(),), _window(), price=200, fit_tables=fit, cold_chain=False)
    assert len(still_offered) == 1


def test_bed_fits_pallets_that_turn_separately():
    square = Truck("square", 10000, True, bed_length_in=88, bed_width_in=88)
    # (0, 0) 48x40, (48, 0) 40x48, and (0, 48) 48x40. One turn for every pallet does not.
    assert load_fits(square, 3, 0, 300)
    tight = Truck("tight", 10000, True, bed_length_in=60, bed_width_in=70)
    assert not load_fits(tight, 2, 0, 200)


def test_unknown_booked_cargo_is_not_an_empty_truck():
    plan = _plan(_pallet(48, 40, 500))
    ship = ShipTo(zip="07030")
    config = _window()
    fit = {"905": [(1, 0)]}
    unknown = _route(stops=(RouteStop(distance_miles=5),))
    assert piggyback_routes(plan, ship, (unknown,), config, price=200, fit_tables=fit, cold_chain=False) == ()

    partial = _route(
        stops=(RouteStop(distance_miles=5, standard_pallets=0, weight_lb=0),),
    )
    assert piggyback_routes(plan, ship, (partial,), config, price=200, fit_tables=fit, cold_chain=False) == ()

    empty = _route(
        stops=(RouteStop(distance_miles=5, standard_pallets=0, can_pallets=0, weight_lb=0),)
    )
    offers = piggyback_routes(plan, ship, (empty,), config, price=200, fit_tables=fit, cold_chain=False)
    assert len(offers) == 1
    assert offers[0].distance_miles == 5

    totaled = _route(
        stops=(RouteStop(distance_miles=5),),
        standard_pallets=0,
        can_pallets=0,
        weight_lb=0,
    )
    assert len(piggyback_routes(plan, ship, (totaled,), config, price=200, fit_tables=fit, cold_chain=False)) == 1

def test_one_stop_cannot_hide_another_stops_weight():
    ship = ShipTo(zip="07030")
    config = _window()
    heavy = _plan(_pallet(48, 40, 8000))
    mixed = _route(
        stops=(
            RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=5000),
            RouteStop(distance_miles=8, standard_pallets=1, can_pallets=0, weight_lb=-3000),
        )
    )
    # 5,000 + -3,000 + incoming 8,000 is 10,000 lb, the 905 cap, when the stops are added first.
    assert (
        piggyback_routes(heavy, ship, (mixed,), config, price=200, fit_tables={"905": [(3, 0)]}, cold_chain=False)
        == ()
    )

    zeroed = _route(
        stops=(
            RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=1000),
            RouteStop(distance_miles=8, standard_pallets=1, can_pallets=0, weight_lb=0),
        )
    )
    assert (
        piggyback_routes(
            _plan(_pallet(48, 40, 500)),
            ship,
            (zeroed,),
            config,
            price=200,
            fit_tables={"905": [(3, 0)]},
            cold_chain=False,
        )
        == ()
    )

    # Route pallet totals stand in for missing stop counts. They must not turn
    # 5,000 and -3,000 into a usable 2,000 lb load, or hide a zero stop weight.
    uncounted = _route(
        stops=(
            RouteStop(distance_miles=5, weight_lb=5000),
            RouteStop(distance_miles=8, weight_lb=-3000),
        ),
        standard_pallets=2,
        can_pallets=0,
    )
    assert (
        piggyback_routes(
            heavy, ship, (uncounted,), config, price=200, fit_tables={"905": [(3, 0)]}, cold_chain=False
        )
        == ()
    )
    uncounted_zero = _route(
        stops=(
            RouteStop(distance_miles=5, weight_lb=1000),
            RouteStop(distance_miles=8, weight_lb=0),
        ),
        standard_pallets=2,
        can_pallets=0,
    )
    assert (
        piggyback_routes(
            _plan(_pallet(48, 40, 500)),
            ship,
            (uncounted_zero,),
            config,
            price=200,
            fit_tables={"905": [(3, 0)]},
            cold_chain=False,
        )
        == ()
    )

    valid = _route(
        stops=(
            RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=400),
            RouteStop(distance_miles=8, standard_pallets=0, can_pallets=0, weight_lb=0),
        )
    )
    offered = piggyback_routes(
        _plan(_pallet(48, 40, 500)),
        ship,
        (valid,),
        config,
        price=200,
        fit_tables={"905": [(2, 0)]},
        cold_chain=False,
    )
    assert len(offered) == 1
    assert offered[0].distance_miles == 5

    overridden = _route(
        stops=(
            RouteStop(distance_miles=5, standard_pallets=1, can_pallets=0, weight_lb=5000),
            RouteStop(distance_miles=8, standard_pallets=1, can_pallets=0, weight_lb=-3000),
        ),
        standard_pallets=1,
        can_pallets=0,
        weight_lb=1000,
    )
    replaced = piggyback_routes(
        heavy,
        ship,
        (overridden,),
        config,
        price=200,
        fit_tables={"905": [(2, 0)]},
        cold_chain=False,
    )
    assert len(replaced) == 1


@pytest.mark.parametrize(
    "first_pallet, one_total, two_total",
    [
        (75, 97.88, 137.03),
        (150, 195.75, 234.90),
        (175, 228.38, 267.53),
        (200, 261.00, 300.15),
        (225, 293.63, 332.78),
        (275, 358.88, 398.03),
    ],
)
def test_truck_policy_totals(first_pallet, one_total, two_total):
    """$30 per extra pallet, then 30.5% fuel on all pallet charges, half cent up."""

    raw = json.loads(Path("config/wbs_rates.json").read_text())
    config = replace(
        _rates(),
        extra_pallet_fee=raw["extra_pallet_fee"],
        fuel_surcharge_percent=raw["fuel_surcharge_percent"],
    )
    for pallets, total in ((1, one_total), (2, two_total)):
        quote = wbs_tier_quote(
            _plan(*[_pallet(48, 40)] * pallets), "23219", config,
            first_pallet=first_pallet, region="Test", origin="Ashland",
        )
        assert quote.price == total
