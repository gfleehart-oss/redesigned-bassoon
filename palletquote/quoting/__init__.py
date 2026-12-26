"""Carrier ranking, WBS truck rates, fleet fit, and piggyback discounts."""

from palletquote.quoting.fleet import assign_truck, default_fleet, load_fits
from palletquote.quoting.piggyback import piggyback_routes
from palletquote.quoting.rank import markup_for, rank_quotes
from palletquote.quoting.wbs_truck import lookup_delivery_zone, lookup_zone, wbs_delivery_quote, wbs_truck_quote

__all__ = [
    "assign_truck",
    "default_fleet",
    "load_fits",
    "lookup_delivery_zone",
    "lookup_zone",
    "markup_for",
    "piggyback_routes",
    "rank_quotes",
    "wbs_delivery_quote",
    "wbs_truck_quote",
]
