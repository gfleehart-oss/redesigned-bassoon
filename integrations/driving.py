"""Straight-line miles from a WBS warehouse to the ship-to ZIP.

The ZIP is looked up in a local Census centroid table. The street, city, and
state never leave the server, and nothing is sent to a map service.
"""

from __future__ import annotations

import csv
import gzip
import re
from dataclasses import dataclass
from pathlib import Path

from palletquote.quoting.piggyback import haversine_miles

_ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_CENTROIDS = Path(__file__).resolve().parent.parent / "config" / "zip_centroids.csv.gz"
_table: dict[str, tuple[float, float]] | None = None

# Points located for the street addresses Greg supplied. They are the warehouse
# locations, not ZIP centers. Ashland is the OpenStreetMap point for 12015 North
# Lakeridge Parkway. Hammonton and Penn Yan are the Census points for those streets.
WAREHOUSES = (
    ("Ashland", "12015 N Lakeridge Pkwy Suite 100, Ashland, VA 23005", 37.726464, -77.460726),
    ("Hammonton NJ", "373 S White Horse Pike, Hammonton, NJ 08037", 39.706916, -74.850303),
    ("Penn Yan NY", "240 North Ave, Penn Yan, NY 14527", 42.669746, -77.055299),
)


class DistanceError(RuntimeError):
    """The ZIP table could not be read. No miles were filled in."""


@dataclass(frozen=True)
class Drive:
    origin: str
    address: str
    miles: float


def _zip_code(text: str) -> str | None:
    match = _ZIP.search(text or "")
    return match.group(1) if match else None


def _centroids() -> dict[str, tuple[float, float]]:
    global _table
    if _table is not None:
        return _table
    table: dict[str, tuple[float, float]] = {}
    try:
        with gzip.open(_CENTROIDS, "rt", newline="") as handle:
            for row in csv.reader(handle):
                if len(row) < 3:
                    continue
                table[row[0].zfill(5)] = (float(row[1]), float(row[2]))
    except (OSError, ValueError) as error:
        raise DistanceError("The ZIP table could not be read, so no WBS miles were priced.") from error
    _table = table
    return table


class DrivingDistance:
    """Nearest warehouse by straight-line miles to the center of the ship-to ZIP."""

    def __init__(self, warehouses=WAREHOUSES):
        self.warehouses = tuple(warehouses)

    def __call__(self, destination: str) -> Drive | None:
        zip_code = _zip_code(destination)
        if zip_code is None:
            return None
        point = _centroids().get(zip_code)
        if point is None:
            return None
        nearest: Drive | None = None
        for name, address, lat, lon in self.warehouses:
            miles = round(haversine_miles(lat, lon, point[0], point[1]), 1)
            drive = Drive(name, address, miles)
            if nearest is None or drive.miles < nearest.miles:
                nearest = drive
        return nearest


def zip_point(text: str) -> tuple[float, float] | None:
    """Latitude and longitude of the ZIP center, or None when the ZIP is not in the table."""

    zip_code = _zip_code(text)
    return None if zip_code is None else _centroids().get(zip_code)
