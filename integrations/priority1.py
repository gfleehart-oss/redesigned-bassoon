"""Priority1 v2 LTL API: request building, response parsing, and a small HTTP helper.

Shared by the dev harness (scripts/priority1_sandbox.py) and the web app. The
palletquote package never imports this module; it makes no HTTP calls itself.
The API key is only ever sent in the ``X-API-KEY`` header and never appears in an
error message.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
import urllib.error
import urllib.request
from datetime import date, timedelta

from palletquote import Quote

DEFAULT_BASE_URL = "https://dev-api.priority1.com"


RATES_PATH = "/v2/ltl/quotes/rates"


CLASS_PATH = "/v2/ltl/quotes/suggestedclass"


DESCRIPTION = "Brewery supplies"


KEY_VAR = "P1_API_KEY"


def _up(value: float) -> int:
    """Whole inches or pounds, rounded up, ignoring float noise."""

    return int(math.ceil(value - 1e-6))


def next_business_day(today: date | None = None) -> date:
    day = (today or date.today()) + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def items_from_handoff(handoff) -> list[dict]:
    """One Priority1 item per pallet. ``units`` is 1 so ``totalWeight`` is unambiguous."""

    return [
        {
            "freightClass": record.freight_class,
            "packagingType": "Pallet",
            "units": 1,
            "totalWeight": _up(record.weight_lb),
            "length": _up(record.length_in),
            "width": _up(record.width_in),
            "height": _up(record.height_in),
            "isStackable": False,
            "isHazardous": False,
            "isUsed": False,
            "isMachinery": False,
            "description": DESCRIPTION,
        }
        for record in handoff
    ]


def rate_request(handoff, origin_zip: str, dest_zip: str, pickup: date, accessorial_codes=()) -> dict:
    body = {
        "originZipCode": origin_zip,
        "destinationZipCode": dest_zip,
        "pickupDate": pickup.strftime("%Y-%m-%dT00:00:00"),
        "items": items_from_handoff(handoff),
    }
    if accessorial_codes:
        body["accessorialServices"] = [{"code": code} for code in accessorial_codes]
    return body


def class_requests(handoff) -> list[dict]:
    return [
        {
            "height": _up(record.height_in),
            "length": _up(record.length_in),
            "width": _up(record.width_in),
            "totalWeight": _up(record.weight_lb),
            "units": 1,
        }
        for record in handoff
    ]


def short_reason(text: str | None, limit: int = 120) -> str:
    """First line of a carrier error, without HTML or stack traces, capped in length."""

    lines = (text or "").strip().splitlines()
    if not lines:
        return "no reason given"
    first = re.sub(r"Response:\s*<.*", "Response: HTML error page", lines[0])
    first = re.sub(r"<[^>]*>", "", first)
    first = re.sub(r"\s+", " ", first).strip() or "no reason given"
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "\u2026"


def charges_by_quote(body: dict) -> dict[tuple[str, float], list[tuple[str, str, float]]]:
    """Charge lines ``(code, description, amount)`` for each offer, keyed by carrier and total."""

    found: dict[tuple[str, float], list[tuple[str, str, float]]] = {}
    for offer in body.get("rateQuotes") or []:
        detail = offer.get("rateQuoteDetail") or {}
        if detail.get("total") is None:
            continue
        name = offer.get("carrierName") or offer.get("carrierCode") or "unknown carrier"
        lines = []
        if detail.get("baseCost") is not None:
            lines.append(("BASE", "Base cost", float(detail["baseCost"])))
        for charge in detail.get("charges") or []:
            if charge.get("amount") is not None:
                lines.append((str(charge.get("code") or ""), str(charge.get("description") or ""), float(charge["amount"])))
        found.setdefault((name, float(detail["total"])), lines)
    return found


def quotes_from_response(body: dict) -> tuple[list[Quote], list[str]]:
    """Carrier offers as palletquote Quotes, plus notes on what was skipped."""

    quotes: list[Quote] = []
    notes: list[str] = []
    for offer in body.get("rateQuotes") or []:
        name = offer.get("carrierName") or offer.get("carrierCode") or "unknown carrier"
        total = (offer.get("rateQuoteDetail") or {}).get("total")
        days = offer.get("transitDays")
        if total is None:
            notes.append(f"{name}: no total in the response; skipped")
            continue
        quotes.append(
            Quote(carrier=name, carrier_cost=float(total), delivery_days=None if days is None else int(days))
        )
    for bad in body.get("invalidRateQuotes") or []:
        name = bad.get("carrierName") or bad.get("carrierCode") or "unknown carrier"
        texts = "; ".join(short_reason(m.get("text")) for m in bad.get("errorMessages") or [])
        notes.append(f"{name}: no rate ({texts or 'no reason given'})")
    return quotes, notes


def carrier_cost(body, carrier: str) -> float | None:
    """The total this carrier now offers in a rates response, or None."""

    if not isinstance(body, dict):
        return None
    for offer in body.get("rateQuotes") or []:
        name = offer.get("carrierName") or offer.get("carrierCode")
        total = (offer.get("rateQuoteDetail") or {}).get("total")
        if name == carrier and total is not None:
            return float(total)
    return None


THROTTLE_WORDS = ("toomanyrequests", "rate limit")


def throttled_carriers(body) -> tuple[str, ...]:
    """Carriers whose error says they were rate limited in this response."""

    if not isinstance(body, dict):
        return ()
    found = []
    for bad in body.get("invalidRateQuotes") or []:
        text = " ".join(str(m.get("text") or "") for m in bad.get("errorMessages") or []).lower()
        if any(word in text for word in THROTTLE_WORDS):
            found.append(bad.get("carrierName") or bad.get("carrierCode") or "unknown carrier")
    return tuple(found)


def class_mismatches(handoff, suggested: list[str | None]) -> list[str]:
    """Pallets where our class differs from Priority1's suggested class."""

    found = []
    for index, (record, theirs) in enumerate(zip(handoff, suggested), start=1):
        if theirs is not None and str(theirs) != str(record.freight_class):
            found.append(f"pallet {index}: ours {record.freight_class}, Priority1 {theirs}")
    return found


def post(base_url: str, path: str, key: str, payload: dict, timeout: float = 30.0):
    """POST JSON and return ``(status, parsed body)``. The key never appears in an error."""

    request = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=json.dumps(payload).encode(),
        headers={"X-API-KEY": key, "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"could not reach {base_url}{path}: {type(error).__name__}") from None
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text[:300]


# --- offers, dispatch, and cancel ---------------------------------------------

DISPATCH_PATH = "/v2/ltl/shipments/dispatch"
CANCEL_PATH = "/v2/ltl/shipments/cancel"
SANDBOX_HOST = "dev-api.priority1.com"

# A short list of the accessorial codes a salesperson is likely to need, from
# Priority1's published reference data (https://api.priority1.com/about). Liftgate at
# the warehouse is LGPU; liftgate at the customer is LGDEL.
COMMON_ACCESSORIALS = (
    ("LGDEL", "Liftgate at delivery"),
    ("RESDEL", "Residential delivery"),
    ("APPT", "Delivery appointment"),
    ("LTDDEL", "Limited access delivery"),
    ("INDEL", "Inside delivery"),
    ("NOTIFY", "Notify consignee"),
    ("LGPU", "Liftgate at pickup (warehouse)"),
)


def is_sandbox(base_url: str) -> bool:
    """True only for Priority1's sandbox host."""

    from urllib.parse import urlparse

    return (urlparse(base_url).hostname or "").lower() == SANDBOX_HOST


@dataclasses.dataclass(frozen=True)
class Offer:
    """One carrier offer from a rates response. ``id`` is what dispatch needs."""

    id: int | None
    carrier: str
    service_level: str
    transit_days: int | None
    total: float
    base_cost: float | None
    charges: tuple[tuple[str, str, float], ...]
    delivery_date: str | None = None
    expiration_date: str | None = None
    lane_type: str | None = None
    carrier_quote_number: str | None = None
    message: str | None = None


def offers_from_response(body) -> list[Offer]:
    """Priced offers in a rates response, in the order given. Offers with no total are skipped."""

    found: list[Offer] = []
    if not isinstance(body, dict):
        return found
    for raw in body.get("rateQuotes") or []:
        detail = raw.get("rateQuoteDetail") or {}
        if detail.get("total") is None:
            continue
        charges = tuple(
            (str(c.get("code") or ""), str(c.get("description") or ""), float(c["amount"]))
            for c in detail.get("charges") or []
            if c.get("amount") is not None
        )
        days = raw.get("transitDays")
        found.append(
            Offer(
                id=raw.get("id"),
                carrier=raw.get("carrierName") or raw.get("carrierCode") or "unknown carrier",
                service_level=str(raw.get("serviceLevelDescription") or raw.get("serviceLevel") or ""),
                transit_days=None if days is None else int(days),
                total=float(detail["total"]),
                base_cost=None if detail.get("baseCost") is None else float(detail["baseCost"]),
                charges=charges,
                delivery_date=raw.get("deliveryDate"),
                expiration_date=raw.get("expirationDate"),
                lane_type=raw.get("laneType"),
                carrier_quote_number=raw.get("carrierQuoteNumber"),
                message=raw.get("message"),
            )
        )
    return found


def failed_carriers(body) -> list[tuple[str, str]]:
    """``(carrier, one-line reason)`` for every carrier that gave no rate."""

    if not isinstance(body, dict):
        return []
    found = []
    for bad in body.get("invalidRateQuotes") or []:
        name = bad.get("carrierName") or bad.get("carrierCode") or "unknown carrier"
        texts = "; ".join(short_reason(m.get("text")) for m in bad.get("errorMessages") or [])
        found.append((name, texts or "no reason given"))
    return found


def _location(address: dict, contact: dict) -> dict:
    return {
        "address": {
            "addressLine1": address.get("line1", ""),
            "addressLine2": address.get("line2", ""),
            "city": address.get("city", ""),
            "state": address.get("state", ""),
            "postalCode": address.get("postal_code", ""),
            "country": address.get("country", "US"),
        },
        "contact": {
            "companyName": contact.get("company", ""),
            "contactName": contact.get("name", ""),
            "phoneNumber": contact.get("phone", ""),
            "phoneNumberExtension": contact.get("phone_extension", ""),
            "email": contact.get("email", ""),
        },
    }


def _window(day: date, start: str, end: str) -> dict:
    return {"date": day.strftime("%m/%d/%Y"), "startTime": start, "endTime": end}


def dispatch_request(
    quote_id: int,
    handoff,
    origin: dict,
    destination: dict,
    pickup: date,
    delivery: date,
    order_number: str,
    emergency_contact: dict,
    pickup_window: tuple[str, str] = ("08:00", "17:00"),
    delivery_window: tuple[str, str] = ("08:00", "17:00"),
    pickup_note: str = "",
    delivery_note: str = "",
) -> dict:
    """Body for ``POST /v2/ltl/shipments/dispatch``.

    Built from the OpenAPI example; the schema is strict (no extra fields), so only
    documented fields are sent. Accessorials are not part of dispatch: they were
    priced into the quote that ``quote_id`` refers to. ``origin`` and ``destination``
    are ``{"address": {...}, "contact": {...}}`` using the keys in ``_location``.
    """

    items = [{k: v for k, v in item.items() if k != "isMachinery"} for item in items_from_handoff(handoff)]
    body = {
        "quoteId": int(quote_id),
        "originLocation": _location(origin.get("address", {}), origin.get("contact", {})),
        "destinationLocation": _location(destination.get("address", {}), destination.get("contact", {})),
        "lineItems": items,
        "pickupWindow": _window(pickup, *pickup_window),
        "deliveryWindow": _window(delivery, *delivery_window),
        "shipmentIdentifiers": [{"type": "CUSTOMER_REFERENCE", "value": order_number, "primaryForType": True}],
        "shipmentEmergencyContact": {
            "name": emergency_contact.get("name", ""),
            "phoneNumber": emergency_contact.get("phone", ""),
        },
    }
    if pickup_note:
        body["pickupNote"] = pickup_note
    if delivery_note:
        body["deliveryNote"] = delivery_note
    return body


@dataclasses.dataclass(frozen=True)
class Dispatched:
    shipment_id: int | None
    bol_number: str | None
    pickup_number: str | None
    customer_reference: str | None
    bol_url: str | None
    pallet_label_url: str | None
    estimated_delivery: str | None
    total_cost: float | None
    messages: tuple[str, ...]


def parse_dispatch(body) -> Dispatched:
    """Pull the useful fields out of a dispatch response."""

    body = body if isinstance(body, dict) else {}
    ids = {item.get("type"): item.get("value") for item in body.get("shipmentIdentifiers") or []}
    messages = tuple(
        short_reason(m.get("text")) for m in body.get("infoMessages") or [] if m.get("text")
    )
    total = body.get("totalCost")
    return Dispatched(
        shipment_id=body.get("id"),
        bol_number=ids.get("BILL_OF_LADING"),
        pickup_number=ids.get("PICKUP"),
        customer_reference=ids.get("CUSTOMER_REFERENCE"),
        bol_url=body.get("capacityProviderBolUrl"),
        pallet_label_url=body.get("capacityProviderPalletLabelUrl"),
        estimated_delivery=body.get("estimatedDeliveryDate"),
        total_cost=None if total is None else float(total),
        messages=messages,
    )


def cancel_request(shipment_id: int) -> dict:
    return {"id": int(shipment_id)}


class Priority1Client:
    """Thin wrapper so callers (and tests) can swap the HTTP function."""

    def __init__(self, base_url: str, key: str, poster=None):
        self.base_url = base_url
        self._key = key
        self._poster = poster or post

    @property
    def sandbox(self) -> bool:
        return is_sandbox(self.base_url)

    def rates(self, request: dict):
        return self._poster(self.base_url, RATES_PATH, self._key, request)

    def dispatch(self, request: dict):
        return self._poster(self.base_url, DISPATCH_PATH, self._key, request)

    def cancel(self, shipment_id: int):
        return self._poster(self.base_url, CANCEL_PATH, self._key, cancel_request(shipment_id))

    def __repr__(self) -> str:  # never show the key
        return f"Priority1Client({self.base_url!r})"
