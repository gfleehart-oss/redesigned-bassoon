"""Offers, dispatch, cancel, and the sandbox guard in the shared Priority1 module."""

from datetime import date

import pytest

from integrations import priority1 as p1
from palletquote.models import HandoffRecord

RATES = {
    "rateQuotes": [
        {
            "id": 901,
            "carrierName": "R&L Carriers",
            "carrierCode": "RLCA",
            "serviceLevel": "STD",
            "serviceLevelDescription": "Standard",
            "transitDays": 2,
            "laneType": "DIRECT",
            "deliveryDate": "2026-11-09T00:00:00",
            "expirationDate": "2026-11-12T00:00:00",
            "carrierQuoteNumber": "Q123",
            "message": None,
            "rateQuoteDetail": {
                "total": 325.8,
                "baseCost": 3634.87,
                "charges": [
                    {"code": "DISCNT", "description": "Discount", "amount": -3471.29},
                    {"code": "LGDEL", "description": "Lift gate", "amount": 42.66},
                    {"code": "ZZ", "description": "no amount", "amount": None},
                ],
            },
        },
        {"carrierCode": "FDXF", "transitDays": None, "rateQuoteDetail": {"total": 450.0}},
        {"id": 3, "carrierName": "No Total", "rateQuoteDetail": {}},
    ],
    "invalidRateQuotes": [
        {"carrierName": "Estes", "errorMessages": [{"text": "EXLA failed\n   at X.Y()"}]},
        {"carrierCode": "RRTS", "errorMessages": []},
    ],
}


def _record(**overrides):
    values = dict(length_in=48.0, width_in=40.0, height_in=26.0, weight_lb=487.2, freight_class="70",
                  handling_unit="pallet", accessorials=())
    values.update(overrides)
    return HandoffRecord(**values)


# --- offers -------------------------------------------------------------------


def test_offers_carry_the_quote_id_and_service_level_and_skip_unpriced_ones():
    offers = p1.offers_from_response(RATES)
    assert [o.carrier for o in offers] == ["R&L Carriers", "FDXF"]
    rl = offers[0]
    assert (rl.id, rl.service_level, rl.transit_days, rl.total, rl.base_cost) == (901, "Standard", 2, 325.8, 3634.87)
    assert rl.charges == (("DISCNT", "Discount", -3471.29), ("LGDEL", "Lift gate", 42.66))
    assert (rl.lane_type, rl.carrier_quote_number, rl.delivery_date, rl.expiration_date) == (
        "DIRECT", "Q123", "2026-11-09T00:00:00", "2026-11-12T00:00:00")
    fedex = offers[1]
    assert fedex.id is None and fedex.transit_days is None and fedex.base_cost is None and fedex.charges == ()


def test_service_level_falls_back_to_the_code_and_junk_input_is_safe():
    body = {"rateQuotes": [{"id": 1, "carrierName": "A", "serviceLevel": "ECO", "rateQuoteDetail": {"total": 1}}]}
    assert p1.offers_from_response(body)[0].service_level == "ECO"
    assert p1.offers_from_response("nope") == [] and p1.offers_from_response({}) == []


def test_failed_carriers_get_one_line_reasons():
    failed = p1.failed_carriers(RATES)
    assert failed == [("Estes", "EXLA failed"), ("RRTS", "no reason given")]
    assert p1.failed_carriers(None) == []


# --- dispatch -----------------------------------------------------------------

ORIGIN = {
    "address": {"line1": "1 Dock Rd", "city": "Ashland", "state": "VA", "postal_code": "23005"},
    "contact": {"company": "WBS", "name": "Shipping", "phone": "8045550100", "email": "ship@example.com"},
}
DEST = {
    "address": {"line1": "9 Main St", "line2": "Dock 2", "city": "Chicago", "state": "IL", "postal_code": "60601"},
    "contact": {"company": "Brew Co", "name": "Pat", "phone": "3125550111", "phone_extension": "5"},
}


def _dispatch(**overrides):
    args = dict(
        quote_id=901, handoff=[_record(), _record(freight_class="60", weight_lb=300.0)],
        origin=ORIGIN, destination=DEST, pickup=date(2026, 11, 6), delivery=date(2026, 11, 9),
        order_number="SO37025", emergency_contact={"name": "Greg", "phone": "8045550199"},
    )
    args.update(overrides)
    return p1.dispatch_request(**args)


def test_the_dispatch_body_has_every_required_top_level_field_and_nothing_extra():
    body = _dispatch()
    required = {"originLocation", "destinationLocation", "lineItems", "pickupWindow", "deliveryWindow"}
    allowed = required | {"quoteId", "shipmentIdentifiers", "shipmentEmergencyContact", "pickupNote",
                          "deliveryNote", "enhancedHandlingUnits", "insuranceAmount"}
    assert required <= set(body) <= allowed
    assert "accessorialServices" not in body and "carrierCode" not in body  # those belong to /create
    assert body["quoteId"] == 901


def test_dispatch_windows_and_reference_use_the_documented_formats():
    body = _dispatch()
    assert body["pickupWindow"] == {"date": "11/06/2026", "startTime": "08:00", "endTime": "17:00"}
    assert body["deliveryWindow"]["date"] == "11/09/2026"
    assert body["shipmentIdentifiers"] == [{"type": "CUSTOMER_REFERENCE", "value": "SO37025", "primaryForType": True}]
    assert body["shipmentEmergencyContact"] == {"name": "Greg", "phoneNumber": "8045550199"}
    custom = _dispatch(pickup_window=("09:00", "12:00"), delivery_window=("10:00", "14:00"))
    assert custom["pickupWindow"]["startTime"] == "09:00" and custom["deliveryWindow"]["endTime"] == "14:00"


def test_dispatch_locations_map_the_address_and_contact_fields():
    body = _dispatch()
    assert body["destinationLocation"] == {
        "address": {"addressLine1": "9 Main St", "addressLine2": "Dock 2", "city": "Chicago", "state": "IL",
                    "postalCode": "60601", "country": "US"},
        "contact": {"companyName": "Brew Co", "contactName": "Pat", "phoneNumber": "3125550111",
                    "phoneNumberExtension": "5", "email": ""},
    }
    assert body["originLocation"]["address"]["postalCode"] == "23005"


def test_dispatch_line_items_match_the_quote_pallets_without_the_rate_only_flag():
    body = _dispatch()
    assert [i["freightClass"] for i in body["lineItems"]] == ["70", "60"]
    assert [i["totalWeight"] for i in body["lineItems"]] == [488, 300]
    for item in body["lineItems"]:
        assert "isMachinery" not in item
        assert {"description", "freightClass", "height", "length", "packagingType", "totalWeight", "units", "width"} <= set(item)


def test_notes_are_sent_only_when_given():
    assert "pickupNote" not in _dispatch() and "deliveryNote" not in _dispatch()
    body = _dispatch(pickup_note="Call dock", delivery_note="Rear door")
    assert (body["pickupNote"], body["deliveryNote"]) == ("Call dock", "Rear door")


def test_parse_dispatch_finds_bol_pickup_and_documents():
    body = {
        "id": 5495,
        "shipmentIdentifiers": [
            {"type": "BILL_OF_LADING", "value": "BOL1"}, {"type": "PICKUP", "value": "PU9"},
            {"type": "CUSTOMER_REFERENCE", "value": "SO37025"},
        ],
        "capacityProviderBolUrl": "https://x/bol.pdf", "capacityProviderPalletLabelUrl": "https://x/l.pdf",
        "estimatedDeliveryDate": "2026-11-09", "totalCost": 325.8,
        "infoMessages": [{"severity": "Info", "text": "Pickup confirmed\nline two"}, {"text": ""}],
    }
    done = p1.parse_dispatch(body)
    assert (done.shipment_id, done.bol_number, done.pickup_number, done.customer_reference) == (5495, "BOL1", "PU9", "SO37025")
    assert (done.bol_url, done.pallet_label_url, done.estimated_delivery, done.total_cost) == (
        "https://x/bol.pdf", "https://x/l.pdf", "2026-11-09", 325.8)
    assert done.messages == ("Pickup confirmed",)
    empty = p1.parse_dispatch(None)
    assert empty.shipment_id is None and empty.messages == () and empty.total_cost is None


def test_cancel_body():
    assert p1.cancel_request(5495) == {"id": 5495}


# --- sandbox guard and client -------------------------------------------------


def test_only_the_sandbox_host_counts_as_sandbox():
    assert p1.is_sandbox("https://dev-api.priority1.com")
    assert p1.is_sandbox("https://DEV-API.priority1.com/")
    assert not p1.is_sandbox("https://api.priority1.com")
    assert not p1.is_sandbox("https://dev-api.priority1.com.evil.example")
    assert not p1.is_sandbox("https://evil.example/dev-api.priority1.com")
    assert not p1.is_sandbox("")


def test_the_client_posts_to_each_path_and_never_shows_its_key():
    calls = []

    def poster(base_url, path, key, payload):
        calls.append((base_url, path, key, payload))
        return 200, {"ok": True}

    client = p1.Priority1Client("https://dev-api.priority1.com", "sekrit", poster)
    assert client.sandbox
    client.rates({"a": 1}), client.dispatch({"b": 2}), client.cancel(7)
    assert [(c[1], c[3]) for c in calls] == [
        ("/v2/ltl/quotes/rates", {"a": 1}), ("/v2/ltl/shipments/dispatch", {"b": 2}),
        ("/v2/ltl/shipments/cancel", {"id": 7})]
    assert all(c[2] == "sekrit" for c in calls)
    assert "sekrit" not in repr(client)


def test_the_common_accessorials_are_real_priority1_codes():
    published = {"LGDEL", "RESDEL", "APPT", "LTDDEL", "INDEL", "NOTIFY", "LGPU"}
    assert {code for code, _ in p1.COMMON_ACCESSORIALS} == published
    assert dict(p1.COMMON_ACCESSORIALS)["LGDEL"].startswith("Liftgate at delivery")
