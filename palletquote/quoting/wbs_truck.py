"""WBS delivery-zone lookup and the four-part truck price.

The zone table and the four rate parts are injected. This module adds no
markup and does not read a fuel index. The fuel surcharge is a hand-set
percent of the pallet charges, rounded half up to the cent. Miles in a zone row are the one-way
delivery trip. The per-mile rate is applied once, not as a round trip.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

# Greg's area is about 3 hours from each warehouse that has a fleet.
# Zone rows store miles, so the cap is an estimate: 3 hours × 50 miles per
# hour of driving. 50 mph is a highway planning speed, not a clocked trip.
# The warehouses have no stored coordinates, so this is not measured.
DELIVERY_HOURS = 3
DELIVERY_MPH_ESTIMATE = 50
DELIVERY_RADIUS_MILES = DELIVERY_HOURS * DELIVERY_MPH_ESTIMATE

@dataclass(frozen=True, slots=True)
class ShipTo:
    zip: str | None = None
    address: str | None = None
    lat: float | None = None
    lon: float | None = None


@dataclass(frozen=True, slots=True)
class DeliveryZone:
    zip: str
    origin: str
    miles: float


@dataclass(frozen=True, slots=True)
class WbsRateConfig:
    """Hand-set rate parts.

    ``extra_pallet_fee`` is per pallet after the first.
    ``fuel_surcharge_percent`` is 64.3 for 64.3 percent.
    """

    initial_pallet_fee: float
    per_mile_rate: float
    extra_pallet_fee: float
    fuel_surcharge_percent: float
    zones: tuple[DeliveryZone, ...]


@dataclass(frozen=True, slots=True)
class WbsTruckQuote:
    """A final WBS price. ``markup`` stays None."""

    carrier: str
    price: float
    initial_pallet_fee: float
    distance_charge: float
    extra_pallet_fee: float
    fuel_surcharge: float
    miles: float
    origin: str
    zip: str
    pallet_count: int
    label: str = "WBS Delivery available"
    markup: float | None = None
    measured: bool = False
    region: str = ""
    fuel_surcharge_percent: float = 0.0

    @property
    def customer_price(self) -> float:
        return self.price


def normalize_zip(value) -> str | None:
    """First five digits, with leading zeros restored. ZIP+4 drops the suffix."""

    if value is None:
        return None
    digits: list[str] = []
    for char in str(value).strip():
        if char.isdigit():
            digits.append(char)
        elif char == "-" and digits:
            break
        elif char.isspace() or char == "-":
            continue
        else:
            return None
    if len(digits) >= 5:
        return "".join(digits[:5])
    if digits:
        return "".join(digits).zfill(5)
    return None


def ship_to_zip(ship_to) -> str | None:
    if ship_to is None:
        return None
    if isinstance(ship_to, str):
        return normalize_zip(ship_to)
    if isinstance(ship_to, Mapping):
        return normalize_zip(ship_to.get("zip"))
    return normalize_zip(getattr(ship_to, "zip", None))


def origin_key(origin: str) -> str:
    return _origin_key(origin)


def default_served_origins() -> dict[str, str]:
    """Warehouse labels the zone table may use.

    Ashland is the VA warehouse already named in this app. Hammonton is the
    NJ warehouse and Penn Yan is the NY / Finger Lakes warehouse. Pittsburgh
    is not here: it has no fleet.
    """

    groups = {
        "Ashland": ("Ashland", "Ashland VA", "VA"),
        "Hammonton NJ": ("Hammonton", "Hammonton NJ", "NJ"),
        "Penn Yan NY": ("Penn Yan", "Penn Yan NY", "NY", "NYFL"),
    }
    mapping: dict[str, str] = {}
    for label, aliases in groups.items():
        for name in (label, *aliases):
            mapping[_origin_key(name)] = label
    return mapping


def _miles_in_radius(miles, radius_miles: float) -> bool:
    if isinstance(miles, bool) or not isinstance(miles, (int, float)):
        return False
    if not math.isfinite(miles) or miles < 0:
        return False
    return float(miles) <= float(radius_miles)


def lookup_delivery_zone(
    ship_to,
    zones: Sequence[DeliveryZone],
    *,
    radius_miles: float = DELIVERY_RADIUS_MILES,
    origins: Mapping[str, str] | None = None,
) -> DeliveryZone | None:
    """The closest served warehouse for this zip, or None when it is out of area.

    A row counts only when its origin has a fleet and its miles are within
    the delivery radius. Pittsburgh, and any other unnamed origin, does not
    count. Miles above the radius do not count.
    """

    zip_code = ship_to_zip(ship_to)
    if zip_code is None or isinstance(radius_miles, bool) or not isinstance(radius_miles, (int, float)):
        return None
    if not math.isfinite(radius_miles) or radius_miles <= 0:
        return None
    table = default_served_origins() if origins is None else origins
    matches: list[tuple[float, str, DeliveryZone]] = []
    for zone in zones:
        if normalize_zip(zone.zip) != zip_code:
            continue
        label = table.get(_origin_key(zone.origin))
        if label is None or not _miles_in_radius(zone.miles, radius_miles):
            continue
        matches.append((float(zone.miles), label, zone))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], item[1]))
    return matches[0][2]


def lookup_zone(origin: str, ship_to, zones: Sequence[DeliveryZone]) -> DeliveryZone | None:
    """The zone row for this origin and zip, or None when the zip is out of zone."""

    zip_code = ship_to_zip(ship_to)
    if zip_code is None or not str(origin or "").strip():
        return None
    origin_key = _origin_key(origin)
    for zone in zones:
        if normalize_zip(zone.zip) == zip_code and _origin_key(zone.origin) == origin_key:
            return zone
    return None


def _quote_from_zone(plan, zone: DeliveryZone, origin: str, config: WbsRateConfig) -> WbsTruckQuote | None:
    """The one price formula. Miles are charged once, for the delivery trip."""

    pallets = getattr(plan, "pallets", None) if plan is not None else None
    if not pallets:
        return None
    pallet_count = len(pallets)
    distance_charge = config.per_mile_rate * zone.miles
    extra = config.extra_pallet_fee * max(pallet_count - 1, 0)
    fuel, price = _add_fuel(config.initial_pallet_fee + distance_charge + extra, config.fuel_surcharge_percent)
    return WbsTruckQuote(
        carrier="WBS Truck",
        price=price,
        initial_pallet_fee=config.initial_pallet_fee,
        distance_charge=distance_charge,
        extra_pallet_fee=extra,
        fuel_surcharge=fuel,
        fuel_surcharge_percent=config.fuel_surcharge_percent,
        miles=zone.miles,
        origin=origin,
        zip=normalize_zip(zone.zip) or "",
        pallet_count=pallet_count,
        markup=None,
    )


def wbs_tier_quote(
    plan, ship_to, config: WbsRateConfig, *, first_pallet: float, region: str, origin: str,
) -> WbsTruckQuote | None:
    """First-pallet region price, plus the extra-pallet fee, then the fuel surcharge.

    The region price replaces the spot fee and the mileage charge. Those are
    not added again. A plan with no pallets is not priced.
    """

    pallets = getattr(plan, "pallets", None) if plan is not None else None
    if not pallets:
        return None
    if isinstance(first_pallet, bool) or not isinstance(first_pallet, (int, float)):
        return None
    if not math.isfinite(first_pallet) or first_pallet < 0:
        return None
    pallet_count = len(pallets)
    extra = config.extra_pallet_fee * max(pallet_count - 1, 0)
    fuel, price = _add_fuel(float(first_pallet) + extra, config.fuel_surcharge_percent)
    return WbsTruckQuote(
        carrier="WBS Truck",
        price=price,
        initial_pallet_fee=float(first_pallet),
        distance_charge=0.0,
        extra_pallet_fee=extra,
        fuel_surcharge=fuel,
        fuel_surcharge_percent=config.fuel_surcharge_percent,
        miles=0.0,
        origin=str(origin).strip(),
        zip=normalize_zip(ship_to) or "",
        pallet_count=pallet_count,
        markup=None,
        region=str(region).strip(),
    )


def wbs_truck_quote(plan, origin, ship_to, config: WbsRateConfig) -> WbsTruckQuote | None:
    """Price one plan on our truck, or return None when the zip is out of zone.

    Price is the spot fee, plus miles times the distance rate, plus the extra
    pallet fee for every pallet after the first, then the hand-set fuel
    surcharge percent on that total. Nothing else is added. A plan with no pallets is not priced.
    Accessorials are not a rate part.
    """

    zone = lookup_zone(origin, ship_to, config.zones)
    if zone is None:
        return None
    return _quote_from_zone(plan, zone, str(origin).strip(), config)


def wbs_delivery_quote(
    plan,
    ship_to,
    config: WbsRateConfig,
    *,
    radius_miles: float = DELIVERY_RADIUS_MILES,
    origins: Mapping[str, str] | None = None,
) -> WbsTruckQuote | None:
    """Price a plan from the nearest in-area warehouse, or return None.

    Uses the same four rate parts as ``wbs_truck_quote``. A zip that is only
    near a warehouse with no fleet, or farther than the radius, is not priced.
    """

    zone = lookup_delivery_zone(ship_to, config.zones, radius_miles=radius_miles, origins=origins)
    if zone is None:
        return None
    table = default_served_origins() if origins is None else origins
    label = table.get(_origin_key(zone.origin), str(zone.origin).strip())
    return _quote_from_zone(plan, zone, label, config)


def _add_fuel(charges: float, percent: float) -> tuple[float, float]:
    """The surcharge and the total, in cents. A half cent rounds up."""

    cent = Decimal("0.01")
    base = Decimal(str(charges)).quantize(cent, rounding=ROUND_HALF_UP)
    fuel = (base * Decimal(str(percent)) / 100).quantize(cent, rounding=ROUND_HALF_UP)
    return float(fuel), float(base + fuel)


def _origin_key(origin: str) -> str:
    return " ".join(str(origin).strip().casefold().split())
