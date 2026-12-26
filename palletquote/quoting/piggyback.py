"""Piggyback matching for a booked route.

A manual route record is valid input until a shipping calendar exists. A
route qualifies when it is booked, a stop is within the configured radius,
the date is inside the configured window and not before today, and the truck
still has room.
The discount is a configured percent or a configured dollar amount.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from palletquote.quoting.fleet import Truck, _positive_finite, default_fleet, has_ship_to, load_fits


@dataclass(frozen=True, slots=True)
class RouteStop:
    """One stop. ``distance_miles`` is the miles from this stop to the new ship-to.

    Pallet counts and ``weight_lb`` stay None until the booked cargo is known.
    Zero is an empty stop, not a stand-in for a missing figure.
    """

    distance_miles: float | None = None
    lat: float | None = None
    lon: float | None = None
    zip: str | None = None
    customer: str = ""
    so_number: str = ""
    standard_pallets: int | None = None
    can_pallets: int | None = None
    weight_lb: float | None = None


@dataclass(frozen=True, slots=True)
class ManualRoute:
    """A booked route supplied by hand, or later by the shipping calendar.

    Route-level pallet counts and weight, when set, replace the stop totals.
    Leave them as None to add the stops. An omitted figure stays unknown.
    """

    date: date | datetime
    truck: str
    origin: str = ""
    stops: tuple[RouteStop, ...] = ()
    booked: bool = True
    standard_pallets: int | None = None
    can_pallets: int | None = None
    weight_lb: float | None = None


@dataclass(frozen=True, slots=True)
class PiggybackConfig:
    """Radius, date window, and one discount. Set percent or dollars, not both.

    ``discount_percent`` is in percent points: 10 means ten percent.
    ``discount_dollars`` is a currency amount. Neither has a default rate.
    """

    radius_miles: float
    window_start: date
    window_end: date
    discount_percent: float | None = None
    discount_dollars: float | None = None


@dataclass(frozen=True, slots=True)
class PiggybackOffer:
    truck: str
    distance_miles: float
    discount: float | None
    price: float | None
    discounted_price: float | None
    route_date: date
    origin: str


def discount_amount(price: float, config: PiggybackConfig) -> float:
    """Dollars off ``price`` using whichever discount the config carries."""

    if config.discount_percent is not None and config.discount_dollars is not None:
        raise ValueError("set discount_percent or discount_dollars, not both")
    if config.discount_percent is not None:
        return price * (config.discount_percent / 100.0)
    if config.discount_dollars is not None:
        return config.discount_dollars
    return 0.0


def piggyback_routes(
    plan,
    ship_to,
    routes: Sequence[ManualRoute],
    config: PiggybackConfig,
    fleet: Sequence[Truck] | None = None,
    *,
    price: float | None = None,
    fit_tables: Mapping[str, Iterable[tuple[int, int]]] | None = None,
    cold_chain: bool | None = None,
    today: date | None = None,
) -> tuple[PiggybackOffer, ...]:
    """Booked routes that can take this plan, nearest stop first.

    An incomplete pallet mix or a missing ship-to produces no offer, so the
    order is not placed on a route. A blank cold-chain flag is dry freight.
    A reefer load is offered only on a refrigerated truck.
    """

    incoming = _plan_load(plan)
    if incoming is None or not has_ship_to(ship_to):
        return ()
    current = date.today() if today is None else _as_date(today)
    refrigerated = cold_chain is True
    trucks = tuple(default_fleet() if fleet is None else fleet)
    offers: list[tuple[float, PiggybackOffer]] = []
    for route in routes:
        if not route.booked or not _in_window(route.date, config) or _as_date(route.date) < current:
            continue
        truck = _truck_named(trucks, route.truck)
        if truck is None or not truck.available:
            continue
        if refrigerated and not truck.refrigerated:
            continue
        distance = _nearest_stop(route, ship_to, config.radius_miles)
        if distance is None:
            continue
        booked = _route_load(route)
        if booked is None:
            continue
        combined_standard = booked[0] + incoming[0]
        combined_can = booked[1] + incoming[1]
        combined_weight = booked[2] + incoming[2]
        table = _table_for(truck, fit_tables)
        if not load_fits(
            truck, combined_standard, combined_can, combined_weight, fit_table=table, stated_caps=not fit_tables,
        ):
            continue
        taken = None if price is None else discount_amount(price, config)
        discounted = None if price is None or taken is None else price - taken
        offers.append(
            (
                distance,
                PiggybackOffer(
                    truck=truck.name,
                    distance_miles=distance,
                    discount=taken,
                    price=price,
                    discounted_price=discounted,
                    route_date=_as_date(route.date),
                    origin=route.origin,
                ),
            )
        )
    offers.sort(key=lambda item: (item[0], item[1].route_date.toordinal(), item[1].truck))
    return tuple(offer for _, offer in offers)


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle miles between two WGS84 points."""

    radius = 3958.7613
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _plan_load(plan) -> tuple[int, int, float] | None:
    pallets = getattr(plan, "pallets", None) if plan is not None else None
    if not pallets:
        return None
    standard = 0
    can = 0
    weight = 0.0
    for pallet in pallets:
        kind = getattr(pallet, "pallet_type", None)
        if kind == "standard":
            standard += 1
        elif kind == "can":
            can += 1
        else:
            return None
        if not _positive_finite(getattr(pallet, "weight_lb", None)):
            return None
        weight += float(pallet.weight_lb)
    return standard, can, weight


def _route_load(route: ManualRoute) -> tuple[int, int, float] | None:
    if route.weight_lb is None and not _stop_weights_ok(route.stops):
        return None
    standard = _known_total(route.stops, "standard_pallets", route.standard_pallets)
    can = _known_total(route.stops, "can_pallets", route.can_pallets)
    weight = _known_total(route.stops, "weight_lb", route.weight_lb)
    if standard is None or can is None or weight is None:
        return None
    if standard < 0 or can < 0 or not _booked_weight_ok(weight, standard + can):
        return None
    return standard, can, float(weight)


def _stop_weights_ok(stops: tuple[RouteStop, ...]) -> bool:
    """Each stop's weight has to fit that stop before the stops are added.

    Missing pallet counts do not skip a weight that will be summed. A negative
    or non-finite weight fails either way. Zero is kept only when this stop's
    own counts are both known and empty.
    """

    for stop in stops:
        standard = stop.standard_pallets
        can = stop.can_pallets
        weight = stop.weight_lb
        if weight is None:
            continue
        if standard is None or can is None:
            if not _positive_finite(weight):
                return False
            continue
        if standard < 0 or can < 0 or not _booked_weight_ok(weight, standard + can):
            return False
    return True


def _known_total(stops: tuple[RouteStop, ...], name: str, override):
    if override is not None:
        return override
    if not stops:
        return None
    total = 0
    for stop in stops:
        value = getattr(stop, name)
        if value is None:
            return None
        total += value
    return total


def _booked_weight_ok(weight, pallets: int) -> bool:
    """A known booked weight. Zero is allowed only when no pallets are booked."""

    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
        return False
    if not math.isfinite(weight) or weight < 0:
        return False
    if weight == 0:
        return pallets == 0
    return True


def _nearest_stop(route: ManualRoute, ship_to, radius: float) -> float | None:
    nearest: float | None = None
    for stop in route.stops:
        distance = _stop_distance(stop, ship_to)
        if distance is None or distance > radius:
            continue
        if nearest is None or distance < nearest:
            nearest = distance
    return nearest


def _stop_distance(stop: RouteStop, ship_to) -> float | None:
    if stop.distance_miles is not None:
        return float(stop.distance_miles)
    ship_lat = _destination_value(ship_to, "lat")
    ship_lon = _destination_value(ship_to, "lon")
    if None not in (stop.lat, stop.lon, ship_lat, ship_lon):
        return haversine_miles(float(stop.lat), float(stop.lon), float(ship_lat), float(ship_lon))
    return None


def _destination_value(ship_to, name: str):
    if isinstance(ship_to, Mapping):
        return ship_to.get(name)
    return getattr(ship_to, name, None)


def _in_window(when: date | datetime, config: PiggybackConfig) -> bool:
    day = _as_date(when)
    return config.window_start <= day <= config.window_end


def _as_date(when: date | datetime) -> date:
    if isinstance(when, datetime):
        return when.date()
    return when


def _truck_named(fleet: Sequence[Truck], name: str) -> Truck | None:
    key = name.strip().casefold()
    for truck in fleet:
        if truck.name.casefold() == key:
            return truck
    return None


def _table_for(truck: Truck, fit_tables) -> Iterable[tuple[int, int]] | None:
    if not fit_tables:
        return None
    for key, pairs in fit_tables.items():
        if str(key).strip().casefold() == truck.name.casefold():
            return pairs
    return None
