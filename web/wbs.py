"""Load the WBS truck rate file and price a plan with the existing calculator.

The file supplies the zone table, the four rate parts, and any fit table or
piggyback discount. Missing numbers stay missing. This module does not fill
them in.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from palletquote.quoting.fleet import RouteDecision, assign_truck, default_fleet, resolve_cold_chain
from palletquote.quoting.piggyback import ManualRoute, PiggybackConfig, PiggybackOffer, RouteStop, piggyback_routes
from palletquote.quoting.wbs_truck import (
    DELIVERY_RADIUS_MILES,
    DeliveryZone,
    WbsRateConfig,
    WbsTruckQuote,
    default_served_origins,
    lookup_delivery_zone,
    normalize_zip,
    origin_key,
    wbs_delivery_quote,
    wbs_tier_quote,
)

_FEE_KEYS = ("initial_pallet_fee", "per_mile_rate", "extra_pallet_fee", "fuel_surcharge_percent")
LOOSE_MAX_BOXES = 2
LOOSE_MAX_LB = 50.0

_NO_ZONES = (
    "The WBS rate file has no delivery zones. Add a zip, an origin, and miles "
    "before a destination can be priced on the WBS truck."
)


@dataclass(frozen=True)
class WbsSetup:
    """What the rate file actually contained. ``rates`` is None until the file is complete."""

    found: bool
    origin: str = ""
    rates: WbsRateConfig | None = None
    fit_tables: dict | None = None
    piggyback: PiggybackConfig | None = None
    routes: tuple[ManualRoute, ...] = ()
    problems: tuple[str, ...] = ()
    piggyback_asked: bool = False
    delivery_radius_miles: float = DELIVERY_RADIUS_MILES
    served_origins: dict | None = None
    fleet: dict | None = None


@dataclass(frozen=True)
class WbsView:
    configured: bool
    problems: tuple[str, ...]
    quote: WbsTruckQuote | None
    truck_text: str
    piggyback: tuple[PiggybackOffer, ...]
    piggyback_note: str
    reason: str = ""
    distance_note: str = ""
    truck_ready: bool = False
    regions: tuple[tuple[str, float], ...] = ()
    region_override: str = ""
    loose_note: str = ""


def region_prices(setup: WbsSetup | None) -> dict[str, float]:
    """Each fleet region and its first-pallet price, cheapest first."""

    prices = dict((setup.fleet or {}).values()) if setup is not None else {}
    return dict(sorted(prices.items(), key=lambda item: (item[1], item[0])))


def load_wbs(path: str | None) -> WbsSetup:
    """Read the rate file. A missing file is not an error and not a price."""

    if not path:
        return WbsSetup(found=False)
    file = Path(path)
    if not file.is_file():
        return WbsSetup(found=False)
    try:
        raw = json.loads(file.read_text())
    except (OSError, json.JSONDecodeError):
        return WbsSetup(found=True, problems=("The WBS rate file could not be read.",))
    if not isinstance(raw, dict):
        return WbsSetup(found=True, problems=("The WBS rate file must be a JSON object.",))
    problems: list[str] = []
    origin = str(raw.get("origin") or "").strip()
    if not origin:
        problems.append("The WBS rate file needs an origin warehouse name.")
    fees: dict[str, float] = {}
    for key in _FEE_KEYS:
        if key not in raw:
            problems.append(f"The WBS rate file needs {key}.")
            continue
        number = _finite(raw.get(key))
        if number is None:
            problems.append(f"The WBS rate file's {key} must be a number.")
        else:
            fees[key] = number
    zones, zone_problems = _zones(raw.get("zones"))
    problems.extend(zone_problems)
    radius, radius_problems = _radius(raw)
    problems.extend(radius_problems)
    served, served_problems = _served_origins(raw)
    problems.extend(served_problems)
    fit_tables, fit_problems = _fit_tables(raw.get("fit_tables")) if "fit_tables" in raw else (None, [])
    problems.extend(fit_problems)
    piggyback, piggy_problems = _piggyback(raw.get("piggyback")) if "piggyback" in raw else (None, [])
    problems.extend(piggy_problems)
    routes, route_problems = _routes(raw.get("routes")) if "routes" in raw else ((), [])
    problems.extend(route_problems)
    fleet, fleet_problems = _fleet(raw, file)
    problems.extend(fleet_problems)
    rates = None
    if origin and len(fees) == len(_FEE_KEYS) and not zone_problems and radius is not None and served is not None:
        rates = WbsRateConfig(
            initial_pallet_fee=fees["initial_pallet_fee"],
            per_mile_rate=fees["per_mile_rate"],
            extra_pallet_fee=fees["extra_pallet_fee"],
            fuel_surcharge_percent=fees["fuel_surcharge_percent"],
            zones=tuple(zones),
        )
    return WbsSetup(
        found=True, origin=origin, rates=rates, fit_tables=fit_tables, piggyback=piggyback,
        routes=tuple(routes), problems=tuple(problems), piggyback_asked="piggyback" in raw or "routes" in raw,
        delivery_radius_miles=radius if radius is not None else DELIVERY_RADIUS_MILES,
        served_origins=served,
        fleet=fleet,
    )


def cold_chain_of(lines, reefer: bool = False) -> bool:
    """True when this shipment or one of its shipped SKUs is marked reefer.

    A quantity of zero is not on the truck. A blank SKU flag is dry freight.
    A product name or a prefix is not a flag.
    """

    if reefer:
        return True
    shipped = tuple(line for line in lines or () if _ships(line))
    if not shipped:
        return False
    return resolve_cold_chain(None, shipped, ())


def _ships(line) -> bool:
    quantity = getattr(line, "quantity", None)
    if isinstance(quantity, bool) or not isinstance(quantity, (int, float)):
        return False
    return quantity > 0


def truck_decision(setup: WbsSetup | None, plan, dest_zip: str, lines=None, reefer: bool = False) -> RouteDecision:
    """The fleet's assignment for this plan. No truck, bed, or rate is invented."""

    setup = setup or WbsSetup(found=False)
    plan = loose_stragglers(plan)[0]
    return assign_truck(
        ship_to=dest_zip,
        plan=plan,
        cold_chain=cold_chain_of(lines, reefer),
        fleet=default_fleet(),
        fit_tables=setup.fit_tables,
    )


def _miles_ok(miles, radius: float) -> bool:
    if isinstance(miles, bool) or not isinstance(miles, (int, float)):
        return False
    if isinstance(radius, bool) or not isinstance(radius, (int, float)):
        return False
    if not math.isfinite(miles) or not math.isfinite(radius) or miles < 0 or radius <= 0:
        return False
    return float(miles) <= float(radius)


def loose_stragglers(plan):
    """``(plan without them, boxes, pounds)``: leftovers that ride the WBS truck with no pallet spot.

    Only pallets holding nothing but boxes count, up to two boxes and 50 lb for the whole order,
    lightest first. One pallet always stays, so a small order still pays the first pallet.
    """

    pallets = list(getattr(plan, "pallets", None) or ())
    boxed = sorted(
        (p for p in pallets if getattr(p, "items", None)
         and all(getattr(item, "kind", None) in ("case", "repack") for item in p.items)),
        key=lambda p: (p.weight_lb, len(p.items)),
    )
    loose, boxes, pounds = [], 0, 0.0
    for pallet in boxed:
        count = len(pallet.items)
        weight = pallet.weight_lb
        if len(loose) + 1 >= len(pallets) or boxes + count > LOOSE_MAX_BOXES or pounds + weight > LOOSE_MAX_LB:
            continue
        loose.append(pallet)
        boxes, pounds = boxes + count, pounds + weight
    if not loose:
        return plan, 0, 0.0
    kept = tuple(p for p in pallets if not any(p is other for other in loose))
    return replace(plan, pallets=kept), boxes, pounds


def price_plan(
    setup: WbsSetup | None, plan, dest_zip: str, lines=None, measure=None, destination=None,
    reefer: bool = False, region: str = "",
) -> WbsView:
    """The calculator's result for this plan, or a reason there is no price.

    ``region`` is a salesperson's choice for this shipment. It wins over the ZIP.
    Without one, a zone row wins. A fleet region is the first-pallet price for that ZIP, and
    miles are not added. ``measure`` is used only when the file has neither a
    zone row nor a fleet table. A failure does not fill in a distance.
    """

    setup = setup or WbsSetup(found=False)
    if not setup.found:
        return WbsView(False, (), None, "", (), "")
    if setup.rates is None:
        return WbsView(False, setup.problems, None, "", (), "")
    prices = region_prices(setup)
    plan, boxes, pounds = loose_stragglers(plan)
    view = _price_view(setup, plan, dest_zip, lines, measure, destination, reefer, region, prices)
    loose = (
        f"{boxes} box{'es' if boxes != 1 else ''} ({pounds:.0f} lb) ride loose on the WBS truck "
        "with no pallet charge." if boxes else ""
    )
    return replace(view, regions=tuple(prices.items()), region_override=region, loose_note=loose)


def _price_view(setup, plan, dest_zip, lines, measure, destination, reefer, region, prices) -> WbsView:
    if region and region not in prices:
        return WbsView(
            True, setup.problems, None, "", (), "",
            f"The saved region {region} is no longer in the WBS rate file. Choose a region again.",
        )
    zone = lookup_delivery_zone(
        dest_zip, setup.rates.zones, radius_miles=setup.delivery_radius_miles, origins=setup.served_origins,
    ) if setup.rates.zones else None
    rates = setup.rates
    distance_note = ""
    quote = None
    if region or (zone is None and setup.fleet is not None):
        hit = (region, prices[region]) if region else setup.fleet.get(normalize_zip(dest_zip) or "")
        if hit is None:
            return WbsView(
                True, setup.problems, None, "", (), "",
                "This ZIP is not in a WBS fleet region. If we deliver there, choose the region below. "
                "Priority1 can still price it.",
            )
        region, first_pallet = hit
        quote = wbs_tier_quote(
            plan, dest_zip, rates, first_pallet=first_pallet, region=region, origin=setup.origin,
        )
        if quote is None:
            return WbsView(True, setup.problems, None, "", (), "", "This plan has no pallets to price on the WBS truck.")
    else:
        if zone is None and measure is not None:
            place = " ".join(str(destination or dest_zip or "").split())
            try:
                drive = measure(place) if place else None
            except Exception as error:
                message = str(error).strip() or "The map did not return a driving distance, so no WBS price was guessed."
                return WbsView(True, setup.problems, None, "", (), "", message)
            if drive is None:
                return WbsView(
                    True, setup.problems, None, "", (), "",
                    "The ship-to could not be located, so no WBS miles were priced.",
                )
            if not _miles_ok(drive.miles, setup.delivery_radius_miles):
                return WbsView(
                    True, setup.problems, None, "", (), "",
                    f"{drive.origin} is {drive.miles:g} one-way miles away, outside the "
                    f"{setup.delivery_radius_miles:g} mile delivery area. Priority1 can still price it.",
                )
            zone = DeliveryZone(normalize_zip(dest_zip) or str(dest_zip), drive.origin, float(drive.miles))
            rates = replace(setup.rates, zones=setup.rates.zones + (zone,))
            distance_note = drive.address
        if zone is None:
            if not setup.rates.zones:
                return WbsView(True, setup.problems, None, "", (), "", _NO_ZONES)
            return WbsView(
                True, setup.problems, None, "", (), "",
                "This ZIP is outside the WBS delivery area. Priority1 can still price it.",
            )
        quote = wbs_delivery_quote(
            plan, dest_zip, rates, radius_miles=setup.delivery_radius_miles, origins=setup.served_origins,
        )
        if quote is None:
            return WbsView(True, setup.problems, None, "", (), "", "This plan has no pallets to price on the WBS truck.")
        if distance_note:
            quote = replace(quote, measured=True)
    cold = cold_chain_of(lines, reefer)
    decision = assign_truck(
        ship_to=dest_zip, plan=plan, cold_chain=cold, fleet=default_fleet(), fit_tables=setup.fit_tables,
    )
    offers: tuple[PiggybackOffer, ...] = ()
    note = ""
    if setup.piggyback is not None and setup.routes:
        offers = piggyback_routes(
            plan, dest_zip, _routes_for_ship_to(setup.routes, dest_zip), setup.piggyback,
            price=quote.price, fit_tables=setup.fit_tables, cold_chain=cold,
        )
        if not offers:
            note = "No booked route in the rate file can take this load."
    elif setup.piggyback_asked:
        note = "Piggyback is in the rate file, but it needs a discount and booked routes before it can offer one."
    return WbsView(
        True, setup.problems, quote, _truck_text(decision), offers, note, "", distance_note,
        truck_ready=decision.placed,
    )


def matching_piggyback(
    setup: WbsSetup | None, plan, dest_zip: str, lines, saved, reefer: bool = False,
) -> PiggybackOffer | None:
    """The saved route when its combined load still fits that route's truck.

    The offer list is the one ``piggyback_routes`` already builds. A route that
    no longer fits is not replaced with another truck or another discount.
    """

    if not isinstance(saved, dict):
        return None
    truck = str(saved.get("truck") or "").strip()
    when = str(saved.get("route_date") or "").strip()
    if not truck or not when:
        return None
    origin = str(saved.get("origin") or "")
    setup = setup or WbsSetup(found=False)
    if setup.piggyback is None or not setup.routes:
        return None
    offers = piggyback_routes(
        plan, dest_zip, _routes_for_ship_to(setup.routes, dest_zip), setup.piggyback,
        fit_tables=setup.fit_tables, cold_chain=cold_chain_of(lines, reefer),
    )
    for offer in offers:
        if offer.truck == truck and offer.route_date.isoformat() == when and offer.origin == origin:
            return offer
    return None


def piggyback_choice(
    setup: WbsSetup | None, plan, dest_zip: str, choice: str, lines=None, measure=None, destination=None,
    reefer: bool = False, region: str = "",
) -> tuple[WbsTruckQuote | None, PiggybackOffer | None]:
    """The base quote, and the selected piggyback offer when ``choice`` is an index.

    The price comes back from the calculator. ``choice`` only picks which offer.
    """

    view = price_plan(
        setup, plan, dest_zip, lines, measure=measure, destination=destination, reefer=reefer,
        region=region,
    )
    if view.quote is None:
        return None, None
    if choice == "":
        return view.quote, None
    try:
        index = int(choice)
    except ValueError:
        return view.quote, None
    if not 0 <= index < len(view.piggyback):
        return view.quote, None
    return view.quote, view.piggyback[index]


def _routes_for_ship_to(routes: tuple[ManualRoute, ...], dest_zip: str) -> tuple[ManualRoute, ...]:
    """Use a stored stop distance only when that stop is this ship-to.

    ``distance_miles`` on a rate-file stop is the miles for that stop's ZIP.
    Another stop's miles are not this delivery's miles. Coordinates already
    on the stop are left as they are. Nothing here fills in a coordinate,
    a radius, or a distance the file did not give this ZIP.
    """

    wanted = normalize_zip(dest_zip)
    bound: list[ManualRoute] = []
    for route in routes:
        stops = tuple(
            replace(stop, distance_miles=None)
            if stop.distance_miles is not None and normalize_zip(stop.zip) != wanted
            else stop
            for stop in route.stops
        )
        bound.append(route if stops == route.stops else replace(route, stops=stops))
    return tuple(bound)


def _truck_text(decision: RouteDecision) -> str:
    if decision.placed and decision.truck:
        return f"Assigned to {decision.truck}."
    if decision.missing:
        return f"{decision.status}. Missing: {', '.join(decision.missing)}."
    if decision.reason:
        return f"{decision.reason[0].upper()}{decision.reason[1:]}."
    return decision.status


def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _radius(raw: dict) -> tuple[float | None, list[str]]:
    """The delivery cap. Omitted means the 3-hour estimate. A bad value is not replaced."""

    if "delivery_radius_miles" not in raw:
        return DELIVERY_RADIUS_MILES, []
    number = _finite(raw.get("delivery_radius_miles"))
    if number is None or number <= 0:
        return None, ["delivery_radius_miles must be a number of miles greater than zero."]
    return number, []


def _served_origins(raw: dict) -> tuple[dict[str, str] | None, list[str]]:
    """Who has a fleet. Omitted means Ashland, Hammonton NJ, and Penn Yan NY."""

    if "served_origins" not in raw:
        return default_served_origins(), []
    value = raw.get("served_origins")
    if not isinstance(value, dict) or not value:
        return None, ["served_origins must name the warehouses that have a fleet."]
    mapping: dict[str, str] = {}
    for name, aliases in value.items():
        label = str(name).strip()
        if not label:
            return None, ["served_origins has a blank warehouse name."]
        names = aliases if isinstance(aliases, list) else [label]
        for item in (label, *names):
            key = origin_key(str(item))
            if key:
                mapping[key] = label
    if not mapping:
        return None, ["served_origins must name the warehouses that have a fleet."]
    return mapping, []


def _fleet(raw: dict, rate_file: Path) -> tuple[dict | None, list[str]]:
    """ZIP to (region, first-pallet price). Absent tiers leave the mile path alone."""

    if "fleet_tiers" not in raw:
        return None, []
    tiers = raw.get("fleet_tiers")
    if not isinstance(tiers, list) or not tiers:
        return None, ["fleet_tiers must list the regions and their first-pallet prices."]
    prices: dict[str, float] = {}
    problems: list[str] = []
    seen: set[str] = set()
    for tier in tiers:
        if not isinstance(tier, dict):
            problems.append("Each fleet tier must name a region, a first-pallet price, and its localities.")
            continue
        region = str(tier.get("region") or "").strip()
        price = _finite(tier.get("first_pallet"))
        localities = tier.get("localities")
        if not region or price is None or price < 0 or not isinstance(localities, list) or not localities:
            problems.append(f"The fleet tier {region or '(unnamed)'} needs a region, a first-pallet price, and localities.")
            continue
        if region in prices:
            problems.append(f"The fleet tier {region} is listed twice.")
        prices[region] = price
        for name in localities:
            key = str(name).strip()
            if not key or key in seen:
                problems.append(f"{key or 'A blank locality'} is in more than one fleet tier.")
            seen.add(key)
    table = rate_file.parent / "va_zip_region.csv"
    if not table.is_file():
        return None, problems + ["The ZIP region table is missing, so no fleet tier was priced."]
    fleet: dict[str, tuple[str, float]] = {}
    try:
        with table.open(newline="") as handle:
            for row in csv.DictReader(handle):
                zip_code = normalize_zip(row.get("zip"))
                region = str(row.get("region") or "").strip()
                if zip_code is None or region not in prices:
                    problems.append(f"The ZIP region table has a row that is not a fleet tier: {row.get('zip')} {region}.")
                    continue
                fleet[zip_code] = (region, prices[region])
    except OSError:
        return None, problems + ["The ZIP region table could not be read."]
    if problems:
        return None, problems
    return fleet, []


def _zones(raw) -> tuple[list[DeliveryZone], list[str]]:
    if raw is None:
        return [], ["The WBS rate file needs a zones list."]
    if not isinstance(raw, list):
        return [], ["The WBS rate file needs a zones list."]
    if not raw:
        return [], []
    zones: list[DeliveryZone] = []
    problems: list[str] = []
    for index, row in enumerate(raw, start=1):
        if not isinstance(row, dict):
            problems.append(f"Zone {index} must be an object with zip, origin, and miles.")
            continue
        miles = _finite(row.get("miles"))
        origin = str(row.get("origin") or "").strip()
        zip_code = str(row.get("zip") or "").strip()
        if not origin or not zip_code or miles is None:
            problems.append(f"Zone {index} needs a zip, an origin, and miles.")
            continue
        zones.append(DeliveryZone(zip_code, origin, miles))
    return zones, problems


def _fit_tables(raw) -> tuple[dict | None, list[str]]:
    if not isinstance(raw, dict):
        return None, ["fit_tables must be an object of truck name to [standard, can] pairs."]
    tables: dict[str, list[tuple[int, int]]] = {}
    for name, pairs in raw.items():
        if not isinstance(pairs, list):
            return None, [f"The fit table for {name} must be a list of [standard, can] pairs."]
        cleaned = []
        for pair in pairs:
            if (
                not isinstance(pair, (list, tuple)) or len(pair) != 2
                or isinstance(pair[0], bool) or isinstance(pair[1], bool)
                or not isinstance(pair[0], int) or not isinstance(pair[1], int)
                or pair[0] < 0 or pair[1] < 0
            ):
                return None, [f"The fit table for {name} must list [standard, can] counts."]
            cleaned.append((pair[0], pair[1]))
        tables[str(name)] = cleaned
    return tables, []


def _piggyback(raw) -> tuple[PiggybackConfig | None, list[str]]:
    if not isinstance(raw, dict):
        return None, ["piggyback must be an object with a radius, a date window, and one discount."]
    radius = _finite(raw.get("radius_miles"))
    start, end = _date(raw.get("window_start")), _date(raw.get("window_end"))
    percent = raw.get("discount_percent")
    dollars = raw.get("discount_dollars")
    problems = []
    if radius is None or radius <= 0 or start is None or end is None:
        problems.append("piggyback needs radius_miles and a window_start and window_end.")
    if (percent is None) == (dollars is None):
        problems.append("piggyback needs discount_percent or discount_dollars, and only one of them.")
        return None, problems
    discount_percent = _finite(percent) if percent is not None else None
    discount_dollars = _finite(dollars) if dollars is not None else None
    if percent is not None and discount_percent is None:
        problems.append("piggyback discount_percent must be a number.")
    if dollars is not None and discount_dollars is None:
        problems.append("piggyback discount_dollars must be a number.")
    if problems or start is None or end is None or radius is None:
        return None, problems
    return PiggybackConfig(radius, start, end, discount_percent, discount_dollars), []


def _routes(raw) -> tuple[list[ManualRoute], list[str]]:
    if not isinstance(raw, list):
        return [], ["routes must be a list."]
    routes: list[ManualRoute] = []
    problems: list[str] = []
    for index, row in enumerate(raw, start=1):
        if not isinstance(row, dict):
            problems.append(f"Route {index} must be an object.")
            continue
        when = _date(row.get("date"))
        truck = str(row.get("truck") or "").strip()
        if when is None or not truck:
            problems.append(f"Route {index} needs a date and a truck.")
            continue
        stops, stop_problem = _stops(row.get("stops"), index)
        if stop_problem:
            problems.append(stop_problem)
            continue
        standard, standard_problem = _optional_count(row, "standard_pallets", index)
        can, can_problem = _optional_count(row, "can_pallets", index)
        weight, weight_problem = _optional_weight(row, index)
        problem = standard_problem or can_problem or weight_problem
        if problem:
            problems.append(problem)
            continue
        routes.append(ManualRoute(
            date=when, truck=truck, origin=str(row.get("origin") or "").strip(),
            stops=tuple(stops), booked=bool(row.get("booked", True)),
            standard_pallets=standard, can_pallets=can, weight_lb=weight,
        ))
    return routes, problems


def _stops(raw, route_index: int) -> tuple[list[RouteStop], str | None]:
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return [], f"Route {route_index} stops must be a list."
    stops: list[RouteStop] = []
    for index, row in enumerate(raw, start=1):
        if not isinstance(row, dict):
            return [], f"Route {route_index} stop {index} must be an object."
        distance, distance_problem = _optional_weight_key(row, "distance_miles", f"Route {route_index} stop {index} distance_miles")
        if distance_problem:
            return [], distance_problem
        standard, standard_problem = _optional_count(row, "standard_pallets", route_index)
        can, can_problem = _optional_count(row, "can_pallets", route_index)
        weight, weight_problem = _optional_weight(row, route_index)
        problem = standard_problem or can_problem or weight_problem
        if problem:
            return [], problem
        stops.append(RouteStop(
            distance_miles=distance, zip=str(row.get("zip") or "").strip() or None,
            customer=str(row.get("customer") or ""), so_number=str(row.get("so_number") or ""),
            standard_pallets=standard, can_pallets=can, weight_lb=weight,
            lat=_finite(row.get("lat")) if "lat" in row else None,
            lon=_finite(row.get("lon")) if "lon" in row else None,
        ))
    return stops, None


def _optional_count(raw: dict, key: str, index: int) -> tuple[int | None, str | None]:
    if key not in raw or raw[key] is None or raw[key] == "":
        return None, None
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None, f"Route {index} {key} must be a whole number, or left out."
    return value, None


def _optional_weight(raw: dict, index: int) -> tuple[float | None, str | None]:
    return _optional_weight_key(raw, "weight_lb", f"Route {index} weight_lb")


def _optional_weight_key(raw: dict, key: str, label: str) -> tuple[float | None, str | None]:
    if key not in raw or raw[key] is None or raw[key] == "":
        return None, None
    number = _finite(raw.get(key))
    if number is None:
        return None, f"{label} must be a number, or left out."
    return number, None


def _date(value) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None
