"""WBS truck routes that could take a quote.

Routes come from a JSON file until the Cigo read is connected. A route is
suggested when it runs in the next 8 business days, on or before the
needed-by date, within 20 miles of the line from the warehouse through its
stops and back, and the truck has room. A rush order gets no suggestion.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from integrations.driving import WAREHOUSES, zip_point
from palletquote.quoting.fleet import default_fleet, load_fits
from web.wbs import loose_stragglers

LOOKAHEAD_BUSINESS_DAYS = 8
MAX_OFF_ROUTE_MILES = 20.0


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def holidays(year: int) -> set[date]:
    """Major US holidays WBS closes for. A weekend holiday moves to Friday or Monday."""

    memorial = date(year, 5, 31)
    memorial -= timedelta(days=memorial.weekday())
    fixed = [date(year, 1, 1), date(year, 7, 4), date(year, 12, 25), date(year + 1, 1, 1)]
    days = {day - timedelta(days=1) if day.weekday() == 5 else day + timedelta(days=1) if day.weekday() == 6 else day
            for day in fixed}
    days |= {memorial, _nth_weekday(year, 9, 0, 1), _nth_weekday(year, 11, 3, 4)}
    return days


def is_business_day(day: date) -> bool:
    return day.weekday() < 5 and day not in holidays(day.year)


def business_days_ahead(today: date, count: int = LOOKAHEAD_BUSINESS_DAYS) -> list[date]:
    days: list[date] = []
    day = today
    while len(days) < count:
        day += timedelta(days=1)
        if is_business_day(day):
            days.append(day)
    return days


@dataclass(frozen=True)
class Stop:
    zip: str = ""
    lat: float | None = None
    lon: float | None = None
    customer: str = ""


@dataclass(frozen=True)
class Route:
    id: str
    date: date
    truck: str = ""
    origin: str = "Ashland"
    stops: tuple[Stop, ...] = ()
    standard_pallets: int | None = None
    can_pallets: int | None = None
    weight_lb: float | None = None


@dataclass(frozen=True)
class Suggestion:
    route: Route
    miles: float
    room_known: bool


class FileRoutes:
    """Routes from a JSON file, read again on every call so a change shows on the next page load."""

    def __init__(self, path):
        self.path = Path(path)

    def __call__(self) -> tuple[list[Route], str]:
        if not self.path.is_file():
            return [], "No route list is connected yet, so no routes can be suggested."
        try:
            raw = json.loads(self.path.read_text())
            return [_route(row) for row in raw["routes"]], ""
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return [], "The route list could not be read, so no routes are suggested."


def _route(row: dict) -> Route:
    number = lambda key: None if row.get(key) is None else float(row[key])
    count = lambda key: None if row.get(key) is None else int(row[key])
    return Route(
        id=str(row["id"]), date=date.fromisoformat(row["date"]), truck=str(row.get("truck") or ""),
        origin=str(row.get("origin") or "Ashland"),
        stops=tuple(
            Stop(zip=str(s.get("zip") or ""), lat=s.get("lat"), lon=s.get("lon"), customer=str(s.get("customer") or ""))
            for s in row.get("stops", [])
        ),
        standard_pallets=count("standard_pallets"), can_pallets=count("can_pallets"), weight_lb=number("weight_lb"),
    )


def _miles_to_segment(point, a, b) -> float:
    """Miles from a point to the straight segment a-b, flattened around the point."""

    scale = math.cos(math.radians(point[0])) * 69.172
    ax, ay = (a[1] - point[1]) * scale, (a[0] - point[0]) * 69.0
    bx, by = (b[1] - point[1]) * scale, (b[0] - point[0]) * 69.0
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if not length else max(0.0, min(1.0, -(ax * dx + ay * dy) / length))
    return math.hypot(ax + t * dx, ay + t * dy)


def off_route_miles(route: Route, ship_zip: str) -> float | None:
    point = zip_point(ship_zip)
    home = next(((lat, lon) for name, _a, lat, lon in WAREHOUSES if name.lower() == route.origin.lower()), None)
    if point is None or home is None:
        return None
    line = [home]
    for stop in route.stops:
        spot = (stop.lat, stop.lon) if stop.lat is not None and stop.lon is not None else zip_point(stop.zip)
        if spot is None:
            return None
        line.append(spot)
    if len(line) < 2:
        return None
    line.append(home)
    return round(min(_miles_to_segment(point, a, b) for a, b in zip(line, line[1:])), 1)


def _room(route: Route, plan, cold: bool) -> tuple[bool, bool]:
    """``(can suggest, room is known)``. An unknown count is shown as unknown, never as room."""

    truck = next((t for t in default_fleet() if t.name.lower() == route.truck.lower()), None)
    if cold and (truck is None or not truck.refrigerated):
        return False, False
    if truck is None:
        return True, False
    if not truck.available:
        return False, False
    if route.standard_pallets is None or route.can_pallets is None or route.weight_lb is None:
        return True, False
    pallets = loose_stragglers(plan)[0].pallets  # loose boxes take no pallet spot
    can = route.can_pallets + sum(1 for p in pallets if p.pallet_type == "can")
    standard = route.standard_pallets + sum(1 for p in pallets if p.pallet_type != "can")
    weight = route.weight_lb + sum(p.weight_lb for p in plan.pallets)
    if weight > truck.max_weight_lb:
        return False, True
    if standard and can and not (truck.fit_table or (truck.bed_length_in and truck.bed_width_in)):
        # No mixed load table for this truck: only a count over one type's cap rules it out.
        over = (truck.max_standard is not None and standard > truck.max_standard) or (
            truck.max_can is not None and can > truck.max_can)
        return not over, over
    return load_fits(truck, standard, can, weight), True


def suggest(routes, plan, ship_zip: str, needed_by: date, today: date, *, cold: bool = False, vetoed=()) -> list[Suggestion]:
    window = set(business_days_ahead(today))
    found: list[Suggestion] = []
    for route in routes:
        if route.id in vetoed or route.date not in window or route.date > needed_by:
            continue
        miles = off_route_miles(route, ship_zip)
        if miles is None or miles > MAX_OFF_ROUTE_MILES:
            continue
        ok, known = _room(route, plan, cold)
        if ok:
            found.append(Suggestion(route, miles, known))
    return sorted(found, key=lambda s: (s.route.date, s.miles, s.route.id))
