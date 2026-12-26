"""WBS route suggestions: the 8 business day window, 20 miles off route, rush, veto, and new dates."""

from __future__ import annotations

import json
from datetime import date

import pytest

pytest.importorskip("flask")

from web import truckroutes  # noqa: E402
from web.db import connect  # noqa: E402
from test_web import (  # noqa: E402,F401
    PASSWORD, app, fake, login, make_app, new_quote, page, post, rep, sleeps, stocked,
)


def test_window_is_eight_business_days_and_skips_holidays():
    days = truckroutes.business_days_ahead(date(2026, 12, 14))
    assert days[0] == date(2026, 12, 15) and days[-1] == date(2026, 12, 24)
    assert len(days) == 8
    later = truckroutes.business_days_ahead(date(2026, 12, 22))
    assert date(2026, 12, 25) not in later and date(2027, 1, 1) not in later


def test_holidays_move_off_weekends():
    assert date(2026, 7, 3) in truckroutes.holidays(2026)
    assert date(2027, 12, 24) in truckroutes.holidays(2027)
    assert date(2027, 12, 31) in truckroutes.holidays(2027)  # New Year 2028 is a Saturday
    assert date(2026, 11, 26) in truckroutes.holidays(2026)


def test_distance_is_to_the_line_between_stops():
    # Richmond sits on the way from Ashland to Norfolk; Roanoke does not.
    route = truckroutes.Route("r", date(2026, 12, 16), stops=(truckroutes.Stop(zip="23510"),))
    assert truckroutes.off_route_miles(route, "23219") < 20
    assert truckroutes.off_route_miles(route, "24011") > 100
    assert truckroutes.off_route_miles(route, "00000") is None


def _routes(app, *rows):
    app.config["ROUTES"] = lambda: ([truckroutes._route(r) for r in rows], "")


def _row(route_id="r1", day=None, **extra):
    day = day or truckroutes.business_days_ahead(date.today())[1]
    return {"id": route_id, "date": day.isoformat(), "truck": "905", "standard_pallets": 2, "can_pallets": 0,
            "weight_lb": 2000, "stops": [{"zip": "23510", "customer": "Norfolk Brewing"}], **extra}


def _quote_for(client, app, needed=None, rush=False):
    stocked(client)
    url = new_quote(client, lines="CAN24 20")
    needed = truckroutes.business_days_ahead(date.today())[-1] if needed is None else needed
    post(client, url + "/delivery", url, needed_by=needed.isoformat() if needed else "", rush="1" if rush else "")
    return url


@pytest.fixture
def boss(app):
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE users SET can_dispatch = 1 WHERE email = 'boss@example.com'")
    conn.commit()
    conn.close()
    client = app.test_client()
    login(client, "boss@example.com")
    return client


def test_a_route_is_suggested_and_picked(app, rep):
    _routes(app, _row())
    url = _quote_for(rep, app)
    assert "Norfolk Brewing" in page(rep, url)
    out = post(rep, url + "/route", url, route_id="r1").get_data(as_text=True)
    assert "Route picked" in out and "Veto this route" not in out


def test_no_suggestion_without_a_needed_by_date_or_after_it(app, rep):
    days = truckroutes.business_days_ahead(date.today())
    _routes(app, _row(day=days[3]))
    stocked(rep)
    url = new_quote(rep)
    assert "Add a needed-by date" in page(rep, url)
    post(rep, url + "/delivery", url, needed_by=days[1].isoformat())
    assert "Norfolk Brewing" not in page(rep, url)


def test_a_full_truck_is_left_out_and_unknown_room_is_labelled(app, rep):
    _routes(app, _row("full", weight_lb=9999), _row("blank", standard_pallets=None))
    url = _quote_for(rep, app)
    html = page(rep, url)
    assert 'value="full"' not in html and 'value="blank"' in html and "Pallets unknown" in html


def test_a_rush_order_is_not_piggybacked_and_is_flagged(app, rep, boss):
    _routes(app, _row())
    url = _quote_for(rep, app, rush=True)
    assert 'value="r1"' not in page(rep, url)
    refused = post(rep, url + "/route", url, route_id="r1").get_data(as_text=True)
    assert "not available" in refused
    assert "Rush: needs a date" in page(boss, "/")
    assert "Rush: needs a date" not in page(rep, "/")


def test_veto_needs_permission_and_a_new_date_shows_to_the_rep(app, rep, boss):
    _routes(app, _row())
    url = _quote_for(rep, app)
    post(rep, url + "/route", url, route_id="r1")
    token_page = page(rep, url)
    csrf = token_page.split('name="_csrf" value="')[1].split('"')[0]
    assert rep.post(url + "/route/veto", data={"_csrf": csrf, "route_id": "r1", "reason": "no"}).status_code == 403
    post(boss, url + "/route/veto", url, route_id="r1", reason="Truck is down")
    html = page(rep, url)
    assert "Truck is down" in html and 'value="r1"' not in html
    new_day = truckroutes.business_days_ahead(date.today())[4]
    post(boss, url + "/route/date", url, date=new_day.isoformat())
    assert f"Delivery date set to <strong>{new_day.isoformat()}" in page(rep, url)


def test_a_route_that_moves_or_disappears_shows_on_the_quote(app, rep):
    days = truckroutes.business_days_ahead(date.today())
    _routes(app, _row(day=days[1]))
    url = _quote_for(rep, app)
    post(rep, url + "/route", url, route_id="r1")
    _routes(app, _row(day=days[2]))
    assert f"moved to <strong>{days[2].isoformat()}" in page(rep, url)
    _routes(app)
    assert "no longer on the schedule" in page(rep, url)
