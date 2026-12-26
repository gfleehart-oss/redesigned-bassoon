"""Rate runs, the reasons behind each pick, and the re-quote before booking.

No HTTP lives here: the Priority1 client is passed in, so tests use a fake.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta

from integrations.priority1 import (
    Offer,
    failed_carriers,
    offers_from_response,
    rate_request,
    throttled_carriers,
)
from palletquote import Quote, Reading, confirm_quote, markup_for, rank_quotes

# (lower bound, markup) in order; display only, a test keeps it equal to markup_for.
TIERS = ((0.0, 78.0), (150.0, 90.0), (250.0, 112.0), (400.0, 152.0), (800.0, 262.0), (1500.01, 379.0))
ROLE_TITLES = {"cheapest": "Cheapest", "fastest": "Fastest", "best_balance": "Best balance"}


class RateError(RuntimeError):
    """The carrier service gave no usable answer. The message is safe to show."""


def markup_tier(cost: float) -> dict:
    """The tier a carrier cost falls in, and how far it is from the next one."""

    markup = markup_for(cost)
    index = max(i for i, (low, m) in enumerate(TIERS) if m == markup)
    nxt = TIERS[index + 1] if index + 1 < len(TIERS) else None
    info = {"markup": markup, "next_markup": None, "room": None}
    if nxt:
        info["next_markup"] = nxt[1]
        info["room"] = round(nxt[0] - cost if nxt[0] != 1500.01 else 1500.0 - cost, 2)
    return info


def parse_day(text: str | None) -> date | None:
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime((text or "").strip()[: 19 if "T" in (text or "") else 10], fmt).date()
        except ValueError:
            continue
    return None


def delivery_day(offer: dict, pickup: date) -> tuple[date | None, bool]:
    """``(date, estimated)``. The carrier's own date wins; otherwise pickup plus transit days."""

    given = parse_day(offer.get("delivery_date"))
    if given:
        return given, False
    days = offer.get("transit_days")
    if days is None:
        return None, True
    day = pickup
    left = int(days)
    while left > 0:
        day += timedelta(days=1)
        if day.weekday() < 5:
            left -= 1
    return day, True


def offer_dict(offer: Offer) -> dict:
    data = dataclasses.asdict(offer)
    data["charges"] = [list(c) for c in offer.charges]
    return data


def run_rates(client, plan, origin_zip: str, dest_zip: str, pickup: date, accessorials=(), reliability=None) -> dict:
    """Ask Priority1 for rates and rank them. Returns a JSON-safe record of everything shown."""

    request = rate_request(plan.handoff, origin_zip, dest_zip, pickup, tuple(accessorials))
    try:
        status, body = client.rates(request)
    except RuntimeError as error:
        raise RateError(str(error)) from None
    if status != 200 or not isinstance(body, dict):
        raise RateError(f"Priority1 answered with HTTP {status} and no rates. Check the ZIP codes and try again.")
    offers = offers_from_response(body)
    limited = list(throttled_carriers(body))
    cheapest_per_carrier: dict[str, Offer] = {}
    notes: list[str] = []
    for offer in offers:
        held = cheapest_per_carrier.get(offer.carrier)
        if held is None or offer.total < held.total:
            if held is not None:
                notes.append(f"{offer.carrier} returned more than one service; only the lowest price is ranked.")
            cheapest_per_carrier[offer.carrier] = offer
        else:
            notes.append(f"{offer.carrier} returned more than one service; only the lowest price is ranked.")
    quotes = [Quote(carrier=o.carrier, carrier_cost=o.total, delivery_days=o.transit_days)
              for o in cheapest_per_carrier.values()]
    ranking = rank_quotes(quotes, reliability=reliability)
    scores = dict(ranking.balance_scores)
    picks = []
    for pick in ranking.picks:
        quote = pick.quote
        offer = cheapest_per_carrier[quote.carrier]
        picks.append({
            "role": pick.role,
            "carrier": quote.carrier,
            "offer_id": offer.id,
            "carrier_cost": quote.carrier_cost,
            "markup": quote.markup,
            "customer_price": quote.customer_price,
            "delivery_days": quote.delivery_days,
            "reliability": quote.reliability,
            "reliability_missing": quote.reliability_missing,
            "balance": scores.get(quote.carrier),
            "tier": markup_tier(quote.carrier_cost),
            "why": explain(pick.role, quote, ranking, scores),
        })
    considered = [{
        "carrier": q.carrier, "carrier_cost": q.carrier_cost, "markup": q.markup, "customer_price": q.customer_price,
        "delivery_days": q.delivery_days, "balance": scores.get(q.carrier),
    } for q in ranking.considered]
    return {
        "request": request,
        "pickup": pickup.isoformat(),
        "accessorials": list(accessorials),
        "picks": picks,
        "considered": considered,
        "offers": [offer_dict(o) for o in cheapest_per_carrier.values()],
        "dropped": [list(d) for d in ranking.dropped],
        "flags": list(ranking.flags),
        "failed": [list(f) for f in failed_carriers(body)],
        "throttled": limited,
        "notes": notes,
    }


def explain(role: str, quote: Quote, ranking, scores: dict) -> str:
    """One plain sentence saying why this carrier holds this role."""

    others = [q for q in ranking.considered if q.carrier != quote.carrier]
    if role == "cheapest":
        if not others:
            return "The only carrier that returned a price."
        nxt = min(others, key=lambda q: q.customer_price)
        gap = nxt.customer_price - quote.customer_price
        return f"Lowest price to the customer of {len(others) + 1} carriers; {nxt.carrier} is next, ${gap:,.2f} higher."
    if role == "fastest":
        if not others:
            return "The only carrier that returned a price."
        same = [q for q in others if q.delivery_days == quote.delivery_days]
        base = f"Earliest delivery of {len(others) + 1} carriers at {quote.delivery_days} transit day(s)."
        if same:
            return base + " Tied on days with " + ", ".join(q.carrier for q in same) + "; the lower cost won."
        return base
    score = scores.get(quote.carrier)
    text = "Best mix of price, speed, and reliability"
    if score is not None:
        text += f" (score {score:.2f} of 1.00 at 50% price, 30% speed, 20% reliability)"
    return text + "."


def confirm_selected(client, request: dict, carrier: str, first: dict | None, delays, sleep=None) -> dict:
    """Re-quote the chosen carrier until two clean readings agree. Returns a JSON-safe record.

    ``first`` is the saved reading the salesperson saw (cost, throttled carriers, offer id, and
    that offer's delivery details). The offer id and delivery details returned are from the latest
    clean reading, because that is the quote Priority1 will still honor when the shipment is dispatched.
    """

    latest = {"offer_id": None, "cost": None, "transit_days": None, "delivery_date": None, "service_level": None}

    def remember(offer_id, cost, transit_days, delivery_date, service_level) -> None:
        latest["offer_id"] = offer_id
        latest["cost"] = cost
        latest["transit_days"] = transit_days
        latest["delivery_date"] = delivery_date
        latest["service_level"] = service_level

    def take(body) -> Reading:
        found = [o for o in offers_from_response(body) if o.carrier == carrier]
        limited = throttled_carriers(body)
        if not found:
            return Reading(None, limited)
        best = min(found, key=lambda o: o.total)
        if not limited:
            remember(best.id, best.total, best.transit_days, best.delivery_date, best.service_level)
        return Reading(best.total, limited)

    def fetch():
        try:
            status, body = client.rates(request)
        except RuntimeError:
            return Reading(None)
        if status != 200 or not isinstance(body, dict):
            return Reading(None)
        return take(body)

    start = None
    if first is not None:
        start = Reading(first["cost"], tuple(first.get("throttled") or ()))
        if not start.throttled and first["cost"] is not None:
            remember(
                first.get("offer_id"), first["cost"], first.get("transit_days"),
                first.get("delivery_date"), first.get("service_level"),
            )
    result = confirm_quote(fetch, carrier, first=start, delays=tuple(delays), sleep=sleep)
    record = {
        "status": result.status,
        "carrier": carrier,
        "final_cost": result.final_cost,
        "costs": list(result.costs),
        "clean_costs": list(result.clean_costs),
        "discarded_costs": list(result.discarded_costs),
        "tier_changed": result.tier_changed,
        "notes": list(result.notes),
        "offer_id": latest["offer_id"] if result.confirmed else None,
        "transit_days": latest["transit_days"] if result.confirmed else None,
        "delivery_date": latest["delivery_date"] if result.confirmed else None,
        "service_level": latest["service_level"] if result.confirmed else None,
    }
    if result.confirmed:
        record["markup"] = markup_for(result.final_cost)
        record["customer_price"] = result.final_cost + record["markup"]
    return record
