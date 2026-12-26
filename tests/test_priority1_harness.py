"""The Priority1 sandbox script, with the network replaced by fakes."""

import importlib.util
import io
import json
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

import pytest

from palletquote import Reading, build_plans, confirm_quote
from palletquote.models import HandoffRecord

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "priority1_sandbox.py"
_spec = importlib.util.spec_from_file_location("priority1_sandbox", _SCRIPT)
p1 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(p1)

KEY = "sekrit-sandbox-key"
CANNED_RATES = {
    "rateQuotes": [
        {"carrierName": "Alpha", "transitDays": 3, "rateQuoteDetail": {"total": 100.0}},
        {"carrierName": "Bravo", "transitDays": 2, "rateQuoteDetail": {"total": 120.0}},
        {"carrierName": "Charlie", "rateQuoteDetail": {}},
    ],
    "invalidRateQuotes": [{"carrierName": "Delta", "errorMessages": [{"text": "No lane"}]}],
}


class _Response:
    def __init__(self, status, body):
        self.status = status
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _record(**overrides):
    values = dict(
        length_in=48.0, width_in=40.0, height_in=26.0, weight_lb=487.2,
        freight_class="70", handling_unit="pallet", accessorials=(),
    )
    values.update(overrides)
    return HandoffRecord(**values)


# --- request building ---------------------------------------------------------


def test_items_are_one_per_pallet_rounded_up_with_the_class_passed_through():
    items = p1.items_from_handoff([_record(height_in=26.0000001), _record(freight_class="77.5", weight_lb=500.0)])
    assert len(items) == 2
    first = items[0]
    assert first["units"] == 1
    assert first["packagingType"] == "Pallet"
    assert (first["length"], first["width"], first["height"]) == (48, 40, 26)  # float noise is not rounded up
    assert first["totalWeight"] == 488  # 487.2 rounds up
    assert items[1]["freightClass"] == "77.5"
    assert items[1]["totalWeight"] == 500


def test_rate_request_has_the_required_fields_and_optional_accessorials():
    pickup = date(2026, 11, 6)
    body = p1.rate_request([_record()], "11111", "22222", pickup)
    assert body["originZipCode"] == "11111"
    assert body["destinationZipCode"] == "22222"
    assert body["pickupDate"] == "2026-11-06T00:00:00"
    assert "accessorialServices" not in body
    with_codes = p1.rate_request([_record()], "11111", "22222", pickup, ["LGPU", "APPT"])
    assert with_codes["accessorialServices"] == [{"code": "LGPU"}, {"code": "APPT"}]


def test_class_requests_carry_the_five_required_fields():
    (request,) = p1.class_requests([_record()])
    assert request == {"height": 26, "length": 48, "width": 40, "totalWeight": 488, "units": 1}


def test_pickup_is_the_next_business_day():
    assert p1.next_business_day(date(2026, 11, 5)) == date(2026, 11, 6)  # Thursday to Friday
    assert p1.next_business_day(date(2026, 11, 6)) == date(2026, 11, 9)  # Friday to Monday
    assert p1.next_business_day(date(2026, 11, 7)) == date(2026, 11, 9)  # Saturday to Monday


def test_every_scenario_builds_a_real_handoff():
    for name, lines in p1._scenarios().items():
        bundle = build_plans(lines)
        assert not bundle.rejected, name
        assert bundle.compact.handoff, name


# --- responses ----------------------------------------------------------------


def test_offers_become_quotes_and_skips_are_explained():
    quotes, notes = p1.quotes_from_response(CANNED_RATES)
    assert [(q.carrier, q.carrier_cost, q.delivery_days) for q in quotes] == [("Alpha", 100.0, 3), ("Bravo", 120.0, 2)]
    assert any("Charlie" in note and "no total" in note for note in notes)
    assert any("Delta" in note and "No lane" in note for note in notes)


def test_class_mismatches_are_reported_per_pallet():
    handoff = [_record(freight_class="70"), _record(freight_class="85")]
    assert p1.class_mismatches(handoff, ["70", "85"]) == []
    assert p1.class_mismatches(handoff, ["70", "100"]) == ["pallet 2: ours 85, Priority1 100"]
    assert p1.class_mismatches(handoff, [None, "85"]) == []  # no answer is not a mismatch


# --- http and the key ---------------------------------------------------------


def test_post_sends_the_key_as_a_header_and_returns_json(monkeypatch):
    seen = {}

    def fake(request, timeout=None):
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data)
        return _Response(200, {"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    status, body = p1.post("https://example.test/", "/v2/x", KEY, {"a": 1})
    assert (status, body) == (200, {"ok": True})
    assert seen["headers"]["x-api-key"] == KEY
    assert seen["url"] == "https://example.test/v2/x"
    assert seen["body"] == {"a": 1}
    assert KEY not in json.dumps(seen["body"])


def test_http_errors_come_back_as_status_and_body(monkeypatch):
    def fake(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"message": "bad key"}'))

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert p1.post("https://example.test", "/v2/x", KEY, {}) == (401, {"message": "bad key"})


def test_a_network_failure_never_leaks_the_key(monkeypatch):
    def fake(request, timeout=None):
        raise urllib.error.URLError(f"connection refused for {KEY}")

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    with pytest.raises(RuntimeError) as caught:
        p1.post("https://example.test", "/v2/x", KEY, {})
    assert KEY not in str(caught.value)
    assert KEY not in repr(caught.value.__cause__)


# --- the command line ---------------------------------------------------------


def _no_network(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("the network must not be touched")

    monkeypatch.setattr(urllib.request, "urlopen", boom)


def test_dry_run_prints_requests_and_touches_neither_network_nor_key(monkeypatch, capsys):
    _no_network(monkeypatch)
    monkeypatch.setenv("P1_API_KEY", KEY)
    code = p1.main(["--origin-zip", "11111", "--dest-zip", "22222", "--dry-run", "--check-class", "--scenario", "full"])
    out = capsys.readouterr().out
    assert code == 0
    assert '"originZipCode": "11111"' in out
    assert '"freightClass"' in out
    assert KEY not in out


def test_a_live_run_without_a_key_stops_before_any_request(monkeypatch, capsys):
    _no_network(monkeypatch)
    monkeypatch.delenv("P1_API_KEY", raising=False)
    assert p1.main(["--origin-zip", "1", "--dest-zip", "2"]) == 2
    assert "P1_API_KEY is not set" in capsys.readouterr().err


def test_a_live_run_ranks_the_offers_and_applies_the_markup(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, CANNED_RATES))
    code = p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full"])
    out = capsys.readouterr().out
    assert code == 0
    assert "cheapest" in out and "fastest" in out
    assert "178.00" in out  # 100 plus the 78 markup
    assert "Charlie: no total" in out
    assert "Delta: no rate (No lane)" in out
    assert KEY not in out


def test_the_class_check_flags_a_disagreement_and_confirms_a_match(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    ours = build_plans(p1._scenarios()["full"]).compact.handoff[0].freight_class

    def answer(theirs):
        def fake(request, timeout=None):
            if request.full_url.endswith(p1.CLASS_PATH):
                return _Response(200, {"suggestedClass": theirs})
            return _Response(200, CANNED_RATES)

        return fake

    args = ["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full", "--check-class"]
    monkeypatch.setattr(urllib.request, "urlopen", answer("500"))
    p1.main(args)
    assert f"ours {ours}, Priority1 500" in capsys.readouterr().out
    monkeypatch.setattr(urllib.request, "urlopen", answer(ours))
    p1.main(args)
    assert "all match Priority1" in capsys.readouterr().out


def test_a_class_check_with_no_answer_is_incomplete(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)

    def failed(request, timeout=None):
        if request.full_url.endswith(p1.CLASS_PATH):
            return _Response(500, {"message": "no class"})
        return _Response(200, CANNED_RATES)

    def empty(request, timeout=None):
        if request.full_url.endswith(p1.CLASS_PATH):
            return _Response(200, {})
        return _Response(200, CANNED_RATES)

    args = ["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full", "--check-class"]
    monkeypatch.setattr(urllib.request, "urlopen", failed)
    p1.main(args)
    failed_out = capsys.readouterr().out
    assert "all match Priority1" not in failed_out
    assert "class check: incomplete; no class returned for" in failed_out

    monkeypatch.setattr(urllib.request, "urlopen", empty)
    p1.main(args)
    empty_out = capsys.readouterr().out
    assert "all match Priority1" not in empty_out
    assert "class check: incomplete; no class returned for" in empty_out


def test_confirm_lines_stars_the_throttled_reading_in_place():
    queued = [Reading(100.0, ("ABF",)), Reading(100.0)]

    def fetch():
        return queued.pop(0)

    result = confirm_quote(fetch, "Alpha", first=Reading(100.0))
    assert result.costs == (100.0, 100.0, 100.0)
    assert result.reading_throttled == (False, True, False)
    assert result.discarded_costs == (100.0,)
    line = p1.confirm_lines(result)[0]
    assert "readings: 100.00, 100.00*, 100.00" in line


# --- short errors and the charge breakdown ------------------------------------

ROAD_RUNNER = (
    "RRTS.Common.BLL.InvalidUserException: Not an active user in the system - contact your RDFS accout rep\n"
    "   at RateQuote.RateQuote.AuthenticateUser() in C:\\Users\\dev\\RateQuote.asmx.vb:line 510\n"
    "   at RateQuote.RateQuote.RateQuoteByAccountWithGuarV1(QuoteAccountRequest request) in C:\\x.vb:line 332"
)
AAA_COOPER = (
    "Received non-success status status code from AACT Rate Query. Code: InternalServerError, "
    'Response: <!DOCTYPE HTML PUBLIC "-//IETF//DTD HTML 2.0//EN">\n<HTML><HEAD>\n<TITLE>500 Internal Server Error</TITLE>'
)
CANNED_NOISY = {
    "rateQuotes": [
        {
            "carrierName": "Alpha",
            "transitDays": 3,
            "rateQuoteDetail": {
                "total": 100.0,
                "baseCost": 70.0,
                "charges": [
                    {"code": "FSC", "description": "Fuel surcharge", "amount": 20.0},
                    {"code": "LGPU", "description": "Liftgate - pickup", "amount": 10.0},
                ],
            },
        },
        {"carrierName": "Bravo", "transitDays": 2, "rateQuoteDetail": {"total": 120.0}},
    ],
    "invalidRateQuotes": [
        {"carrierName": "Road Runner", "errorMessages": [{"text": ROAD_RUNNER}]},
        {"carrierName": "AAA Cooper", "errorMessages": [{"text": AAA_COOPER}]},
    ],
}


def test_a_stack_trace_is_cut_to_its_first_line():
    assert p1.short_reason(ROAD_RUNNER) == (
        "RRTS.Common.BLL.InvalidUserException: Not an active user in the system - contact your RDFS accout rep"
    )


def test_an_html_error_page_becomes_a_label():
    reason = p1.short_reason(AAA_COOPER)
    assert reason.endswith("Response: HTML error page")
    assert "<" not in reason and "\n" not in reason


def test_reasons_are_capped_and_never_empty():
    assert len(p1.short_reason("x" * 500)) == 120
    assert p1.short_reason("x" * 500).endswith("\u2026")
    assert p1.short_reason("") == "no reason given"
    assert p1.short_reason(None) == "no reason given"
    assert p1.short_reason("   \n  ") == "no reason given"


def test_skip_notes_are_one_line_each():
    _, notes = p1.quotes_from_response(CANNED_NOISY)
    assert len(notes) == 2
    assert all("\n" not in note for note in notes)
    assert not any("at RateQuote" in note or "<HTML>" in note for note in notes)


def test_charge_lines_are_keyed_by_carrier_and_total():
    found = p1.charges_by_quote(CANNED_NOISY)
    assert found[("Alpha", 100.0)] == [
        ("BASE", "Base cost", 70.0),
        ("FSC", "Fuel surcharge", 20.0),
        ("LGPU", "Liftgate - pickup", 10.0),
    ]
    assert found[("Bravo", 120.0)] == []
    assert ("Road Runner", 0.0) not in found


def test_charges_print_under_each_pick_only_when_asked(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, CANNED_NOISY))
    base = ["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full"]
    p1.main(base)
    plain = capsys.readouterr().out
    assert "LGPU" not in plain
    assert "charge lines" not in plain  # no charge text at all without the flag
    assert "BASE" not in plain
    p1.main(base + ["--charges"])
    out = capsys.readouterr().out
    assert "Liftgate - pickup" in out
    assert "20.00  FSC" in out
    assert "(no charge lines in the response)" in out  # Bravo has none
    assert "at RateQuote" not in out and "<HTML>" not in out
    assert KEY not in out


# --- every offer, and pacing --------------------------------------------------

ALL_OFFERS = {
    "rateQuotes": [
        {"carrierName": "Alpha", "transitDays": 3, "rateQuoteDetail": {"total": 100.0}},
        {"carrierName": "Bravo", "transitDays": 2, "rateQuoteDetail": {"total": 120.0}},
        {"carrierName": "Charlie", "transitDays": 2, "rateQuoteDetail": {"total": 140.0}},
        {"carrierName": "Delta", "rateQuoteDetail": {"total": 130.0}},
    ]
}


def test_all_offers_lists_every_carrier_cheapest_first_and_marks_the_picks(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, ALL_OFFERS))
    base = ["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full"]
    p1.main(base)
    assert "all offers" not in capsys.readouterr().out
    p1.main(base + ["--all-offers"])
    out = capsys.readouterr().out
    block = out.split("all offers:")[1].strip().splitlines()
    names = [line.split()[0] for line in block]
    assert names == ["Alpha", "Bravo", "Delta", "Charlie"]  # by carrier cost, not by pick
    assert "<- cheapest" in block[0]
    assert "<- fastest" in block[1]
    assert "? day(s)" in block[2]  # Delta has no transit days
    assert "markup 78" in block[0] and "=    178.00" in block[0]
    assert KEY not in out


def test_pacer_waits_between_calls_but_not_before_the_first(monkeypatch):
    slept = []
    monkeypatch.setattr(p1.time, "sleep", slept.append)
    pacer = p1.Pacer(1.5)
    pacer.wait()
    assert slept == []
    pacer.wait()
    pacer.wait()
    assert slept == [1.5, 1.5]
    quiet = p1.Pacer(0)
    quiet.wait()
    quiet.wait()
    assert slept == [1.5, 1.5]
    assert p1.Pacer(-3).delay == 0.0


def test_delay_spaces_every_rate_and_class_call(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    calls, slept = [], []
    monkeypatch.setattr(p1.time, "sleep", slept.append)

    def fake(request, timeout=None):
        calls.append(request.full_url)
        return _Response(200, CANNED_RATES if "rates" in request.full_url else {"suggestedClass": "70"})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full", "--check-class", "--delay", "2"])
    assert len(calls) >= 2
    assert slept == [2.0] * (len(calls) - 1)
    calls.clear(), slept.clear()
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full", "--check-class"])
    assert calls and slept == []


# --- confirming the selected carrier ------------------------------------------


def _rates(**totals):
    return {
        "rateQuotes": [
            {"carrierName": name.replace("_", " "), "transitDays": 2, "rateQuoteDetail": {"total": total}}
            for name, total in totals.items()
        ]
    }


def test_carrier_cost_finds_one_carriers_total():
    body = _rates(Alpha=100.0, Bravo=120.0)
    assert p1.carrier_cost(body, "Bravo") == 120.0
    assert p1.carrier_cost(body, "Zulu") is None
    assert p1.carrier_cost("not json", "Alpha") is None
    assert p1.carrier_cost({"rateQuotes": [{"carrierName": "Alpha", "rateQuoteDetail": {}}]}, "Alpha") is None


def _run_confirm(monkeypatch, capsys, bodies):
    monkeypatch.setenv("P1_API_KEY", KEY)
    slept, queue = [], list(bodies)
    monkeypatch.setattr(p1.time, "sleep", slept.append)
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, queue.pop(0)))
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full", "--confirm"])
    return capsys.readouterr().out, slept, queue


def test_confirm_requotes_the_cheapest_pick_and_flags_a_tier_flip(monkeypatch, capsys):
    first = _rates(Alpha=406.57, Bravo=500.0)
    out, slept, left = _run_confirm(
        monkeypatch, capsys, [first, _rates(Alpha=325.78, Bravo=500.0), _rates(Alpha=325.80, Bravo=500.0)]
    )
    assert "confirm Alpha: CONFIRMED (readings: 406.57, 325.78, 325.80) -> final cost 325.80, markup 112" in out
    assert "different markup tiers" in out
    assert "price moved before it held" in out
    assert slept == [15.0, 15.0]
    assert left == [] and KEY not in out


def test_confirm_is_quiet_when_the_price_repeats_and_off_without_the_flag(monkeypatch, capsys):
    out, slept, _ = _run_confirm(
        monkeypatch, capsys, [_rates(Alpha=100.0, Bravo=120.0), _rates(Alpha=100.0, Bravo=120.0)]
    )
    assert "CONFIRMED (readings: 100.00, 100.00) -> final cost 100.00, markup 78" in out
    assert "different markup tiers" not in out
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, _rates(Alpha=100.0)))
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full"])
    assert "confirm " not in capsys.readouterr().out


def test_confirm_reports_a_price_that_never_settles(monkeypatch, capsys):
    flips = [_rates(Alpha=406.0)] + [_rates(Alpha=325.0 if i % 2 == 0 else 406.0) for i in range(4)]
    out, _, _ = _run_confirm(monkeypatch, capsys, flips)
    assert "UNSTABLE" in out and "did not hold steady" in out
    assert "final cost" not in out


# --- probing how the price behaves over time ----------------------------------

THROTTLED = {"carrierName": "ABF Freight", "errorMessages": [{"text": 'Code: TooManyRequests, Response: {"message":"API rate limit exceeded"}'}]}


def _body(alpha, throttled=False):
    body = _rates(Alpha=alpha, Bravo=900.0)
    body["invalidRateQuotes"] = [THROTTLED] if throttled else [
        {"carrierName": "Delta", "errorMessages": [{"text": "Carrier does not service this lane."}]}
    ]
    return body


def test_only_rate_limit_errors_count_as_throttling():
    assert p1.throttled_carriers(_body(1.0, throttled=True)) == ("ABF Freight",)
    assert p1.throttled_carriers(_body(1.0)) == ()
    assert p1.throttled_carriers("nope") == ()
    odd = {"invalidRateQuotes": [{"carrierCode": "X", "errorMessages": [{"text": "API Rate Limit hit"}]}]}
    assert p1.throttled_carriers(odd) == ("X",)


def test_offsets_must_be_positive_and_increasing():
    assert p1.parse_offsets("5, 10,20") == (5.0, 10.0, 20.0)
    for bad in ("", "0,5", "10,5", "5,5", "a,b", "-1"):
        with pytest.raises(ValueError):
            p1.parse_offsets(bad)


def test_probe_lines_split_clean_from_throttled_readings_and_flag_tiers():
    lines = p1.probe_lines("Alpha", [(0.0, 406.6, ("ABF Freight",)), (5.0, 325.8, ()), (10.0, 406.5, ("ABF Freight",)), (20.0, None, ())])
    text = "\n".join(lines)
    assert "t=  0.0s     406.60  throttled: ABF Freight" in text
    assert "t= 20.0s  no rate  throttled: none" in text
    assert "clean responses: 325.80 to 325.80 (1 reading(s))" in text
    assert "throttled responses: 406.50 to 406.60 (2 reading(s))" in text
    assert "2 markup tiers: 112, 152" in text
    quiet = "\n".join(p1.probe_lines("Alpha", [(0.0, 100.0, ()), (5.0, 100.0, ())]))
    assert "markup tiers" not in quiet and "throttled responses" not in quiet


def test_probe_waits_until_each_offset_and_logs_each_reading(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    clock = [100.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(p1.time, "sleep", fake_sleep)
    monkeypatch.setattr(p1.time, "monotonic", lambda: clock[0])
    queue = [_body(406.6, True), _body(325.8), _body(406.5, True)]
    calls = []

    def fake(request, timeout=None):
        calls.append(1)
        return _Response(200, queue.pop(0))

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full", "--probe", "--probe-offsets", "5,12"])
    out = capsys.readouterr().out
    assert slept == [5.0, 7.0]
    assert len(calls) == 3 and queue == []
    assert "probe Alpha" in out
    assert "t=  0.0s     406.60  throttled: ABF Freight" in out
    assert "t=  5.0s     325.80  throttled: none" in out
    assert "t= 12.0s     406.50  throttled: ABF Freight" in out
    assert "clean responses: 325.80" in out and "2 markup tiers" in out
    assert KEY not in out


def test_probe_follows_one_plan_per_scenario_and_is_off_by_default(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    monkeypatch.setattr(p1.time, "sleep", lambda s: None)
    calls = []

    def fake(request, timeout=None):
        calls.append(1)
        return _Response(200, _body(100.0))

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "mixed", "--probe", "--probe-offsets", "1,2"])
    assert len(calls) == 3  # first read plus two re-quotes, even though mixed has three plans
    capsys.readouterr()
    calls.clear()
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full"])
    assert "probe" not in capsys.readouterr().out and len(calls) == 1


def test_bad_probe_offsets_stop_before_any_request(monkeypatch, capsys):
    _no_network(monkeypatch)
    monkeypatch.setenv("P1_API_KEY", KEY)
    with pytest.raises(SystemExit):
        p1.main(["--origin-zip", "1", "--dest-zip", "2", "--probe", "--probe-offsets", "10,5"])
    assert "strictly increasing" in capsys.readouterr().err


def test_probe_reports_when_each_request_was_really_sent(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    clock = [0.0]
    monkeypatch.setattr(p1.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(p1.time, "monotonic", lambda: clock[0])

    def slow(request, timeout=None):
        clock[0] += 2.0  # every call takes two seconds
        return _Response(200, _body(100.0))

    monkeypatch.setattr(urllib.request, "urlopen", slow)
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full", "--probe", "--probe-offsets", "1,2"])
    out = capsys.readouterr().out
    assert "t=  2.0s" in out and "t=  4.0s" in out  # late, because the calls were slow
    assert "t=  1.0s" not in out


# --- throttled responses are not trusted --------------------------------------


def test_confirm_skips_throttled_readings_and_marks_them(monkeypatch, capsys):
    bodies = [_body(406.6, True), _body(325.8), _body(406.5, True), _body(325.7)]
    out, slept, left = _run_confirm(monkeypatch, capsys, bodies)
    assert "CONFIRMED (readings: 406.60*, 325.80, 406.50*, 325.70) -> final cost 325.70, markup 112" in out
    assert "* = from a response where a carrier was rate limited; not counted" in out
    assert "different markup tiers" not in out  # the trusted readings agree
    assert slept == [15.0, 15.0, 15.0] and left == []


def test_confirm_never_quotes_when_every_response_is_throttled(monkeypatch, capsys):
    bodies = [_body(406.6, True)] * 5
    out, _, left = _run_confirm(monkeypatch, capsys, bodies)
    assert "THROTTLED" in out and "NO PRICE" in out
    assert "final cost" not in out
    assert left == []


def test_any_throttled_response_prints_a_warning_even_without_confirm(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, _body(100.0, True)))
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full"])
    out = capsys.readouterr().out
    assert "WARNING: ABF Freight rate limited" in out and "may be too high" in out
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, _body(100.0)))
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "full"])
    assert "WARNING" not in capsys.readouterr().out


# --- the stacking review ------------------------------------------------------


def test_the_harness_shows_the_stacking_question_for_the_mixed_order_only(monkeypatch, capsys):
    monkeypatch.setenv("P1_API_KEY", KEY)
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _Response(200, _body(100.0)))
    p1.main(["--origin-zip", "1", "--dest-zip", "2", "--scenario", "mixed", "--scenario", "full", "--scenario", "stray"])
    out = capsys.readouterr().out
    assert out.count("STACKING REVIEW") == 1
    review = out.split("STACKING REVIEW")[1].split("-- ")[0]
    # The sample cans are soft, so grain on top of them is flagged, not just questioned.
    assert "[violation] pallet 1: GRAIN (220 lb) sits on lighter CAN24 (216 lb) [soft]" in review
    assert "compact  1 pallet(s), 1030 lb, 1 violation(s): keep the order together as planned" in review
    assert "safe     2 pallet(s), 1030 lb, 0 violation(s)" in review and "<- recommended" in review
    assert "split    2 pallet(s), 1030 lb, 0 violation(s): separate SKUs onto their own pallets" in review
    assert out.index("=== mixed") < out.index("STACKING REVIEW") < out.index("-- compact")  # asked before any pricing
