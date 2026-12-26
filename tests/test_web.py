"""The web app: sign-in, SKU master, the quote flow, and booking, against a fake Priority1."""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest

pytest.importorskip("flask")

from integrations.priority1 import Priority1Client  # noqa: E402
from palletquote import markup_for  # noqa: E402
from web import create_app, pricing  # noqa: E402
from web.app import default_client_factory  # noqa: E402
from web.auth import create_user, safe_next  # noqa: E402
from web.config import load_settings  # noqa: E402
from web.db import connect, init_db  # noqa: E402
from web.orders import OrderError, parse_lines, parse_order_number, parse_zip  # noqa: E402
from web.skus import clean_sku, parse_csv  # noqa: E402

PASSWORD = "correct horse battery"
ORIGIN = {
    "address": {"line1": "1 Dock Rd", "city": "Ashland", "state": "VA", "postal_code": "23005"},
    "contact": {"company": "Wine and Beer Supply", "name": "Dock", "phone": "8045550100"},
    "emergency": {"name": "Greg", "phone": "8045550111"},
}


def monday() -> date:
    day = date.today() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def offer(carrier, total, days, oid, charges=()):
    return {
        "id": oid, "carrierName": carrier, "transitDays": days, "serviceLevelDescription": "Standard",
        "rateQuoteDetail": {"total": total, "baseCost": total,
                            "charges": [{"code": c, "description": d, "amount": a} for c, d, a in charges]},
    }


def throttled(carrier="ABF Freight"):
    return {"carrierName": carrier, "errorMessages": [{"text": "TooManyRequests"}]}


class FakeP1:
    """Stands in for the HTTP function. ``rate_bodies`` is consumed one per call; the last repeats."""

    def __init__(self, rate_bodies=None, base_url="https://dev-api.priority1.com"):
        self.rate_bodies = rate_bodies or [self.default_body()]
        self.calls: list[tuple[str, dict]] = []
        self.dispatch_response = (200, {
            "id": 777, "totalCost": 440.0, "capacityProviderBolUrl": "https://example.test/bol",
            "shipmentIdentifiers": [{"type": "BILL_OF_LADING", "value": "BOL1"}, {"type": "PICKUP", "value": "PU1"}],
        })
        self.cancel_response = (200, {})
        self.base_url = base_url

    @staticmethod
    def default_body():
        return {"rateQuotes": [
            offer("Carrier A", 300.0, 4, 11, [("LGDEL", "Liftgate", 45.0)]),
            offer("Carrier B", 420.0, 2, 12),
            offer("Carrier C", 350.0, 3, 13),
        ], "invalidRateQuotes": [{"carrierName": "Carrier D", "errorMessages": [{"text": "Lane not serviced"}]}]}

    def poster(self, base_url, path, key, payload):
        self.calls.append((path, payload))
        if path.endswith("/rates"):
            body = self.rate_bodies[min(len([c for c in self.calls if c[0].endswith('/rates')]) - 1,
                                        len(self.rate_bodies) - 1)]
            return 200, body
        if path.endswith("/dispatch"):
            return self.dispatch_response
        if path.endswith("/cancel"):
            return self.cancel_response
        raise AssertionError(path)

    def client(self):
        return Priority1Client(self.base_url, "test-key", poster=self.poster)

    def paths(self):
        return [p for p, _ in self.calls]


@pytest.fixture
def fake():
    return FakeP1()


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def make_app(tmp_path, sleeps):
    def build(fake_p1, **overrides):
        values = dict(secret_key="test-secret", database_path=str(tmp_path / "t.sqlite3"), origin=ORIGIN,
                      p1_key="test-key", confirm_delays=(15.0,), local_login=True,
                      driving=False, secure_cookies=False, company_profile="wbs",
                      wbs_rates_file=str(Path(__file__).resolve().parents[1] / "config" / "wbs_rates.json"))
        values.update(overrides)
        settings = load_settings(env={}, **values)
        app = create_app(settings, client_factory=lambda _s: fake_p1.client() if fake_p1 else None,
                         sleep=sleeps.append)
        app.config["TESTING"] = True
        return app
    return build


@pytest.fixture
def app(make_app, fake):
    app = make_app(fake)
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae Rep", PASSWORD)
    create_user(conn, "boss@example.com", "Boss", PASSWORD, is_admin=True)
    conn.close()
    return app


def token(client, url="/login"):
    html = client.get(url).get_data(as_text=True)
    return re.search(r'name="_csrf" value="([^"]+)"', html).group(1)


def login(client, email="rep@example.com", password=PASSWORD):
    return client.post("/login", data={"_csrf": token(client), "email": email, "password": password})


@pytest.fixture
def rep(app):
    c = app.test_client()
    assert login(c).status_code == 302
    return c


def post(client, url, page="/", **data):
    return client.post(url, data={"_csrf": token(client, page), **data}, follow_redirects=True)


def add_sku(client, sku, **over):
    values = dict(sku=sku, name=sku, length_in="16", width_in="12", height_in="8", weight_lb="24",
                  units_per_case="1", cases_per_pallet="54", cases_per_layer="9", orientation="yaw_only",
                  stackable="1")
    values.update(over)
    return post(client, "/skus/edit", "/skus/edit", **values)


def new_quote(client, number="SO12345", zip_code="23219", lines="CAN24 20\nGRAIN 10", customer="Acme Cellars"):
    r = client.post("/quotes", data={"_csrf": token(client), "order_number": number, "dest_zip": zip_code,
                                     "lines": lines, "customer_name": customer})
    assert r.status_code == 302, r.get_data(as_text=True)
    return r.headers["Location"]


def stocked(client):
    add_sku(client, "CAN24")
    add_sku(client, "GRAIN", length_in="22", width_in="14", height_in="6", weight_lb="55",
            cases_per_pallet="40", cases_per_layer="4")


def page(client, url):
    return client.get(url).get_data(as_text=True)


# --- sign-in ------------------------------------------------------------------


def test_every_page_needs_a_sign_in(app):
    c = app.test_client()
    for url in ("/", "/skus", "/quotes/1", "/users"):
        r = c.get(url)
        assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_wrong_password_gets_one_vague_message_for_known_and_unknown_emails(app):
    c = app.test_client()
    a = login(c, "rep@example.com", "wrong password!!").get_data(as_text=True)
    b = login(c, "nobody@example.com", "wrong password!!").get_data(as_text=True)
    assert "do not match" in a and "do not match" in b
    assert c.get("/").status_code == 302


def test_five_bad_passwords_lock_the_account_even_for_the_right_password(app):
    c = app.test_client()
    for _ in range(5):
        login(c, password="wrong password!!")
    r = login(c)
    assert r.status_code == 200 and "do not match" in r.get_data(as_text=True)


def test_a_post_without_the_csrf_token_is_refused(rep):
    assert rep.post("/quotes", data={"order_number": "SO1"}).status_code == 400
    assert rep.post("/logout").status_code == 400


def test_login_only_follows_same_site_next_paths(app):
    with app.test_request_context():
        assert safe_next("https://evil.test/x") == "/"
        assert safe_next("//evil.test/x") == "/"
        assert safe_next("/\\evil.test") == "/"
        assert safe_next("/quotes/3") == "/quotes/3"
    c = app.test_client()
    r = c.post("/login?next=https://evil.test", data={"_csrf": token(c), "email": "rep@example.com",
                                                      "password": PASSWORD})
    assert r.headers["Location"] == "/"


def test_sign_out_ends_the_session(rep):
    assert post(rep, "/logout").request.path == "/login"
    assert rep.get("/").status_code == 302


def test_only_admins_manage_people(app, rep):
    assert rep.get("/users").status_code == 403
    boss = app.test_client()
    login(boss, "boss@example.com")
    assert boss.get("/users").status_code == 200
    r = post(boss, "/users", "/users", action="create", name="New", email="new@example.com",
             password="short")
    assert "at least 10" in r.get_data(as_text=True)
    r = post(boss, "/users", "/users", action="create", name="New", email="new@example.com",
             password="long enough pass")
    assert "Account created" in r.get_data(as_text=True)
    post(boss, "/users", "/users", action="disable", user_id="3")
    assert login(app.test_client(), "new@example.com", "long enough pass").status_code == 200


def test_cookies_and_headers_are_locked_down(app, rep):
    r = rep.get("/")
    assert r.headers["X-Frame-Options"] == "DENY" and "script-src 'self'" in r.headers["Content-Security-Policy"]
    cookie = app.test_client().get("/login").headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie


# --- order input --------------------------------------------------------------


@pytest.mark.parametrize("text,kind", [("so12345", "direct sale"), (" WBS-77 ", "website sale"), ("SO 9", "direct sale")])
def test_order_numbers_set_the_sale_type(text, kind):
    assert parse_order_number(text).kind == kind


@pytest.mark.parametrize("text", ["", "PO123", "12345", "SO", "SO!", "XSO12"])
def test_other_order_numbers_are_refused(text):
    with pytest.raises(OrderError):
        parse_order_number(text)


def test_zip_plus_four_uses_the_first_five_and_junk_is_refused():
    assert parse_zip("23219-1234") == "23219"
    for bad in ("2321", "abcde", "", "232190"):
        with pytest.raises(OrderError):
            parse_zip(bad)


def test_pasted_lines_accept_tabs_commas_and_spaces_and_name_every_bad_line():
    lines, errors = parse_lines("A-1\t12\nB 2, 3\nC  4\nD five\nE\n# note\n\n")
    assert lines == [("A-1", 12), ("B 2", 3), ("C", 4)]
    assert len(errors) == 2 and errors[0].startswith("Line 4") and errors[1].startswith("Line 5")
    assert parse_lines("")[1]
    layered, layer_errors = parse_lines("CAN12 10 2\nCAN12 11 1\nWidget 10, 4\nWidget 10\t4\nB 2, 3")
    assert layer_errors == []
    assert layered == [("CAN12", 2, 10), ("CAN12", 1, 11), ("Widget 10", 4), ("Widget 10", 4), ("B 2", 3)]


def test_a_bad_form_shows_every_problem_and_keeps_what_was_typed(rep):
    r = rep.post("/quotes", data={"_csrf": token(rep), "order_number": "PO1", "dest_zip": "12",
                                  "lines": "A x"})
    text = r.get_data(as_text=True)
    assert r.status_code == 400 and "starts with SO" in text and "five-digit" in text and "whole number" in text
    assert 'value="PO1"' in text


# --- SKU master ---------------------------------------------------------------


def test_a_sku_needs_positive_size_and_weight():
    for field in ("length_in", "width_in", "height_in", "weight_lb"):
        for bad in ("0", "-1", "", "abc", "nan", "inf"):
            values, errors = clean_sku({"sku": "X", "length_in": "1", "width_in": "1", "height_in": "1",
                                        "weight_lb": "1", field: bad})
            assert errors, (field, bad)


def test_unticked_boxes_save_as_off(rep):
    add_sku(rep, "SOFT", stackable="")
    r = page(rep, "/skus")
    assert "Do not stack" in r
    add_sku(rep, "SOFT", stackable="1")
    assert "Do not stack" not in page(rep, "/skus")


def test_sku_names_match_without_regard_to_case(rep):
    add_sku(rep, "can24")
    add_sku(rep, "GRAIN", length_in="22", width_in="14", height_in="6", weight_lb="55")
    url = new_quote(rep, lines="Can24 5")
    assert "Not in the SKU master" not in page(rep, url)


def test_csv_import_is_all_or_nothing(rep):
    good = "sku,length_in,width_in,height_in,weight_lb\nA,1,1,1,1\n"
    bad = good + "B,0,1,1,1\nC,1,1,1,\n"
    r = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": bad}, follow_redirects=True)
    text = r.get_data(as_text=True)
    assert "Row 3 (B)" in text and "Row 4 (C)" in text and "Nothing was imported" in text
    assert "<td>A</td>" not in text
    r = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": good}, follow_redirects=True)
    assert "Imported 1 SKU" in r.get_data(as_text=True)
    rows, errors, skipped = parse_csv("sku,length_in\nA,1\n")
    assert not rows and not skipped and "weight_lb" in errors[0]


def test_a_shipping_data_sheet_keeps_complete_rows_and_leaves_blanks(rep):
    text = (
        "SKU,Product,Units per case (Odoo name),Per pallet (Odoo name),Pallet type,"
        "Unit weight (lb),Unit height (in),Case length (in),Case width (in),Case height (in),Case weight (lb)\n"
        "PAK,Paktech,750,40,,1,2,24,16,10.5,23.7\n"
        "CAN,Can,,6224,Can 56x44,0.03,6.19,,,,\n"
        "WIDE,Wide can,1,1,Can 56x44,,,56,44,64,300\n"
        "BT,Bottle,,112,,1,11,12.75,9.75,11.75,15\n"
        ",No code,100,,,1,1,22,12.5,10.5,21\n"
    )
    rows, errors, skipped = parse_csv(text)
    assert errors == []
    assert [row["sku"] for row in rows] == ["PAK", "WIDE", "BT"]
    assert rows[0]["weight_lb"] == 23.7 and rows[0]["units_per_case"] == 750
    assert rows[0]["cases_per_pallet"] == 40 and rows[0]["pallet_length_in"] is None
    assert (rows[1]["pallet_length_in"], rows[1]["pallet_width_in"]) == (56.0, 44.0)
    assert rows[1]["weight_lb"] == 300 and rows[2]["units_per_case"] == 1
    assert any("CAN" in note and "blank" in note for note in skipped)
    assert any("no SKU" in note for note in skipped)
    saved = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": text}, follow_redirects=True)
    page = saved.get_data(as_text=True)
    assert "Imported 3 SKUs" in page and "<td>PAK</td>" in page and "<td>CAN</td>" not in page


def test_a_csv_row_with_an_extra_comma_names_the_row(rep):
    text = "sku,length_in,width_in,height_in,weight_lb\nA,1,1,1,1,extra\nB,2,2,2,2\n"
    rows, errors, skipped = parse_csv(text)
    assert [row["sku"] for row in rows] == ["B"] and skipped == []
    assert errors == ["Row 2: extra cells. Remove the extra comma."]
    trailing = "sku,length_in,width_in,height_in,weight_lb\nA,1,1,1,1,\n"
    rows, errors, skipped = parse_csv(trailing)
    assert rows == [] and "Row 2" in errors[0]
    r = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": text}, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "Row 2" in body and "Nothing was imported" in body
    assert "<td>A</td>" not in body and "<td>B</td>" not in body


def test_staff_save_refrigerated_or_dry_and_blank_stays_unknown(rep):
    base = {"sku": "X", "name": "Refrigerated wine", "length_in": "1", "width_in": "1", "height_in": "1",
            "weight_lb": "1"}
    values, errors = clean_sku(base)
    assert errors == [] and values["cold_chain"] is None
    values, errors = clean_sku({**base, "cold_chain": "refrigerated"})
    assert errors == [] and values["cold_chain"] == 1
    values, errors = clean_sku({**base, "cold_chain": "dry"})
    assert errors == [] and values["cold_chain"] == 0
    values, errors = clean_sku({**base, "cold_chain": "0"})
    assert errors == [] and values["cold_chain"] == 0
    _values, errors = clean_sku({**base, "cold_chain": "wine"})
    assert any("Cold chain" in error for error in errors)

    add_sku(rep, "COLD", name="Red wine", cold_chain="refrigerated")
    add_sku(rep, "DRY", name="Specialty grain", cold_chain="dry")
    add_sku(rep, "PLAIN", name="Refrigerated juice")
    conn = connect(rep.application.config["DATABASE"])
    stored = {row["sku"]: row["cold_chain"] for row in conn.execute("SELECT sku, cold_chain FROM skus")}
    conn.close()
    assert stored["COLD"] == 1 and stored["DRY"] == 0 and stored["PLAIN"] is None
    assert 'value="refrigerated" selected' in page(rep, "/skus/edit?sku=COLD")
    assert 'value="dry" selected' in page(rep, "/skus/edit?sku=DRY")
    plain = page(rep, "/skus/edit?sku=PLAIN")
    assert 'value="" selected' in plain and 'value="refrigerated" selected' not in plain
    listed = page(rep, "/skus")
    assert "Refrigerated" in listed and "Dry freight" in listed

    add_sku(rep, "COLD", name="Red wine", cold_chain="")
    conn = connect(rep.application.config["DATABASE"])
    cleared = conn.execute("SELECT cold_chain FROM skus WHERE sku = 'COLD'").fetchone()["cold_chain"]
    conn.close()
    assert cleared is None

    text = (
        "sku,length_in,width_in,height_in,weight_lb,name,cold_chain\n"
        "CSVCOLD,1,1,1,1,Red wine,refrigerated\n"
        "CSVDRY,1,1,1,1,Grain,dry\n"
        "CSVPLAIN,1,1,1,1,Refrigerated juice,\n"
    )
    imported = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": text}, follow_redirects=True)
    assert "Imported 3 SKUs" in imported.get_data(as_text=True)
    conn = connect(rep.application.config["DATABASE"])
    imported_rows = {row["sku"]: row["cold_chain"] for row in conn.execute(
        "SELECT sku, name, cold_chain FROM skus WHERE sku IN ('CSVCOLD', 'CSVDRY', 'CSVPLAIN')")}
    conn.close()
    assert imported_rows == {"CSVCOLD": 1, "CSVDRY": 0, "CSVPLAIN": None}
    bad = "sku,length_in,width_in,height_in,weight_lb,name,cold_chain\nBAD,1,1,1,1,Red wine,wine\n"
    refused = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": bad}, follow_redirects=True)
    body = refused.get_data(as_text=True)
    assert "Cold chain" in body and "Nothing was imported" in body and "<td>BAD</td>" not in body


def test_a_csv_write_failure_saves_no_rows(rep, monkeypatch):
    import sqlite3

    import web.skus as skus_mod

    real = skus_mod.save_sku
    seen = {"n": 0}

    def flaky(db, values, user_id, commit=True):
        seen["n"] += 1
        if seen["n"] == 2:
            raise sqlite3.OperationalError("disk full")
        real(db, values, user_id, commit=commit)

    monkeypatch.setattr(skus_mod, "save_sku", flaky)
    text = "sku,length_in,width_in,height_in,weight_lb\nA,1,1,1,1\nB,2,2,2,2\n"
    r = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": text}, follow_redirects=True)
    assert "nothing was saved" in r.get_data(as_text=True).lower()
    assert "<td>A</td>" not in page(rep, "/skus") and "<td>B</td>" not in page(rep, "/skus")


def test_a_count_sqlite_cannot_store_rejects_the_whole_import(rep):
    text = (
        "sku,length_in,width_in,height_in,weight_lb,cases_per_pallet\n"
        "A,1,1,1,1,1\n"
        "B,1,1,1,1,9223372036854775808\n"
    )
    r = rep.post("/skus/import", data={"_csrf": token(rep, "/skus"), "csv_text": text}, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert "Row 3 (B)" in body and "larger than a count can be" in body and "Nothing was imported" in body
    assert "<td>A</td>" not in body
    values, errors = clean_sku({"sku": "OK", "length_in": "1", "width_in": "1", "height_in": "1",
                                "weight_lb": "1", "cases_per_pallet": "9223372036854775807"})
    assert not errors and values["cases_per_pallet"] == 9223372036854775807


# --- the quote flow -----------------------------------------------------------


def test_case_counts_are_expanded_to_units_before_planning(rep):
    add_sku(rep, "SIX", units_per_case="24", cases_per_pallet="10", cases_per_layer="5",
            length_in="16", width_in="12", height_in="8", weight_lb="24")
    url = new_quote(rep, lines="SIX 2")
    text = page(rep, url)
    if "Stacking needs your decision" in text:
        text = post(rep, url + "/stacking", url, plan="compact").get_data(as_text=True)
    assert "2 x SIX" in text and "repacked" not in text


def _can_version(client, sku, layer, height, weight, units):
    add_sku(
        client, sku, name=f"12oz {layer} layer", length_in="56", width_in="44", height_in=str(height),
        weight_lb=str(weight), units_per_case=str(units), cases_per_pallet="1", cases_per_layer="1",
        pallet_length_in="56", pallet_width_in="44", family="CAN12", layer_count=str(layer),
    )


def test_choosing_10_or_11_layers_builds_that_saved_version(rep, app):
    # Heights and weights here are stand-ins. Real 12oz sizes are entered on the SKU, not guessed.
    _can_version(rep, "CAN12-10", 10, 60, 280, 3890)
    _can_version(rep, "CAN12-11", 11, 70, 308, 4279)
    url = new_quote(rep, lines="CAN12 1")
    waiting = page(rep, url)
    assert "Build this layer" in waiting and "10 layers" in waiting and "11 layers" in waiting
    assert "Not in the SKU master" not in waiting and "56 x 44 x 60" not in waiting
    built = post(rep, url + "/layer", url, index="0", layer="10").get_data(as_text=True)
    assert "56 x 44 x 65.5" in built and "280" in built and "1 x CAN12-10" in built
    assert quote_row(app, qid(url))["lines_json"] == '[["CAN12-10", 1]]'
    switched = post(rep, url + "/layer", url, index="0", layer="11").get_data(as_text=True)
    assert "56 x 44 x 75.5" in switched and "308" in switched and "1 x CAN12-11" in switched
    assert "56 x 44 x 60" not in switched


def test_choosing_a_layer_keeps_a_unit_count(rep, app):
    add_sku(rep, "CAN12-10", name="12oz 10 layer", length_in="16", width_in="12", height_in="8",
            weight_lb="10", units_per_case="10", cases_per_pallet="20", cases_per_layer="5",
            family="CAN12", layer_count="10")
    add_sku(rep, "CAN12-11", name="12oz 11 layer", length_in="16", width_in="12", height_in="9",
            weight_lb="11", units_per_case="11", cases_per_pallet="20", cases_per_layer="5",
            family="CAN12", layer_count="11")
    url = new_quote(rep, lines="CAN12 110 units")
    waiting = page(rep, url)
    assert "110 units" in waiting and "Build this layer" in waiting
    assert "Carrier rates" not in waiting
    built = post(rep, url + "/layer", url, index="0", layer="10").get_data(as_text=True)
    assert quote_row(app, qid(url))["lines_json"] == '[["CAN12-10", 110, "units"]]'
    assert "11 x CAN12-10" in built and "110 x CAN12-10" not in built
    switched = post(rep, url + "/layer", url, index="0", layer="11").get_data(as_text=True)
    assert quote_row(app, qid(url))["lines_json"] == '[["CAN12-11", 110, "units"]]'
    assert "10 x CAN12-11" in switched and "110 x CAN12-11" not in switched


def test_a_named_layer_or_a_version_sku_builds_without_asking_again(rep):
    _can_version(rep, "CAN12-10", 10, 60, 280, 3890)
    _can_version(rep, "CAN12-11", 11, 70, 308, 4279)
    named = page(rep, new_quote(rep, lines="CAN12 11 2"))
    assert named.count("56 x 44 x 75.5") == 2 and "1 x CAN12-11" in named
    direct = page(rep, new_quote(rep, number="SO12346", lines="CAN12-10 1"))
    assert "56 x 44 x 65.5" in direct and "1 x CAN12-10" in direct


def test_a_booked_quote_keeps_the_layer_it_was_built_with(rep, app):
    _can_version(rep, "CAN12-10", 10, 60, 280, 3890)
    _can_version(rep, "CAN12-11", 11, 70, 308, 4279)
    url = new_quote(rep, lines="CAN12 1")
    post(rep, url + "/layer", url, index="0", layer="10")
    force_status(app, qid(url), "booked")
    text = post(rep, url + "/layer", url, index="0", layer="11").get_data(as_text=True)
    assert "pallet plan can no longer change" in text
    assert "56 x 44 x 65.5" in text and "56 x 44 x 70" not in text


def test_a_sku_named_with_10_or_11_is_not_read_as_a_layer(rep):
    add_sku(rep, "Widget 10", cases_per_pallet="4", cases_per_layer="4")
    tabbed = page(rep, new_quote(rep, lines="Widget 10\t4"))
    assert "Not in the SKU master" not in tabbed
    assert "4 x Widget 10" in tabbed
    spaced = page(rep, new_quote(rep, number="SO12346", lines="Widget 10 4"))
    assert "Not in the SKU master" not in spaced
    assert "4 x Widget 10" in spaced
    missing = page(rep, new_quote(rep, number="SO12347", lines="Widget 11 2"))
    assert "Not in the SKU master" in missing
    assert "sku=Widget+11" in missing


def test_switching_layers_uses_the_sku_the_line_resolved_to(rep, app):
    add_sku(rep, "CAN12 10", length_in="56", width_in="44", height_in="60", weight_lb="280",
            units_per_case="10", cases_per_pallet="1", cases_per_layer="1", pallet_length_in="56",
            pallet_width_in="44", family="CAN-12OZ", layer_count="10")
    add_sku(rep, "CAN12 11", length_in="56", width_in="44", height_in="70", weight_lb="308",
            units_per_case="11", cases_per_pallet="1", cases_per_layer="1", pallet_length_in="56",
            pallet_width_in="44", family="CAN-12OZ", layer_count="11")
    url = new_quote(rep, lines="CAN12 10 2")
    shown = page(rep, url)
    assert "56 x 44 x 65.5" in shown and "11 layers" in shown
    switched = post(rep, url + "/layer", url, index="0", layer="11").get_data(as_text=True)
    assert "There is no 11-layer" not in switched
    assert "56 x 44 x 75.5" in switched and "56 x 44 x 60" not in switched
    assert quote_row(app, qid(url))["lines_json"] == '[["CAN12 11", 2]]'


def test_one_order_code_has_one_sku_per_layer(rep):
    _can_version(rep, "CAN12-10", 10, 60, 280, 3890)
    second = add_sku(
        rep, "CAN12-10B", name="other", length_in="56", width_in="44", height_in="60", weight_lb="280",
        units_per_case="3890", cases_per_pallet="1", cases_per_layer="1", pallet_length_in="56",
        pallet_width_in="44", family="CAN12", layer_count="10",
    )
    assert second.status_code == 400 and "already the 10-layer version" in second.get_data(as_text=True)


def test_pallet_footprint_and_layer_count_are_checked_and_old_databases_gain_the_columns(tmp_path):
    base = {"sku": "X", "length_in": "1", "width_in": "1", "height_in": "1", "weight_lb": "1"}
    values, errors = clean_sku(dict(base))
    assert errors == [] and values["pallet_length_in"] is None and values["layer_count"] is None
    values, errors = clean_sku({**base, "pallet_length_in": "56", "pallet_width_in": "44",
                                "layer_count": "10", "family": "CAN12"})
    assert errors == [] and values["layer_count"] == 10 and values["family"] == "CAN12"
    assert (values["pallet_length_in"], values["pallet_width_in"]) == (56.0, 44.0)
    _values, errors = clean_sku({**base, "pallet_length_in": "56"})
    assert any("go together" in error for error in errors)
    _values, errors = clean_sku({**base, "layer_count": "9", "family": "CAN12"})
    assert any("10 or 11" in error for error in errors)
    _values, errors = clean_sku({**base, "layer_count": "11"})
    assert any("order code" in error for error in errors)
    rows, errors, skipped = parse_csv(
        "sku,length_in,width_in,height_in,weight_lb,family,layer_count,pallet_length_in,pallet_width_in\n"
        "CAN12-10,56,44,60,280,CAN12,10,56,44\n"
    )
    assert errors == [] and skipped == [] and rows[0]["layer_count"] == 10 and rows[0]["pallet_length_in"] == 56.0
    path = tmp_path / "old.db"
    old = connect(str(path))
    old.executescript(
        "CREATE TABLE skus (sku TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', length_in REAL NOT NULL,"
        " width_in REAL NOT NULL, height_in REAL NOT NULL, weight_lb REAL NOT NULL,"
        " units_per_case INTEGER NOT NULL DEFAULT 1, cases_per_pallet INTEGER, cases_per_layer INTEGER,"
        " nmfc_class TEXT, fragile INTEGER NOT NULL DEFAULT 0, stackable INTEGER NOT NULL DEFAULT 1,"
        " upright_only INTEGER NOT NULL DEFAULT 0, orientation TEXT NOT NULL DEFAULT 'yaw_only',"
        " updated_by INTEGER, updated_at TEXT NOT NULL);"
        "INSERT INTO skus (sku, length_in, width_in, height_in, weight_lb, updated_at)"
        " VALUES ('KEEP', 1, 1, 1, 1, 'x');"
    )
    old.commit()
    old.close()
    init_db(str(path))
    init_db(str(path))
    conn = connect(str(path))
    names = {row[1] for row in conn.execute("PRAGMA table_info(skus)")}
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(skus)")}
    kept = conn.execute("SELECT sku, pallet_length_in, layer_count, family FROM skus").fetchall()
    conn.close()
    assert {"pallet_length_in", "pallet_width_in", "layer_count", "family"} <= names
    assert "skus_family_layer" in indexes
    assert [tuple(row) for row in kept] == [("KEEP", None, None, None)]


def test_missing_skus_block_the_plan_and_link_to_the_sku_form(rep):
    url = new_quote(rep)
    text = page(rep, url)
    assert text.count("Not in the SKU master") == 2 and "/skus/edit?sku=CAN24" in text
    assert "Carrier rates" not in text


def test_a_zero_weight_sku_rejects_the_order_on_screen(rep):
    # the form refuses zero weight, so put one in directly the way a bad import could
    stocked(rep)
    conn = connect(rep.application.config["DATABASE"])
    conn.execute("UPDATE skus SET weight_lb = 0 WHERE sku = 'CAN24'")
    conn.commit(); conn.close()
    text = page(rep, new_quote(rep))
    assert "cannot be quoted yet" in text and "Carrier rates" not in text


def test_stacking_must_be_decided_before_rates(rep, fake):
    stocked(rep)
    url = new_quote(rep)
    text = page(rep, url)
    assert "Stacking needs your decision" in text and "Recommended" in text and "Get rates" not in text
    r = rep.post(url + "/rates", data={"_csrf": token(rep, url), "pickup": monday().isoformat()},
                 follow_redirects=True)
    assert "stacking choice" in r.get_data(as_text=True) and fake.calls == []


def test_an_unknown_plan_choice_is_refused(rep):
    stocked(rep)
    url = new_quote(rep)
    r = post(rep, url + "/stacking", url, plan="nonsense")
    assert "Pick one of the listed" in r.get_data(as_text=True)


def decided(rep, plan="safe", **kw):
    stocked(rep)
    url = new_quote(rep, **kw)
    post(rep, url + "/stacking", url, plan=plan)
    return url


def rates(rep, url, *codes, pickup=None):
    return post(rep, url + "/rates", url, pickup=(pickup or monday()).isoformat(), accessorial=list(codes))


def test_rates_show_three_picks_with_reasons_and_every_offer(rep, fake):
    url = decided(rep)
    text = rates(rep, url).get_data(as_text=True)
    assert "Cheapest" in text and "Fastest" in text and "Best balance" in text
    assert "Lowest price to the customer of 3 carriers" in text and "Carrier D" in text and "Lane not serviced" in text
    assert "$412.00" in text  # 300 + 112 markup
    assert fake.paths() == ["/v2/ltl/quotes/rates"]
    sent = fake.calls[0][1]
    assert sent["originZipCode"] == "23005" and sent["destinationZipCode"] == "23219"
    assert len(sent["items"]) == 2


def test_accessorials_go_in_the_request_and_their_charge_is_marked(rep, fake):
    url = decided(rep)
    text = rates(rep, url, "LGDEL", "BOGUS").get_data(as_text=True)
    assert fake.calls[0][1]["accessorialServices"] == [{"code": "LGDEL"}]
    assert "your pick" in text and "$45.00" in text


def test_pickup_must_be_a_future_weekday(rep, fake):
    url = decided(rep)
    saturday = date.today() + timedelta(days=(5 - date.today().weekday()) % 7 or 7)
    assert "weekday" in rates(rep, url, pickup=saturday).get_data(as_text=True)
    assert "weekday" in rates(rep, url, pickup=date.today() - timedelta(days=1)).get_data(as_text=True)
    assert fake.calls == []


def test_a_throttled_response_is_warned_about(rep, fake):
    fake.rate_bodies = [{"rateQuotes": [offer("Carrier A", 420.0, 4, 11)], "invalidRateQuotes": [throttled()]}]
    url = decided(rep)
    assert "ABF Freight was rate limited" in rates(rep, url).get_data(as_text=True)


def test_a_failed_rates_call_says_so_and_stores_nothing(rep, fake):
    url = decided(rep)
    fake.poster = lambda *a: (500, "oops")
    text = rates(rep, url).get_data(as_text=True)
    assert "HTTP 500" in text and "Carrier rates" in text and "Our three picks" not in text


def test_choosing_a_carrier_rechecks_the_price_and_waits_between_reads(rep, fake, sleeps):
    url = decided(rep)
    rates(rep, url)
    text = post(rep, url + "/select", url, carrier="Carrier A").get_data(as_text=True)
    assert "Confirmed. Carrier cost $300.00" in text
    assert sleeps == [15.0]
    assert len([p for p in fake.paths() if p.endswith("/rates")]) == 2


def test_a_price_that_only_held_in_throttled_responses_cannot_be_booked(rep, fake, sleeps):
    clean = {"rateQuotes": [offer("Carrier A", 325.8, 4, 11)], "invalidRateQuotes": []}
    hot = {"rateQuotes": [offer("Carrier A", 406.6, 4, 11)], "invalidRateQuotes": [throttled()]}
    fake.rate_bodies = [clean, hot]
    url = decided(rep)
    rates(rep, url)
    fake.rate_bodies = [hot]
    text = post(rep, url + "/select", url, carrier="Carrier A").get_data(as_text=True)
    assert "rate limiting" in text and "Confirmed." not in text
    assert 'name="agree"' not in text  # no booking form
    assert "406.60" in text
    r = post(rep, url + "/book", url, agree="1", expect_cents="0")
    assert "Confirm the carrier price" in r.get_data(as_text=True)
    assert not any(p.endswith("/dispatch") for p in fake.paths())


def test_an_unstable_price_cannot_be_booked(rep, fake, sleeps):
    first = {"rateQuotes": [offer("Carrier A", 300.0, 4, 11)]}
    fake.rate_bodies = [first]
    url = decided(rep)
    rates(rep, url)
    # every later call returns a higher price
    prices = iter([350.0, 400.0, 450.0, 500.0, 550.0])
    orig = fake.poster

    def moving(base_url, path, key, payload):
        if path.endswith("/rates") and len([c for c in fake.calls if c[0].endswith("/rates")]) >= 1:
            fake.calls.append((path, payload))
            return 200, {"rateQuotes": [offer("Carrier A", next(prices), 4, 11)]}
        return orig(base_url, path, key, payload)

    fake.poster = moving
    text = post(rep, url + "/select", url, carrier="Carrier A").get_data(as_text=True)
    assert "kept moving" in text and "Confirmed." not in text


def confirmed(rep, fake, carrier="Carrier A"):
    url = decided(rep)
    rates(rep, url, "LGDEL")
    post(rep, url + "/select", url, carrier=carrier)
    return url


SHIP_TO = dict(company="Acme Brewing", contact_name="Pat", phone="5550100", line1="9 Hop St", city="Richmond",
               state="va", agree="1")


def book(rep, url, **over):
    data = {**SHIP_TO, "expect_cents": "34500", **over}  # 300 + 45 liftgate? price is carrier total + markup
    data = {k: v for k, v in data.items() if v is not None}
    return post(rep, url + "/book", url, **data)


def expected_cents(rep, url):
    html = page(rep, url)
    return re.search(r'name="expect_cents" value="(\d+)"', html).group(1)


def test_the_booking_form_appears_only_after_a_confirmed_price(rep, fake):
    url = confirmed(rep, fake)
    text = page(rep, url)
    assert "Book Carrier A in sandbox" in text and "Priority1 sandbox" in text
    assert f'value="{round((300.0 + markup_for(300.0)) * 100)}"' in text


def test_booking_dispatches_the_confirmed_offer_and_stores_the_result(rep, fake):
    url = confirmed(rep, fake)
    text = book(rep, url, expect_cents=expected_cents(rep, url)).get_data(as_text=True)
    assert "Booked with Carrier A in the Priority1 sandbox" in text and "BOL1" in text and "777" in text
    path, body = fake.calls[-1]
    assert path == "/v2/ltl/shipments/dispatch" and body["quoteId"] == 11
    assert body["destinationLocation"]["address"]["state"] == "VA"
    assert body["destinationLocation"]["address"]["postalCode"] == "23219"
    assert body["shipmentIdentifiers"][0]["value"] == "SO12345"
    assert body["originLocation"]["address"]["addressLine1"] == "1 Dock Rd"


def test_booking_needs_the_tick_the_price_and_the_ship_to_details(rep, fake):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)
    assert "Tick the box" in book(rep, url, expect_cents=cents, agree=None).get_data(as_text=True)
    assert "price changed" in book(rep, url, expect_cents="1").get_data(as_text=True)
    text = book(rep, url, expect_cents=cents, company="", state="Virginia").get_data(as_text=True)
    assert "ship-to company" in text and "two letters" in text
    assert not any(p.endswith("/dispatch") for p in fake.paths())


def test_a_booked_order_cannot_be_booked_twice_or_changed(rep, fake):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)
    book(rep, url, expect_cents=cents)
    again = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "Confirm the carrier price" in again
    assert len([p for p in fake.paths() if p.endswith("/dispatch")]) == 1
    assert "can no longer change" in post(rep, url + "/stacking", url, plan="compact").get_data(as_text=True)
    assert "cannot be re-quoted" in rates(rep, url).get_data(as_text=True)
    assert len([p for p in fake.paths() if p.endswith("/rates")]) == 2


@pytest.mark.parametrize("http_status", [500, 502, 503, 504])
def test_a_server_error_on_dispatch_does_not_open_another_booking(rep, fake, http_status):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)
    fake.dispatch_response = (http_status, {"message": "gateway"})
    text = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert f"HTTP {http_status}" in text and "will not be dispatched again" in text
    assert "Book Carrier A" not in text
    assert quote_row(rep.application, qid(url))["status"] == "book_unknown"
    fake.dispatch_response = (200, {"id": 5, "shipmentIdentifiers": []})
    again = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "may have gone through" in again
    assert len([p for p in fake.paths() if p.endswith("/dispatch")]) == 1


def test_a_rejected_dispatch_leaves_the_order_ready_to_try_again(rep, fake):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)
    fake.dispatch_response = (400, {"message": "bad address"})
    text = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "did not accept the booking (HTTP 400)" in text and "Book Carrier A" in text
    fake.dispatch_response = (200, {"id": 5, "shipmentIdentifiers": []})
    assert "Booked with" in book(rep, url, expect_cents=cents).get_data(as_text=True)


def qid(url) -> int:
    return int(url.rstrip("/").rsplit("/", 1)[-1])


def force_status(app, quote_id, status):
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE quotes SET status = ?, version = version + 1 WHERE id = ?", (status, quote_id))
    conn.commit()
    conn.close()


def quote_row(app, quote_id):
    conn = connect(app.config["DATABASE"])
    row = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    conn.close()
    return row


def test_a_slow_price_check_does_not_reopen_a_booked_quote(rep, fake, monkeypatch):
    url = confirmed(rep, fake)
    quote_id = qid(url)

    def slow(*args, **kwargs):
        force_status(rep.application, quote_id, "booked")
        return {"status": "confirmed", "carrier": "Carrier A", "final_cost": 300.0, "costs": [300.0],
                "clean_costs": [300.0], "discarded_costs": [], "tier_changed": False, "notes": [],
                "offer_id": 99, "markup": 112.0, "customer_price": 412.0}

    monkeypatch.setattr(pricing, "confirm_selected", slow)
    text = post(rep, url + "/select", url, carrier="Carrier A").get_data(as_text=True)
    assert "changed while that was running" in text
    row = quote_row(rep.application, quote_id)
    assert row["status"] == "booked" and json.loads(row["selected_json"])["offer_id"] == 11


def test_a_slow_rate_pull_does_not_reopen_a_booked_quote(rep, fake, monkeypatch):
    url = confirmed(rep, fake)
    quote_id = qid(url)
    real = pricing.run_rates

    def slow(*args, **kwargs):
        force_status(rep.application, quote_id, "booked")
        return real(*args, **kwargs)

    monkeypatch.setattr(pricing, "run_rates", slow)
    text = rates(rep, url).get_data(as_text=True)
    assert "changed while that was running" in text
    row = quote_row(rep.application, quote_id)
    assert row["status"] == "booked" and row["selected_json"] is not None


def test_a_slow_stacking_choice_does_not_overwrite_a_booked_quote(rep, monkeypatch):
    import web.quotes as quotes_mod

    url = decided(rep, "safe")
    quote_id = qid(url)
    real = quotes_mod.make_bundle

    def slow(db, quote, accessorials=()):
        force_status(rep.application, quote_id, "booked")
        return real(db, quote, accessorials)

    csrf = token(rep, url)
    monkeypatch.setattr(quotes_mod, "make_bundle", slow)
    text = rep.post(url + "/stacking", data={"_csrf": csrf, "plan": "compact"}, follow_redirects=True).get_data(as_text=True)
    assert "changed while that was running" in text
    row = quote_row(rep.application, quote_id)
    assert row["status"] == "booked" and row["plan_choice"] == "safe"


def test_a_lost_dispatch_reply_blocks_another_booking(rep, fake):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)

    def drop(base_url, path, key, payload):
        fake.calls.append((path, payload))
        if path.endswith("/dispatch"):
            raise RuntimeError("could not reach Priority1: TimeoutError")
        return FakeP1.poster(fake, base_url, path, key, payload)

    fake.poster = drop
    text = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "will not be dispatched again" in text and "Book Carrier A" not in text
    fake.poster = FakeP1.poster.__get__(fake, FakeP1)
    fake.dispatch_response = (200, {"id": 5, "shipmentIdentifiers": []})
    again = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "may have gone through" in again
    assert len([p for p in fake.paths() if p.endswith("/dispatch")]) == 1
    assert quote_row(rep.application, qid(url))["status"] == "book_unknown"


def test_an_unreadable_dispatch_success_blocks_another_booking(rep, fake):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)
    fake.dispatch_response = (200, "not json")
    text = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "could not be read" in text and "Book Carrier A" not in text
    fake.dispatch_response = (200, {"id": 5, "shipmentIdentifiers": []})
    again = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "may have gone through" in again
    assert len([p for p in fake.paths() if p.endswith("/dispatch")]) == 1


def test_a_success_without_a_shipment_id_blocks_another_booking(rep, fake):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)
    fake.dispatch_response = (200, {})
    text = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "could not be read" in text and quote_row(rep.application, qid(url))["status"] == "book_unknown"
    fake.dispatch_response = (200, {"id": 5, "shipmentIdentifiers": []})
    assert "may have gone through" in book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert len([p for p in fake.paths() if p.endswith("/dispatch")]) == 1


def test_an_unreadable_dispatch_cost_does_not_stick_in_booking(rep, fake):
    url = confirmed(rep, fake)
    cents = expected_cents(rep, url)
    fake.dispatch_response = (200, {"id": 9, "totalCost": "nope"})
    text = book(rep, url, expect_cents=cents).get_data(as_text=True)
    assert "could not be read" in text
    assert quote_row(rep.application, qid(url))["status"] == "book_unknown"
    fake.dispatch_response = (200, {"id": 5, "shipmentIdentifiers": []})
    assert len([p for p in fake.paths() if p.endswith("/dispatch")]) == 1
    assert "may have gone through" in book(rep, url, expect_cents=cents).get_data(as_text=True)


def test_booking_refuses_a_pickup_date_that_has_passed(rep, fake):
    url = confirmed(rep, fake)
    quote_id = qid(url)
    cents = expected_cents(rep, url)
    saturday = date.today() + timedelta(days=(5 - date.today().weekday()) % 7 or 7)

    def store_pickup(day):
        body = json.loads(quote_row(rep.application, quote_id)["rates_json"])
        body["pickup"] = day.isoformat()
        conn = connect(rep.application.config["DATABASE"])
        conn.execute("UPDATE quotes SET rates_json = ? WHERE id = ?", (json.dumps(body), quote_id))
        conn.commit()
        conn.close()

    for day in (saturday, date.today() - timedelta(days=2)):
        store_pickup(day)
        shown = page(rep, url)
        assert "Get fresh rates" in shown
        assert "Choose</button>" not in shown
        assert "Book Carrier A" not in shown
        assert "Update order lines" in shown
        text = book(rep, url, expect_cents=cents).get_data(as_text=True)
        assert "Get rates again" in text
        assert quote_row(rep.application, quote_id)["status"] == "confirmed"
        assert not any(p.endswith("/dispatch") for p in fake.paths())
    rates(rep, url, "LGDEL")
    post(rep, url + "/select", url, carrier="Carrier A")
    booked = book(rep, url, expect_cents=expected_cents(rep, url)).get_data(as_text=True)
    assert "Booked with Carrier A" in booked
    assert len([p for p in fake.paths() if p.endswith("/dispatch")]) == 1


def test_booking_refuses_a_different_ship_from_zip(rep, fake):
    url = confirmed(rep, fake)
    address = rep.application.config["SETTINGS"].origin["address"]
    original = address["postal_code"]
    address["postal_code"] = "10001"
    try:
        text = book(rep, url, expect_cents=expected_cents(rep, url)).get_data(as_text=True)
    finally:
        address["postal_code"] = original
    assert "Start a new quote" in text
    assert not any(p.endswith("/dispatch") for p in fake.paths())


def test_an_older_confirmation_books_the_saved_nested_delivery(rep, fake):
    url = confirmed(rep, fake)
    quote_id = qid(url)
    selected = json.loads(quote_row(rep.application, quote_id)["selected_json"])
    for key in ("transit_days", "delivery_date", "service_level"):
        selected.pop(key, None)
    selected["offer"] = {
        "delivery_date": "2026-12-15T00:00:00",
        "transit_days": 6,
        "service_level": "Guaranteed",
    }
    conn = connect(rep.application.config["DATABASE"])
    conn.execute("UPDATE quotes SET selected_json = ? WHERE id = ?", (json.dumps(selected), quote_id))
    conn.commit()
    conn.close()
    assert "2026-12-15" in page(rep, url)
    book(rep, url, expect_cents=expected_cents(rep, url))
    body = fake.calls[-1][1]
    assert body["quoteId"] == selected["offer_id"]
    assert body["deliveryWindow"]["date"] == "12/15/2026"


def test_booking_sends_the_delivery_from_the_latest_clean_offer(rep, fake):
    fake.rate_bodies = [
        fake.default_body(),
        {"rateQuotes": [{**offer("Carrier A", 300.0, 2, 99), "deliveryDate": "2026-12-01T00:00:00",
                         "serviceLevelDescription": "Guaranteed"}]},
    ]
    url = confirmed(rep, fake)
    assert "2026-12-01" in page(rep, url)
    book(rep, url, expect_cents=expected_cents(rep, url))
    body = fake.calls[-1][1]
    assert body["quoteId"] == 99 and body["deliveryWindow"]["date"] == "12/01/2026"


def test_a_booked_quote_keeps_its_pallets_after_the_sku_changes(rep, fake):
    url = confirmed(rep, fake)
    booked = book(rep, url, expect_cents=expected_cents(rep, url)).get_data(as_text=True)
    assert "Cancel this booking" in booked
    rows = re.findall(r'<td class="num">([^<]+)</td>', booked)
    conn = connect(rep.application.config["DATABASE"])
    conn.execute("UPDATE skus SET weight_lb = 0, length_in = 1 WHERE sku = 'CAN24'")
    conn.commit()
    conn.close()
    later = page(rep, url)
    assert "cannot be quoted yet" not in later and "Cancel this booking" in later
    assert re.findall(r'<td class="num">([^<]+)</td>', later) == rows
    assert "These are the pallets that were priced" in later


def test_an_older_booked_quote_keeps_the_saved_handoff(rep, fake):
    url = confirmed(rep, fake)
    booked = book(rep, url, expect_cents=expected_cents(rep, url)).get_data(as_text=True)
    dims = re.findall(r'<td class="num">([^<]+)</td>', booked)
    conn = connect(rep.application.config["DATABASE"])
    row = conn.execute("SELECT plan_json FROM quotes WHERE id = ?", (qid(url),)).fetchone()
    snap = json.loads(row["plan_json"])
    snap.pop("pallets")
    conn.execute(
        "UPDATE quotes SET plan_json = ? WHERE id = ?",
        (json.dumps(snap), qid(url)),
    )
    conn.execute("UPDATE skus SET units_per_case = 24, weight_lb = 99 WHERE sku = 'CAN24'")
    conn.commit()
    conn.close()
    later = page(rep, url)
    assert "Case list was not stored with this quote." in later
    assert "Cancel this booking" in later and "cannot be quoted yet" not in later
    assert re.findall(r'<td class="num">([^<]+)</td>', later) == dims


def test_production_booking_is_off_unless_explicitly_allowed(make_app):
    prod = FakeP1(base_url="https://api.priority1.com")
    app = make_app(prod)
    conn = connect(app.config["DATABASE"]); create_user(conn, "rep@example.com", "Rae", PASSWORD); conn.close()
    c = app.test_client(); login(c)
    url = confirmed(c, prod)
    text = page(c, url)
    assert "production" in text and "only books in the Priority1 sandbox" in text and 'name="agree"' not in text
    assert "limited to the Priority1 sandbox" in book(c, url).get_data(as_text=True)
    assert not any(p.endswith("/dispatch") for p in prod.paths())


def test_production_booking_works_when_the_operator_allows_it(make_app):
    prod = FakeP1(base_url="https://api.priority1.com")
    app = make_app(prod, allow_production_booking=True)
    conn = connect(app.config["DATABASE"]); create_user(conn, "rep@example.com", "Rae", PASSWORD); conn.close()
    c = app.test_client(); login(c)
    url = confirmed(c, prod)
    assert "Booked with Carrier A" in book(c, url, expect_cents=expected_cents(c, url)).get_data(as_text=True)


def test_origin_details_are_required_before_booking(make_app):
    fake = FakeP1()
    app = make_app(fake, origin={}, origin_zip="10001")
    conn = connect(app.config["DATABASE"]); create_user(conn, "rep@example.com", "Rae", PASSWORD); conn.close()
    c = app.test_client(); login(c)
    url = confirmed(c, fake)
    assert "instance/origin.json" in page(c, url)
    assert "Fill in instance/origin.json first" in book(c, url, expect_cents=expected_cents(c, url)).get_data(as_text=True)
    assert not any(p.endswith("/dispatch") for p in fake.paths())


def test_cancel_refuses_a_booking_from_another_environment(rep, fake):
    url = confirmed(rep, fake)
    book(rep, url, expect_cents=expected_cents(rep, url))
    quote_id = qid(url)
    booking = json.loads(quote_row(rep.application, quote_id)["booking_json"])
    assert booking["sandbox"] is True

    def cancel_calls():
        return [path for path in fake.paths() if path.endswith("/cancel")]

    fake.base_url = "https://api.priority1.com"
    switched = post(rep, url + "/cancel", url, agree="1").get_data(as_text=True)
    assert "not sent" in switched and "sandbox" in switched and "production" in switched
    assert cancel_calls() == []
    assert quote_row(rep.application, quote_id)["status"] == "booked"

    fake.base_url = "https://dev-api.priority1.com"
    booking["sandbox"] = False
    conn = connect(rep.application.config["DATABASE"])
    conn.execute("UPDATE quotes SET booking_json = ? WHERE id = ?", (json.dumps(booking), quote_id))
    conn.commit()
    conn.close()
    flipped = post(rep, url + "/cancel", url, agree="1").get_data(as_text=True)
    assert "not sent" in flipped and "production" in flipped and "sandbox" in flipped
    assert cancel_calls() == []
    assert quote_row(rep.application, quote_id)["status"] == "booked"

    booking.pop("sandbox")
    conn = connect(rep.application.config["DATABASE"])
    conn.execute("UPDATE quotes SET booking_json = ? WHERE id = ?", (json.dumps(booking), quote_id))
    conn.commit()
    conn.close()
    missing = post(rep, url + "/cancel", url, agree="1").get_data(as_text=True)
    assert "not sent" in missing and "does not record" in missing
    assert cancel_calls() == []

    booking["sandbox"] = True
    conn = connect(rep.application.config["DATABASE"])
    conn.execute("UPDATE quotes SET booking_json = ? WHERE id = ?", (json.dumps(booking), quote_id))
    conn.commit()
    conn.close()
    assert "Booking cancelled" in post(rep, url + "/cancel", url, agree="1").get_data(as_text=True)
    assert cancel_calls() == ["/v2/ltl/shipments/cancel"]


def test_cancelling_calls_the_carrier_and_needs_the_tick(rep, fake):
    url = confirmed(rep, fake)
    book(rep, url, expect_cents=expected_cents(rep, url))
    assert "Tick the box" in post(rep, url + "/cancel", url).get_data(as_text=True)
    fake.cancel_response = (500, "no")
    assert "did not cancel" in post(rep, url + "/cancel", url, agree="1").get_data(as_text=True)
    fake.cancel_response = (200, {})
    assert "Booking cancelled" in post(rep, url + "/cancel", url, agree="1").get_data(as_text=True)
    assert fake.calls[-1] == ("/v2/ltl/shipments/cancel", {"id": 777})


def test_changing_the_sku_data_after_rates_marks_them_stale_and_blocks_choosing(rep, fake):
    url = decided(rep)
    rates(rep, url)
    add_sku(rep, "CAN24", weight_lb="30")
    text = page(rep, url)
    assert "changed after these rates were pulled" in text
    calls = len(fake.calls)
    out = post(rep, url + "/select", url, carrier="Carrier A").get_data(as_text=True)
    assert "pallets changed" in out and len(fake.calls) == calls


def test_a_new_stacking_choice_clears_old_rates(rep, fake):
    url = decided(rep, "safe")
    rates(rep, url)
    post(rep, url + "/stacking", url, plan="compact")
    assert "Our three picks" not in page(rep, url)


def test_no_key_means_no_rates_and_a_plain_message(make_app):
    app = make_app(None)
    conn = connect(app.config["DATABASE"]); create_user(conn, "rep@example.com", "Rae", PASSWORD); conn.close()
    c = app.test_client(); login(c)
    url = decided(c)
    assert "No Priority1 key" in page(c, url)
    assert "No Priority1 key" in rates(c, url).get_data(as_text=True)


def test_users_see_each_others_quotes_and_the_audit_trail(app, rep, fake):
    url = decided(rep)
    rates(rep, url)
    boss = app.test_client(); login(boss, "boss@example.com")
    text = page(boss, url)
    assert "Started by Rae Rep" in text and "stacking choice" in text and "rates" in text
    assert "SO12345" in page(boss, "/")


def test_a_missing_quote_is_a_404(rep):
    assert rep.get("/quotes/999").status_code == 404


# --- pricing helpers ----------------------------------------------------------


def test_the_displayed_markup_tiers_agree_with_the_real_ones():
    for cost in (0, 149.99, 150, 249.99, 250, 399.99, 400, 799.99, 800, 1500, 1500.01, 9000):
        assert pricing.markup_tier(cost)["markup"] == markup_for(cost)
    assert pricing.markup_tier(399.0) == {"markup": 112, "next_markup": 152.0, "room": 1.0}
    assert pricing.markup_tier(1500.01)["next_markup"] is None


def test_delivery_date_prefers_the_carrier_and_skips_weekends():
    assert pricing.delivery_day({"delivery_date": "2026-11-12T00:00:00"}, date(2026, 11, 6)) == (date(2026, 11, 12), False)
    assert pricing.delivery_day({"delivery_date": "11/12/2026"}, date(2026, 11, 6)) == (date(2026, 11, 12), False)
    friday = date(2026, 11, 6)
    assert pricing.delivery_day({"transit_days": 2}, friday) == (date(2026, 11, 10), True)
    assert pricing.delivery_day({}, friday) == (None, True)


def test_the_offer_id_used_for_booking_is_from_the_latest_clean_reading():
    bodies = iter([
        {"rateQuotes": [{**offer("A", 300.0, 5, 22), "deliveryDate": "2026-12-01T00:00:00",
                         "serviceLevelDescription": "Guaranteed"}]},
    ])

    class C:
        def rates(self, request):
            return 200, next(bodies)

    first = {"cost": 300.0, "throttled": [], "offer_id": 21, "transit_days": 2,
             "delivery_date": "2026-11-10T00:00:00", "service_level": "Standard"}
    out = pricing.confirm_selected(C(), {}, "A", first, (0.0,))
    assert out["status"] == "confirmed" and out["offer_id"] == 22 and out["customer_price"] == 412.0
    assert out["transit_days"] == 5 and out["delivery_date"] == "2026-12-01T00:00:00"
    assert out["service_level"] == "Guaranteed"
    assert "offer" not in out


def test_a_network_error_during_the_price_check_is_not_a_price():
    class C:
        def rates(self, request):
            raise RuntimeError("could not reach")

    out = pricing.confirm_selected(C(), {}, "A", {"cost": 300.0, "throttled": [], "offer_id": 1}, (0.0,))
    assert out["status"] != "confirmed" and out["offer_id"] is None


def test_settings_never_print_secrets_and_the_default_client_needs_a_key():
    s = load_settings(env={"P1_API_KEY": "sekret", "WBS_SECRET_KEY": "alsosekret"})
    assert "sekret" not in repr(s) and default_client_factory(load_settings(env={})) is None
    assert default_client_factory(s).sandbox is True  # the default host is the sandbox, never production
    assert "sekret" not in repr(default_client_factory(s))
    assert load_settings(env={"WBS_CONFIRM_DELAYS": "5,10"}).confirm_delays == (5.0, 10.0)
    with pytest.raises(ValueError):
        load_settings(env={"WBS_CONFIRM_DELAYS": "-1"})


def test_a_carrier_with_two_services_is_ranked_on_its_lowest_price_and_says_so(rep, fake):
    fake.rate_bodies = [{"rateQuotes": [offer("Carrier A", 500.0, 2, 31), offer("Carrier A", 380.0, 5, 32),
                                        offer("Carrier B", 450.0, 3, 33)]}]
    url = decided(rep)
    text = rates(rep, url).get_data(as_text=True)
    assert "only the lowest price is ranked" in text and "$492.00" in text and "$580.00" not in text


# --- customers, search, edit lock, WBS truck ----------------------------------


def _input_value(html, field_id):
    tag = re.search(rf'<input[^>]*id="{field_id}"[^>]*>', html)
    assert tag, field_id
    found = re.search(r'value="([^"]*)"', tag.group(0))
    return found.group(1) if found else ""


def test_a_rejected_customer_save_rolls_the_address_back(rep, monkeypatch):
    url = new_quote(rep, customer="Cave Ridge")
    profile = dict(
        customer_name="Cave Ridge", company="Cave Ridge Brewing", contact_name="Pat", phone="5550100",
        email="pat@example.com", line1="1 Vine Rd", line2="", city="Richmond", state="VA", zip="23219",
    )
    assert "Saved Cave Ridge" in post(rep, url + "/customer", url, **profile).get_data(as_text=True)
    from web import quotes as quote_routes

    real = quote_routes.update_if_current

    def lose(db, quote, **kwargs):
        db.execute(
            "UPDATE quotes SET status = 'booked', version = version + 1 WHERE id = ?",
            (quote["id"],),
        )
        return real(db, quote, **kwargs)

    monkeypatch.setattr(quote_routes, "update_if_current", lose)
    moved = post(
        rep, url + "/customer", url, **{**profile, "line1": "9 Dock St", "city": "New York", "state": "NY", "zip": "10001"},
    ).get_data(as_text=True)
    assert "changed while that was running" in moved
    conn = connect(rep.application.config["DATABASE"])
    row = conn.execute("SELECT * FROM customers WHERE name = ?", ("Cave Ridge",)).fetchone()
    saved = conn.execute("SELECT dest_zip, status FROM quotes WHERE id = ?", (qid(url),)).fetchone()
    conn.close()
    assert row["line1"] == "1 Vine Rd" and row["city"] == "Richmond" and row["state"] == "VA"
    assert row["zip"] == "23219"
    assert saved["dest_zip"] == "23219" and saved["status"] != "booked"


def test_booking_reuses_a_saved_address_only_for_the_same_zip(rep, fake, make_app, tmp_path):
    url = decided(rep, customer="Cave Ridge", zip_code="23219", number="SO11111", lines="CAN24 1")
    saved = post(
        rep, url + "/customer", url, customer_name="Cave Ridge", company="Cave Ridge Brewing",
        contact_name="Pat", phone="5550100", email="", line1="1 Vine Rd", line2="Dock 2",
        city="Richmond", state="VA", zip="23219",
    ).get_data(as_text=True)
    assert "Saved Cave Ridge" in saved
    rates(rep, url)
    post(rep, url + "/select", url, carrier="Carrier A")
    same = page(rep, url)
    assert _input_value(same, "line1") == "1 Vine Rd"
    assert _input_value(same, "city") == "Richmond"
    assert _input_value(same, "state") == "VA"
    assert "Update order lines" in same

    other = decided(rep, customer="Cave Ridge", zip_code="10001", number="SO22222", lines="CAN24 1")
    rates(rep, other)
    post(rep, other + "/select", other, carrier="Carrier A")
    mismatched = page(rep, other)
    assert _input_value(mismatched, "line1") == ""
    assert _input_value(mismatched, "line2") == ""
    assert _input_value(mismatched, "city") == ""
    assert _input_value(mismatched, "state") == ""
    assert _input_value(mismatched, "cust_line1") == "1 Vine Rd"
    assert 'value="10001" readonly' in mismatched
    assert "Update order lines" in mismatched

    from palletquote.quoting.fleet import default_fleet

    fleet = default_fleet()
    path = tmp_path / "address_wbs.json"
    path.write_text(json.dumps({
        "origin": "VA",
        "initial_pallet_fee": 40,
        "per_mile_rate": 2,
        "extra_pallet_fee": 15,
        "fuel_surcharge_percent": 7,
        "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
        "fit_tables": {truck.name: [[1, 0]] for truck in fleet},
    }))
    app = make_app(fake, wbs_rates_file=str(path), database_path=str(tmp_path / "address_wbs.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    stored = new_quote(client, customer="Cave Ridge", zip_code="10001", number="SO33333", lines="CAN24 1")
    post(
        client, stored + "/customer", stored, customer_name="Cave Ridge", company="", contact_name="",
        phone="", email="", line1="1 Vine Rd", line2="", city="Richmond", state="VA", zip="10001",
    )
    wbs_url = decided(client, plan="compact", customer="Cave Ridge", zip_code="23219", number="SO44444", lines="CAN24 54")
    add_sku(client, "CAN24", cold_chain="dry")
    post(client, wbs_url + "/wbs", wbs_url)
    form = page(client, wbs_url)
    assert "Book WBS Truck" in form
    assert _input_value(form, "line1") == ""
    assert _input_value(form, "city") == ""
    assert _input_value(form, "state") == ""
    assert 'value="23219" readonly' in form
    assert "Update order lines" in form


def test_a_customer_profile_saves_the_address_and_liftgate_for_the_next_quote(rep):
    url = new_quote(rep, customer="Cave Ridge")
    saved = post(
        rep, url + "/customer", url, customer_name="Cave Ridge", company="Cave Ridge Brewing",
        contact_name="Pat", phone="5550100", email="pat@example.com", line1="1 Vine Rd", line2="",
        city="Richmond", state="VA", zip="23220", accessorial=["LGDEL"],
    ).get_data(as_text=True)
    assert "Saved Cave Ridge" in saved
    conn = connect(rep.application.config["DATABASE"])
    row = conn.execute("SELECT * FROM customers WHERE name = ?", ("Cave Ridge",)).fetchone()
    count = conn.execute("SELECT COUNT(*) FROM customers WHERE name = ?", ("Cave Ridge",)).fetchone()[0]
    conn.close()
    assert count == 1
    assert row["line1"] == "1 Vine Rd" and row["city"] == "Richmond" and row["state"] == "VA"
    assert row["zip"] == "23220" and json.loads(row["accessorials_json"]) == ["LGDEL"]
    nxt = new_quote(rep, number="SO99999", zip_code="", customer="cave ridge", lines="CAN24 1")
    text = page(rep, nxt)
    assert "23220" in text and "1 Vine Rd" in text
    assert 'value="LGDEL"' in text and "checked" in text


def test_search_finds_a_past_quote_and_a_booking(rep, fake):
    url = confirmed(rep, fake)
    book(rep, url, expect_cents=expected_cents(rep, url))
    new_quote(rep, number="WBS55555", zip_code="10001", customer="Other Tavern", lines="CAN24 1")
    by_bol = page(rep, "/?q=BOL1")
    assert ">SO12345</a>" in by_bol and ">WBS55555</a>" not in by_bol and "Booked" in by_bol
    by_customer = page(rep, "/?q=other tavern")
    assert ">WBS55555</a>" in by_customer and ">SO12345</a>" not in by_customer
    by_order = page(rep, "/?q=SO12345")
    assert ">SO12345</a>" in by_order and ">WBS55555</a>" not in by_order and "Acme Cellars" in by_order
    assert "No quotes or bookings match" in page(rep, "/?q=NO-SUCH-QUOTE")


def test_skus_and_stacking_stay_editable_until_the_quote_is_booked(rep, fake):
    url = decided(rep, "safe")
    rates(rep, url)
    post(rep, url + "/stacking", url, plan="compact")
    assert quote_row(rep.application, qid(url))["plan_choice"] == "compact"
    assert "Our three picks" not in page(rep, url)
    changed = post(rep, url + "/lines", url, lines="CAN24 4\nGRAIN 2").get_data(as_text=True)
    assert "Order lines updated" in changed and "Update order lines" in changed and ">4<" in changed
    if "Stacking needs your decision" in page(rep, url):
        post(rep, url + "/stacking", url, plan="safe")
    rates(rep, url, "LGDEL")
    post(rep, url + "/select", url, carrier="Carrier A")
    book(rep, url, expect_cents=expected_cents(rep, url))
    locked = post(rep, url + "/lines", url, lines="CAN24 1").get_data(as_text=True)
    assert "can no longer change" in locked
    assert "Update order lines" not in locked
    stored = json.loads(quote_row(rep.application, qid(url))["lines_json"])
    assert stored == [["CAN24", 4], ["GRAIN", 2]]
    choice = quote_row(rep.application, qid(url))["plan_choice"]
    again = post(rep, url + "/stacking", url, plan="safe").get_data(as_text=True)
    assert "can no longer change" in again
    assert quote_row(rep.application, qid(url))["plan_choice"] == choice


def test_a_wbs_quote_comes_from_the_calculator(make_app, tmp_path):
    from web.db import get_db
    from web.quotes import make_bundle, resolved_plan
    from palletquote.quoting.wbs_truck import DeliveryZone, WbsRateConfig, wbs_truck_quote

    rates_path = tmp_path / "wbs_rates.json"
    rates_path.write_text(json.dumps({
        "origin": "VA",
        "initial_pallet_fee": 40,
        "per_mile_rate": 2,
        "extra_pallet_fee": 15,
        "fuel_surcharge_percent": 7,
        "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
    }))
    config = WbsRateConfig(
        initial_pallet_fee=40, per_mile_rate=2, extra_pallet_fee=15, fuel_surcharge_percent=7,
        zones=(DeliveryZone("23219", "VA", 12.5),),
    )
    fake = FakeP1()
    app = make_app(fake, wbs_rates_file=str(rates_path), database_path=str(tmp_path / "wbs.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    url = decided(client)
    with app.test_request_context():
        db = get_db()
        quote = db.execute("SELECT * FROM quotes").fetchone()
        bundle, _missing = make_bundle(db, quote)
        plan = resolved_plan(bundle, quote["plan_choice"])
    expected = wbs_truck_quote(plan, "VA", "23219", config)
    assert expected is not None and expected.markup is None and expected.carrier == "WBS Truck"
    text = page(client, url)
    assert "WBS Delivery available" in text
    assert f"${expected.price:,.2f}" in text
    assert f"${expected.initial_pallet_fee:,.2f}" in text
    assert fake.calls == []
    chosen = post(client, url + "/wbs", url).get_data(as_text=True)
    assert "no Priority1 re-quote" in chosen and f"${expected.price:,.2f}" in chosen
    cents = str(round(json.loads(quote_row(app, qid(url))["selected_json"])["customer_price"] * 100))
    booked = book(client, url, expect_cents=cents).get_data(as_text=True)
    assert "Booked on the WBS truck (905)." in booked and "Nothing was sent to Priority1" in booked
    assert quote_row(app, qid(url))["status"] == "booked"
    assert fake.calls == []
    outside = new_quote(client, number="SO88888", zip_code="98101", customer="Far Away", lines="CAN24 1")
    # 98101 is not in the rate file, so the calculator returns no price.
    stocked_url = outside
    post(client, stocked_url + "/stacking", stocked_url, plan="safe")
    missed = page(client, stocked_url)
    assert "outside the WBS delivery area" in missed
    assert f"${expected.price:,.2f}" not in missed


def test_wbs_booking_waits_for_a_truck_that_can_carry_the_load(make_app, tmp_path, fake):
    from palletquote.quoting.fleet import default_fleet
    from web.db import get_db
    from web.quotes import make_bundle, quote_lines, resolved_plan
    from web.wbs import truck_decision

    fleet = default_fleet()
    fit = {truck.name: [[1, 0], [25, 0]] for truck in fleet}
    weight_cap = max(truck.max_weight_lb for truck in fleet if truck.available)
    pallet_cap = max(truck.max_standard or 0 for truck in fleet if truck.available)
    rates_path = tmp_path / "wbs_rates.json"
    rates_path.write_text(json.dumps({
        "origin": "VA",
        "initial_pallet_fee": 40,
        "per_mile_rate": 2,
        "extra_pallet_fee": 15,
        "fuel_surcharge_percent": 7,
        "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
        "fit_tables": fit,
    }))
    app = make_app(fake, wbs_rates_file=str(rates_path), database_path=str(tmp_path / "fleet.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)

    def decision_for(url):
        with app.test_request_context():
            db = get_db()
            quote = db.execute("SELECT * FROM quotes WHERE id = ?", (qid(url),)).fetchone()
            order, _missing = quote_lines(db, quote)
            bundle, _missing_skus = make_bundle(db, quote)
            plan = resolved_plan(bundle, quote["plan_choice"])
            return truck_decision(app.config["WBS"], plan, quote["dest_zip"], order), plan

    def choose(url):
        post(client, url + "/wbs", url)
        return str(round(json.loads(quote_row(app, qid(url))["selected_json"])["customer_price"] * 100))

    unknown = decided(client, plan="compact", lines="CAN24 54", number="SO10001")
    assert "WBS Delivery available" in page(client, unknown)
    cents = choose(unknown)
    unknown_decision, _plan = decision_for(unknown)
    ready = page(client, unknown)
    assert unknown_decision.placed is True and unknown_decision.truck == "905"
    assert "cold-chain flag" not in ready
    assert f"Assigned to {unknown_decision.truck}." in ready and "Book WBS Truck" in ready
    booked = book(client, unknown, expect_cents=cents).get_data(as_text=True)
    assert f"Booked on the WBS truck ({unknown_decision.truck})" in booked
    assert "Nothing was sent to Priority1" in booked
    saved = json.loads(quote_row(app, qid(unknown))["booking_json"])
    assert saved["truck"] == unknown_decision.truck and saved["local"] is True
    assert fake.calls == []
    cancelled = post(client, unknown + "/cancel", unknown, agree="1").get_data(as_text=True)
    assert "WBS truck booking cancelled" in cancelled and fake.calls == []

    add_sku(client, "CAN24", cold_chain="refrigerated")
    cold_url = decided(client, plan="compact", lines="CAN24 54", number="SO10002")
    add_sku(client, "CAN24", cold_chain="refrigerated")
    cold_cents = choose(cold_url)
    cold_decision, _plan = decision_for(cold_url)
    assert cold_decision.placed is True and cold_decision.truck == "Reefer"
    cold_booked = book(client, cold_url, expect_cents=cold_cents).get_data(as_text=True)
    assert f"Booked on the WBS truck ({cold_decision.truck})" in cold_booked
    assert fake.calls == []

    add_sku(client, "HEAVY", weight_lb="45000", cases_per_pallet="1", cases_per_layer="1",
            length_in="16", width_in="12", height_in="8", cold_chain="dry")
    heavy_url = decided(client, plan="compact", lines="HEAVY 1", number="SO10003")
    assert "WBS Delivery available" in page(client, heavy_url)
    heavy_cents = choose(heavy_url)
    heavy_decision, heavy_plan = decision_for(heavy_url)
    assert heavy_plan.pallets[0].weight_lb > weight_cap
    assert heavy_decision.placed is False
    heavy = book(client, heavy_url, expect_cents=heavy_cents).get_data(as_text=True)
    assert "no available truck fits" in heavy.lower() and "WBS Delivery available" in heavy
    assert "Book WBS Truck" not in heavy
    assert quote_row(app, qid(heavy_url))["status"] == "confirmed"

    wide_url = decided(client, plan="compact", lines="CAN24 1350", number="SO10004")
    add_sku(client, "CAN24", cold_chain="dry")
    assert "WBS Delivery available" in page(client, wide_url)
    wide_cents = choose(wide_url)
    wide_decision, wide_plan = decision_for(wide_url)
    assert len(wide_plan.pallets) > pallet_cap
    assert wide_decision.placed is False
    wide = book(client, wide_url, expect_cents=wide_cents).get_data(as_text=True)
    assert "no available truck fits" in wide.lower() and "WBS Delivery available" in wide
    assert quote_row(app, qid(wide_url))["status"] == "confirmed"
    assert fake.calls == []


def test_a_zero_quantity_line_does_not_choose_the_truck(make_app, tmp_path, fake):
    from palletquote.models import OrderLine, Sku
    from palletquote.packing.plans import build_plans
    from web.wbs import WbsSetup, cold_chain_of, truck_decision

    dry = Sku(
        sku="CAN24", name="Refrigerated wine", length_in=16, width_in=12, height_in=8, weight_lb=24,
        cases_per_pallet=4, cases_per_layer=2, cold_chain=False,
    )
    unused = Sku(
        sku="JUICE", name="Reefer grapes", length_in=16, width_in=12, height_in=8, weight_lb=24,
        cases_per_pallet=4, cases_per_layer=2, cold_chain=None,
    )
    cold = Sku(
        sku="COLD", name="Dry grain", length_in=16, width_in=12, height_in=8, weight_lb=24,
        cases_per_pallet=4, cases_per_layer=2, cold_chain=True,
    )
    plan = build_plans([OrderLine(dry, 4)]).compact
    setup = WbsSetup(found=True, fit_tables={"905": [(1, 0)], "Reefer": [(1, 0)]})
    assert cold_chain_of([OrderLine(dry, 4), OrderLine(unused, 0)]) is False
    assert truck_decision(setup, plan, "23219", [OrderLine(dry, 4), OrderLine(unused, 0)]).truck == "905"
    assert cold_chain_of([OrderLine(dry, 4), OrderLine(cold, 0)]) is False
    assert truck_decision(setup, plan, "23219", [OrderLine(dry, 4), OrderLine(cold, 0)]).truck == "905"
    assert cold_chain_of([OrderLine(unused, 4), OrderLine(dry, 0)]) is False
    held = truck_decision(setup, plan, "23219", [OrderLine(unused, 4)])
    assert held.placed is True and held.truck == "905"

    rates_path = tmp_path / "wbs_rates.json"
    rates_path.write_text(json.dumps({
        "origin": "VA",
        "initial_pallet_fee": 40,
        "per_mile_rate": 2,
        "extra_pallet_fee": 15,
        "fuel_surcharge_percent": 7,
        "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
        "fit_tables": {"905": [[1, 0]], "Reefer": [[1, 0]]},
    }))
    app = make_app(fake, wbs_rates_file=str(rates_path), database_path=str(tmp_path / "unused.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    add_sku(client, "UNUSED", name="Reefer grapes")
    url = decided(client, plan="compact", lines="CAN24 54\nUNUSED 0")
    add_sku(client, "CAN24", cold_chain="dry")
    shown = page(client, url)
    assert "Assigned to 905." in shown
    assert "Assigned to Reefer." not in shown
    post(client, url + "/wbs", url)
    booked = book(client, url, expect_cents=expected_cents(client, url)).get_data(as_text=True)
    assert "Booked on the WBS truck (905)." in booked
    assert json.loads(quote_row(app, qid(url))["booking_json"])["truck"] == "905"

    add_sku(client, "UNUSED", name="Reefer grapes", cold_chain="refrigerated")
    again = decided(client, plan="compact", number="SO54321", lines="CAN24 54\nUNUSED 0")
    add_sku(client, "CAN24", cold_chain="dry")
    add_sku(client, "UNUSED", name="Reefer grapes", cold_chain="refrigerated")
    shown = page(client, again)
    assert "Assigned to 905." in shown
    assert "Assigned to Reefer." not in shown
    post(client, again + "/wbs", again)
    booked = book(client, again, expect_cents=expected_cents(client, again)).get_data(as_text=True)
    assert "Booked on the WBS truck (905)." in booked
    assert json.loads(quote_row(app, qid(again))["booking_json"])["truck"] == "905"
    assert fake.calls == []


def test_piggyback_booking_checks_the_selected_route(make_app, tmp_path, fake):
    from web.wbs import price_plan
    from web.db import get_db
    from web.quotes import make_bundle, quote_lines, resolved_plan

    route_day = (date.today() + timedelta(days=5)).isoformat()
    window_end = (date.today() + timedelta(days=40)).isoformat()

    def fleet_app(fit, name):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({
            "origin": "VA",
            "initial_pallet_fee": 40,
            "per_mile_rate": 2,
            "extra_pallet_fee": 15,
            "fuel_surcharge_percent": 7,
            "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
            "fit_tables": fit,
            "piggyback": {
                "radius_miles": 30, "window_start": "2026-11-01", "window_end": window_end,
                "discount_percent": 10,
            },
            "routes": [{
                "date": route_day, "truck": "Semi", "origin": "VA", "booked": True,
                "stops": [{
                    "distance_miles": 10, "zip": "23219",
                    "standard_pallets": 2, "can_pallets": 0, "weight_lb": 2000,
                }],
            }],
        }))
        app = make_app(fake, wbs_rates_file=str(path), database_path=str(tmp_path / f"{name}.sqlite3"))
        conn = connect(app.config["DATABASE"])
        create_user(conn, "rep@example.com", "Rae", PASSWORD)
        conn.close()
        client = app.test_client()
        login(client)
        return app, client

    def ready(client, number):
        url = decided(client, plan="compact", number=number, lines="CAN24 54")
        add_sku(client, "CAN24", cold_chain="dry")
        return url

    def selected_price(app, url):
        with app.app_context():
            row = get_db().execute("SELECT selected_json FROM quotes WHERE id = ?", (qid(url),)).fetchone()
        return json.loads(row["selected_json"])

    def offer_for(app, url):
        with app.test_request_context():
            db = get_db()
            quote = db.execute("SELECT * FROM quotes WHERE id = ?", (qid(url),)).fetchone()
            order, _missing = quote_lines(db, quote)
            bundle, _missing_skus = make_bundle(db, quote)
            plan = resolved_plan(bundle, quote["plan_choice"])
            view = price_plan(app.config["WBS"], plan, quote["dest_zip"], order)
        return view

    app, client = fleet_app(
        {"905": [[1, 0]], "Reefer": [[1, 0]], "Semi": [[3, 0]]}, "split",
    )
    base_url = ready(client, "SO11111")
    base_page = page(client, base_url)
    assert "Assigned to 905." in base_page and f"Piggyback on Semi {route_day}" in base_page
    post(client, base_url + "/wbs", base_url)
    base_saved = selected_price(app, base_url)
    assert base_saved["wbs"]["piggyback"] is None
    booked = book(client, base_url, expect_cents=expected_cents(client, base_url)).get_data(as_text=True)
    assert "Booked on the WBS truck (905)." in booked
    base_booking = json.loads(quote_row(app, qid(base_url))["booking_json"])
    assert base_booking["truck"] == "905"
    assert base_booking["quoted_customer_price"] == base_saved["customer_price"]

    piggy_url = ready(client, "SO22222")
    view = offer_for(app, piggy_url)
    assert view.truck_text.startswith("Assigned to 905.")
    assert len(view.piggyback) == 1 and view.piggyback[0].truck == "Semi"
    assert view.piggyback[0].discounted_price != view.quote.price
    post(client, piggy_url + "/wbs", piggy_url, piggyback="0")
    chosen = page(client, piggy_url)
    assert "This goes on Semi." in chosen
    saved = selected_price(app, piggy_url)
    assert saved["wbs"]["piggyback"] == {
        "truck": "Semi", "route_date": route_day, "origin": "VA",
    }
    assert saved["customer_price"] == view.piggyback[0].discounted_price
    assert saved["customer_price"] != view.quote.price
    booked = book(client, piggy_url, expect_cents=expected_cents(client, piggy_url)).get_data(as_text=True)
    assert "Booked on the WBS truck (Semi)." in booked
    assert "Booked on the WBS truck (905)." not in booked
    booking = json.loads(quote_row(app, qid(piggy_url))["booking_json"])
    assert booking["truck"] == "Semi"
    assert booking["quoted_customer_price"] == saved["customer_price"]

    stale_url = ready(client, "SO33333")
    post(client, stale_url + "/wbs", stale_url, piggyback="0")
    add_sku(client, "CAN24", cold_chain="refrigerated")
    refused = book(
        client, stale_url, expect_cents=str(round(selected_price(app, stale_url)["customer_price"] * 100)),
    ).get_data(as_text=True)
    assert "No other truck was substituted." in refused
    assert "Booked on the WBS truck" not in refused
    assert quote_row(app, qid(stale_url))["status"] == "confirmed"
    assert quote_row(app, qid(stale_url))["booking_json"] is None

    app, client = fleet_app({"Semi": [[3, 0]]}, "combined")
    alone_url = ready(client, "SO44444")
    alone = page(client, alone_url)
    assert "Assigned to" not in alone
    view = offer_for(app, alone_url)
    assert view.truck_ready is False
    assert len(view.piggyback) == 1 and view.piggyback[0].truck == "Semi"
    post(client, alone_url + "/wbs", alone_url, piggyback="0")
    chosen = page(client, alone_url)
    assert "This goes on Semi." in chosen
    assert "Book WBS Truck" in chosen
    booked = book(client, alone_url, expect_cents=expected_cents(client, alone_url)).get_data(as_text=True)
    assert "Booked on the WBS truck (Semi)." in booked
    booking = json.loads(quote_row(app, qid(alone_url))["booking_json"])
    assert booking["truck"] == "Semi"
    assert booking["quoted_customer_price"] == view.piggyback[0].discounted_price

    plain_url = ready(client, "SO55555")
    post(client, plain_url + "/wbs", plain_url)
    blocked = page(client, plain_url)
    assert "cannot be booked on a WBS truck yet" in blocked
    assert "Book WBS Truck" not in blocked
    refused = book(
        client, plain_url, expect_cents=str(round(selected_price(app, plain_url)["customer_price"] * 100)),
    ).get_data(as_text=True)
    assert "cannot be booked" in refused and "Nothing was sent to Priority1" not in refused
    assert quote_row(app, qid(plain_url))["status"] == "confirmed"
    assert fake.calls == []


def test_booking_refuses_a_piggyback_route_dated_before_today(make_app, tmp_path, fake, monkeypatch):
    import palletquote.quoting.piggyback as piggyback

    route_day = date.today() + timedelta(days=4)
    path = tmp_path / "past_route.json"
    path.write_text(json.dumps({
        "origin": "VA",
        "initial_pallet_fee": 40,
        "per_mile_rate": 2,
        "extra_pallet_fee": 15,
        "fuel_surcharge_percent": 7,
        "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
        "fit_tables": {"905": [[1, 0]], "Reefer": [[1, 0]], "Semi": [[3, 0]]},
        "piggyback": {
            "radius_miles": 30,
            "window_start": date.today().isoformat(),
            "window_end": (route_day + timedelta(days=10)).isoformat(),
            "discount_percent": 10,
        },
        "routes": [{
            "date": route_day.isoformat(), "truck": "Semi", "origin": "VA", "booked": True,
            "stops": [{
                "distance_miles": 10, "zip": "23219",
                "standard_pallets": 2, "can_pallets": 0, "weight_lb": 2000,
            }],
        }],
    }))
    app = make_app(fake, wbs_rates_file=str(path), database_path=str(tmp_path / "past_route.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    url = decided(client, plan="compact", number="SO66666", lines="CAN24 54")
    add_sku(client, "CAN24", cold_chain="dry")
    shown = page(client, url)
    assert f"Piggyback on Semi {route_day.isoformat()}" in shown
    post(client, url + "/wbs", url, piggyback="0")
    cents = expected_cents(client, url)

    class _After(date):
        @classmethod
        def today(cls):
            return route_day + timedelta(days=1)

    monkeypatch.setattr(piggyback, "date", _After)
    refused = book(client, url, expect_cents=cents).get_data(as_text=True)
    assert "cannot take this load anymore" in refused
    assert "No other truck was substituted." in refused
    assert "Booked on the WBS truck" not in refused
    assert quote_row(app, qid(url))["status"] == "confirmed"
    assert fake.calls == []


def _wbs_app(make_app, tmp_path, fake, *, piggyback=False):
    rates = {
        "origin": "VA",
        "initial_pallet_fee": 40,
        "per_mile_rate": 2,
        "extra_pallet_fee": 15,
        "fuel_surcharge_percent": 7,
        "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
    }
    if piggyback:
        route_day = (date.today() + timedelta(days=3)).isoformat()
        rates["fit_tables"] = {"905": [[1, 0]], "Reefer": [[1, 0]]}
        rates["piggyback"] = {
            "radius_miles": 30,
            "window_start": date.today().isoformat(),
            "window_end": (date.today() + timedelta(days=10)).isoformat(),
            "discount_percent": 10,
        }
        rates["routes"] = [
            {"date": route_day, "truck": "905", "origin": "VA", "booked": True,
             "stops": [{"distance_miles": 10, "zip": "23219", "standard_pallets": 0, "can_pallets": 0, "weight_lb": 0}]},
            {"date": route_day, "truck": "Reefer", "origin": "VA", "booked": True,
             "stops": [{"distance_miles": 12, "zip": "23219", "standard_pallets": 0, "can_pallets": 0, "weight_lb": 0}]},
        ]
    path = tmp_path / "wbs_rates.json"
    path.write_text(json.dumps(rates))
    app = make_app(fake, wbs_rates_file=str(path), database_path=str(tmp_path / "app.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    return app, client


def test_booking_saves_the_booked_zip_with_the_address(rep, fake):
    new_quote(rep, number="SO11111", customer="Cave Ridge", zip_code="23219", lines="CAN24 1")
    url = decided(rep, number="SO22222", zip_code="10001", customer="Cave Ridge", lines="CAN24 4\nGRAIN 2")
    rates(rep, url)
    post(rep, url + "/select", url, carrier="Carrier A")
    booked = book(
        rep, url, expect_cents=expected_cents(rep, url), line1="9 Dock St", city="New York", state="NY",
    ).get_data(as_text=True)
    assert "Booked with Carrier A" in booked
    conn = connect(rep.application.config["DATABASE"])
    row = conn.execute("SELECT * FROM customers WHERE name = ?", ("Cave Ridge",)).fetchone()
    conn.close()
    assert row["line1"] == "9 Dock St" and row["city"] == "New York" and row["state"] == "NY"
    assert row["zip"] == "10001"
    nxt = new_quote(rep, number="SO33333", zip_code="", customer="Cave Ridge", lines="CAN24 1")
    text = page(rep, nxt)
    assert ">10001<" in text and "9 Dock St" in text


def test_choosing_wbs_drops_carrier_rates_when_the_pallets_changed(make_app, tmp_path, fake):
    app, client = _wbs_app(make_app, tmp_path, fake)
    url = decided(client)
    rates(client, url)
    same = post(client, url + "/wbs", url).get_data(as_text=True)
    assert "Our three picks" in same
    assert quote_row(app, qid(url))["rates_json"]
    calls = len(fake.paths())
    add_sku(client, "CAN24", weight_lb="30")
    changed = post(client, url + "/wbs", url).get_data(as_text=True)
    assert "no Priority1 re-quote" in changed
    row = quote_row(app, qid(url))
    assert row["rates_json"] is None
    assert "Our three picks" not in changed
    refused = post(client, url + "/select", url, carrier="Carrier A").get_data(as_text=True)
    assert "Get rates before choosing a carrier" in refused
    assert len(fake.paths()) == calls


def test_wbs_truck_and_piggyback_follow_the_sku_cold_chain_flag(make_app, tmp_path, fake):
    from dataclasses import replace

    from palletquote.models import OrderLine, Sku
    from palletquote.packing.plans import build_plans
    from web.wbs import cold_chain_of, load_wbs, price_plan

    app, client = _wbs_app(make_app, tmp_path, fake, piggyback=True)
    url = decided(client, lines="CAN24 54")
    dry = page(client, url)
    assert "cold-chain flag" not in dry
    assert "Assigned to 905." in dry
    assert "Piggyback on 905" in dry

    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE skus SET cold_chain = 0")
    conn.commit()
    still_dry = page(client, url)
    assert "Assigned to 905." in still_dry
    assert "Piggyback on 905" in still_dry

    conn.execute("UPDATE skus SET cold_chain = 1")
    conn.commit()
    cold = page(client, url)
    assert "Assigned to Reefer." in cold
    assert "Piggyback on Reefer" in cold
    assert "Piggyback on 905" not in cold
    conn.close()

    setup = load_wbs(app.config["SETTINGS"].wbs_rates_file)
    wine = Sku(
        sku="WINE-1", name="Red wine", length_in=16, width_in=12, height_in=8, weight_lb=24,
        cases_per_pallet=4, cases_per_layer=2, cold_chain=None,
    )
    line = OrderLine(wine, 4)
    plan = build_plans([line]).compact
    named = price_plan(setup, plan, "23219", [line])
    assert cold_chain_of([line]) is False
    assert named.truck_text.startswith("Assigned to")
    assert "cold-chain flag" not in named.truck_text
    assert named.piggyback
    flagged = price_plan(setup, plan, "23219", [OrderLine(replace(wine, cold_chain=False), 4)])
    assert flagged.truck_text.startswith("Assigned to")
    assert flagged.piggyback
    chosen = price_plan(setup, plan, "23219", [line], reefer=True)
    assert chosen.truck_text.startswith("Assigned to Reefer")
    assert [offer.truck for offer in chosen.piggyback] == ["Reefer"]


def test_the_quote_reefer_choice_overrides_a_dry_sku(make_app, tmp_path, fake):
    app, client = _wbs_app(make_app, tmp_path, fake, piggyback=True)
    url = decided(client, lines="CAN24 54")
    assert "Assigned to 905." in page(client, url)
    chosen = post(client, url + "/reefer", url, reefer="1")
    assert "This shipment needs a reefer." in chosen.get_data(as_text=True)
    cold = page(client, url)
    assert "Assigned to Reefer." in cold
    assert "Piggyback on Reefer" in cold
    assert "Piggyback on 905" not in cold
    cleared = post(client, url + "/reefer", url)
    assert "stays on a dry truck" in cleared.get_data(as_text=True)
    assert "Assigned to 905." in page(client, url)
    conn = connect(app.config["DATABASE"])
    assert conn.execute("SELECT reefer FROM quotes").fetchone()["reefer"] == 0
    conn.close()


def test_reefer_is_saved_on_the_sku_and_left_alone_by_a_sheet_without_the_column(rep):
    add_sku(rep, "WINE1", cold_chain="1")
    conn = connect(rep.application.config["DATABASE"])
    assert conn.execute("SELECT cold_chain FROM skus WHERE sku = 'WINE1'").fetchone()["cold_chain"] == 1
    conn.close()
    text = page(rep, "/skus")
    assert "Reefer" in text
    form = page(rep, "/skus/edit?sku=WINE1")
    assert 'value="refrigerated" selected' in form
    rows, errors, skipped = parse_csv(
        "sku,name,length_in,width_in,height_in,weight_lb,reefer\n"
        "WINE1,Red,16,12,8,24,0\nDRY1,Dry,16,12,8,24,\n"
    )
    assert errors == [] and skipped == []
    assert rows[0]["cold_chain"] == 0 and rows[1]["cold_chain"] == 0
    plain, errors, skipped = parse_csv(
        "sku,name,length_in,width_in,height_in,weight_lb\nWINE1,Red,16,12,8,24\n"
    )
    assert errors == [] and skipped == [] and "cold_chain" not in plain[0]


def test_a_saved_stop_distance_discounts_only_its_own_zip():
    from datetime import date

    from palletquote.models import OrderLine, Sku
    from palletquote.packing.plans import build_plans
    from palletquote.quoting.piggyback import ManualRoute, PiggybackConfig, RouteStop
    from palletquote.quoting.wbs_truck import DeliveryZone, WbsRateConfig
    from web.wbs import WbsSetup, price_plan

    sku = Sku(
        sku="CAN24", name="CAN24", length_in=16, width_in=12, height_in=8, weight_lb=24,
        cases_per_pallet=4, cases_per_layer=2, cold_chain=False,
    )
    line = OrderLine(sku, 4)
    plan = build_plans([line]).compact
    rates = WbsRateConfig(
        initial_pallet_fee=40, per_mile_rate=2, extra_pallet_fee=15, fuel_surcharge_percent=7,
        zones=(DeliveryZone("23219", "VA", 12.5), DeliveryZone("10001", "VA", 40)),
    )
    window = PiggybackConfig(
        radius_miles=25, window_start=date.today(), window_end=date.today() + timedelta(days=10),
        discount_percent=10,
    )
    fit = {"905": [(1, 0)]}
    elsewhere = RouteStop(distance_miles=10, zip="10001", standard_pallets=0, can_pallets=0, weight_lb=0)
    bare = RouteStop(zip="23219", standard_pallets=0, can_pallets=0, weight_lb=0)
    own = RouteStop(distance_miles=8, zip="23219-0001", standard_pallets=0, can_pallets=0, weight_lb=0)
    untied = RouteStop(distance_miles=5, standard_pallets=0, can_pallets=0, weight_lb=0)

    def priced(stops):
        route = ManualRoute(date=date.today(), truck="905", origin="VA", stops=tuple(stops), booked=True)
        setup = WbsSetup(
            found=True, origin="VA", rates=rates, fit_tables=fit, piggyback=window, routes=(route,),
        )
        return price_plan(setup, plan, "23219", [line])

    borrowed = priced((elsewhere, bare))
    assert borrowed.quote is not None and borrowed.piggyback == ()
    assert priced((untied,)).piggyback == ()
    matched = priced((elsewhere, own))
    assert len(matched.piggyback) == 1
    assert matched.piggyback[0].distance_miles == 8


def test_an_in_area_order_shows_the_wbs_price_beside_the_ltl_quote(make_app, tmp_path, fake):
    import json
    from pathlib import Path

    shipped = json.loads(Path("config/wbs_rates.json").read_text())
    path = tmp_path / "area.json"
    path.write_text(json.dumps({
        "origin": "Ashland",
        "initial_pallet_fee": shipped["initial_pallet_fee"],
        "per_mile_rate": shipped["per_mile_rate"],
        "extra_pallet_fee": shipped["extra_pallet_fee"],
        "fuel_surcharge_percent": shipped["fuel_surcharge_percent"],
        "delivery_radius_miles": shipped["delivery_radius_miles"],
        "zones": [{"zip": "23219", "origin": "Ashland", "miles": 100}],
    }))
    app = make_app(fake, wbs_rates_file=str(path), database_path=str(tmp_path / "area.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    url = decided(client, lines="CAN24 54")
    text = page(client, url)
    assert "WBS Delivery available" in text and "$280.58" in text and "Get rates" in text
    both = rates(client, url, "LGDEL").get_data(as_text=True)
    assert "$280.58" in both and "Cheapest" in both and "Carrier A" in both
    assert "WBS Delivery available" in both
    assert fake.paths() == ["/v2/ltl/quotes/rates"]


def test_a_pittsburgh_zip_stays_ltl_only(make_app, tmp_path, fake):
    path = tmp_path / "pittsburgh.json"
    path.write_text(json.dumps({
        "origin": "Ashland",
        "initial_pallet_fee": 150,
        "per_mile_rate": 0.65,
        "extra_pallet_fee": 35,
        "fuel_surcharge_percent": 0,
        "zones": [{"zip": "15222", "origin": "Pittsburgh/PA", "miles": 6}],
    }))
    app = make_app(fake, wbs_rates_file=str(path), database_path=str(tmp_path / "pgh.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    url = decided(client, zip_code="15222", number="SO15222", customer="Steel City", lines="CAN24 54")
    text = page(client, url)
    assert "outside the WBS delivery area" in text and "WBS Delivery available" not in text and "Get rates" in text
    quoted = rates(client, url).get_data(as_text=True)
    assert "Cheapest" in quoted and "Carrier A" in quoted and "WBS Delivery available" not in quoted


def test_a_fleet_region_prices_the_first_pallet_and_a_saved_zone_still_wins(make_app, tmp_path, fake):
    from dataclasses import replace

    from palletquote.models import Pallet, PalletPlan
    from palletquote.quoting.wbs_truck import DeliveryZone
    from web.wbs import load_wbs, price_plan

    setup = load_wbs("config/wbs_rates.json")
    pallet = Pallet(
        length_in=48, width_in=40, height_in=48, weight_lb=100,
        freight_class="100", handling_unit="pallet", items=(),
    )
    plan = PalletPlan("compact", (pallet,))
    two = PalletPlan("compact", (pallet, pallet))
    city = price_plan(setup, plan, "23219")
    assert city.quote is not None and city.quote.region == "Richmond City Local"
    assert city.quote.price == 97.88 and city.quote.distance_charge == 0 and city.quote.extra_pallet_fee == 0
    assert price_plan(setup, two, "23219").quote.price == 137.03
    assert price_plan(setup, plan, "23005").quote.price == 195.75
    assert price_plan(setup, plan, "22902").quote.region == "Central Virginia"
    assert price_plan(setup, plan, "20164").quote.price == 228.38
    assert price_plan(setup, plan, "23451").quote.region == "Hampton Roads"
    assert price_plan(setup, plan, "22801").quote.price == 261.0
    assert price_plan(setup, plan, "24011").quote.region == "Virginia Mountains"
    assert price_plan(setup, plan, "24201").quote.price == 293.63
    assert price_plan(setup, plan, "24273").quote.price == 358.88
    assert price_plan(setup, plan, "23336").quote.region == "Eastern Virginia"
    missed = price_plan(setup, plan, "10001")
    assert missed.quote is None and "not in a WBS fleet region" in missed.reason
    zoned = replace(setup, rates=replace(setup.rates, zones=(DeliveryZone("23219", "Ashland", 100),)))
    kept = price_plan(zoned, plan, "23219")
    assert kept.quote is not None and kept.quote.price == 280.58 and kept.quote.region == ""

    app = make_app(
        fake, wbs_rates_file="config/wbs_rates.json", database_path=str(tmp_path / "fleet.sqlite3"),
    )
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    text = page(client, decided(client))
    assert "Richmond City Local" in text and "$75.00" in text and "WBS Delivery available" in text
    other = page(client, decided(client, zip_code="10001", number="SO10001", customer="Other"))
    assert "not in a WBS fleet region" in other and "WBS Delivery available" not in other


def test_a_pdf_drop_fills_the_form_and_does_not_create_a_quote(rep):
    from io import BytesIO

    from synthetic_pdf import simple_order

    add_sku(rep, "CN23SV-16OZ", units_per_case="3112", cases_per_pallet="1", cases_per_layer="1",
            height_in="64", weight_lb="1800")
    pdf = simple_order(
        order="SO96947", company="Waygone Brewery", street="10610 Patterson Ave",
        city_line="Henrico VA 23238", lines=(("[CN23SV-16OZ] Cans", "1.000", "Case"),),
        extra=("[CN23-SLIP] Slip", "WBS Truck", "Fuel"),
    )
    response = rep.post("/quotes/pdf", data={
        "_csrf": token(rep), "order_number": "SO11111", "customer_name": "Typed Name",
        "dest_zip": "30301", "street": "1 Main", "lines": "OLD 2",
        "order_pdf": (BytesIO(pdf), "SO96947.pdf"),
    })
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'value="SO96947"' in page
    assert 'value="Waygone Brewery"' in page
    assert 'value="23238"' in page
    assert 'value="10610 Patterson Ave"' in page
    assert "CN23SV-16OZ 1" in page
    assert "No quotes yet" in page
    assert "Shipping left out" in page and "WBS Truck" in page
    textarea = page.split('id="lines"', 1)[1].split("</textarea>", 1)[0]
    assert "Truck" not in textarea and "Fuel" not in textarea
    assert "CN23-SLIP" not in textarea
    assert "Dunnage ignored" in page and "CN23-SLIP" in page
    assert "not in the SKU master" not in page


def test_a_case_line_that_is_not_on_file_stays_and_asks_for_measurements(rep):
    from io import BytesIO

    from synthetic_pdf import simple_order

    add_sku(rep, "CN23SV-16OZ", units_per_case="3112", cases_per_pallet="1", cases_per_layer="1",
            height_in="64", weight_lb="1800")
    pdf = simple_order(
        order="SO96047", company="Crooked Run Fermentation", street="22455 Davis Dr #120",
        city_line="Sterling VA 20164",
        lines=(
            ("[CN23SV-16OZ] Cans", "8.000", "Case"),
            ("[CN23SV-202LOE] Lids", "40.000", "Case"),
            ("[PAKTECH-BK-4-750] Pack", "3.000", "Case"),
            ("[PAKTECH-YL-4-750] Pack", "3.000", "Case"),
            ("[PAKTECH-WH-4] Pack", "1.000", "Case"),
        ),
        extra=("[CN23-FRAME] Frame", "[CN23-PALLET] Pallet", "[CN23-SLIP] Slip"),
    )
    page = rep.post("/quotes/pdf", data={
        "_csrf": token(rep), "order_number": "SO11111", "customer_name": "Typed Name",
        "dest_zip": "30301", "lines": "OLD 2",
        "order_pdf": (BytesIO(pdf), "SO96047.pdf"),
    }).get_data(as_text=True)
    textarea = page.split('id="lines"', 1)[1].split("</textarea>", 1)[0]
    assert "CN23SV-16OZ 8" in textarea and "CN23SV-202LOE 40" in textarea
    assert "PAKTECH-BK-4-750 3" in textarea
    for sku in ("CN23-FRAME", "CN23-PALLET", "CN23-SLIP"):
        assert sku not in textarea
    assert "Dunnage ignored" in page
    assert page.count("not in the SKU master") == 4
    for sku in ("CN23SV-202LOE", "PAKTECH-BK-4-750", "PAKTECH-YL-4-750", "PAKTECH-WH-4"):
        assert sku in page and "before a pallet can be built" in page
    assert "CN23SV-16OZ is not in the SKU master" not in page


def test_an_unknown_pdf_sku_stays_a_line_and_asks_for_its_data(rep):
    from io import BytesIO

    from synthetic_pdf import simple_order

    pdf = simple_order(
        order="SO96114", company="Outback Brew House", street="7995 Thomas Nelson Hwy",
        city_line="Lovingston VA 22949",
        lines=(("[GW11L1-3817] Glasses", "72.000", "Unit(s)"),),
        extra=("Fee-Screen Print",),
    )
    filled = rep.post("/quotes/pdf", data={
        "_csrf": token(rep), "order_number": "SO11111", "customer_name": "Typed Name",
        "dest_zip": "30301", "lines": "OLD 2",
        "order_pdf": (BytesIO(pdf), "SO96114.pdf"),
    })
    form = filled.get_data(as_text=True)
    assert "GW11L1-3817 72 units" in form
    assert "not in the SKU master" in form and "before a pallet can be built" in form
    assert "length, width, height, and weight" in form
    assert "Fee-Screen Print" not in form.split('id="lines"', 1)[1].split("</textarea>", 1)[0]
    built = rep.post("/quotes", data={
        "_csrf": token(rep), "order_number": "SO96114", "customer_name": "Outback Brew House",
        "dest_zip": "22949", "lines": "GW11L1-3817 72 units",
    })
    assert built.status_code == 302
    url = built.headers["Location"]
    quote = page(rep, url)
    assert "GW11L1-3817" in quote and "72 units" in quote and "Not in the SKU master" in quote
    assert "before a pallet can be built" in quote and "length, width, height, and weight" in quote
    assert "Carrier rates" not in quote and "/skus/edit?sku=GW11L1-3817" in quote
    add_sku(rep, "GW11L1-3817", units_per_case="24", cases_per_pallet="10", cases_per_layer="5",
            length_in="12", width_in="10", height_in="8", weight_lb="10")
    priced = page(rep, url)
    assert "3 x GW11L1-3817" in priced and "72 x GW11L1-3817" not in priced
    assert "72 units" in priced and "Carrier rates" in priced
    uneven = new_quote(rep, number="SO96115", lines="GW11L1-3817 30 units", customer="Outback Brew House")
    held = page(rep, uneven)
    assert "not an even number" in held and "Carrier rates" not in held


def test_a_pdf_with_no_order_number_leaves_the_form_alone(rep):
    from io import BytesIO

    response = rep.post("/quotes/pdf", data={
        "_csrf": token(rep), "order_number": "SO11111", "customer_name": "Typed Name",
        "dest_zip": "30301", "lines": "OLD 2",
        "order_pdf": (BytesIO(b"not a pdf"), "notes.pdf"),
    })
    assert response.status_code == 400
    page = response.get_data(as_text=True)
    assert 'value="SO11111"' in page and 'value="Typed Name"' in page and "OLD 2" in page
    assert "No quotes yet" in page


def test_a_quote_pdf_refills_the_lines_without_saving_them(rep):
    from io import BytesIO
    from pathlib import Path

    from synthetic_pdf import simple_order

    add_sku(rep, "CN23SV-16OZ", units_per_case="3112", cases_per_pallet="1", cases_per_layer="1",
            height_in="64", weight_lb="1800")
    location = new_quote(rep, lines="OLD 4")
    pdf = simple_order(
        order="SO96947", company="Waygone Brewery", street="10610 Patterson Ave",
        city_line="Henrico VA 23238", lines=(("[CN23SV-16OZ] Cans", "1.000", "Case"),),
    )
    response = rep.post(location + "/pdf", data={
        "_csrf": token(rep, location), "lines": "OLD 4",
        "order_pdf": (BytesIO(pdf), "SO96947.pdf"),
    })
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert "CN23SV-16OZ 1" in page and "Update order lines to keep them" in page
    conn = connect(rep.application.config["DATABASE"])
    stored = conn.execute("SELECT lines_json FROM quotes").fetchone()["lines_json"]
    conn.close()
    assert "OLD" in stored and "CN23SV-16OZ" not in stored


def test_rereading_other_half_replaces_the_invoice_address(rep):
    from io import BytesIO

    from synthetic_pdf import order_pdf

    pdf = order_pdf([
        (40, 740, 28, "Quotation SO98799"),
        (40, 700, 12, "Invoice Address"),
        (40, 680, 12, "Other Half Brewing Co."),
        (40, 664, 12, "195 Centre St"),
        (40, 648, 12, "Brooklyn NY 11231"),
        (320, 700, 12, "Shipping Address"),
        (320, 680, 12, "Other Half Brewing Co."),
        (320, 664, 12, "1401 Okie St NE"),
        (320, 648, 12, "Washington DC 20002"),
        (40, 600, 12, "Description"),
        (40, 580, 12, "[BTB10AB-FUNK] Bottles"),
        (360, 580, 12, "384.000"),
        (430, 580, 12, "Case"),
    ])
    location = new_quote(
        rep, number="SO98799", zip_code="11231", lines="BTB10AB-FUNK 1",
        customer="Other Half Brewing Co.",
    )
    conn = connect(rep.application.config["DATABASE"])
    conn.execute(
        "UPDATE customers SET line1 = ?, city = ?, state = ? WHERE name = ?",
        ("195 Centre St", "Brooklyn", "NY", "Other Half Brewing Co."),
    )
    conn.commit()
    conn.close()
    response = rep.post(location + "/pdf", data={
        "_csrf": token(rep, location), "lines": "BTB10AB-FUNK 1",
        "order_pdf": (BytesIO(pdf), "Quotation - SO98799.pdf"),
    })
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "1401 Okie St NE" in body and "Washington" in body and "20002" in body
    assert "195 Centre St" not in body and "Brooklyn" not in body
    conn = connect(rep.application.config["DATABASE"])
    saved = conn.execute(
        "SELECT c.line1, c.city, c.state, c.zip, q.dest_zip FROM customers c JOIN quotes q ON q.customer_id = c.id"
    ).fetchone()
    conn.close()
    assert (saved["line1"], saved["city"], saved["state"], saved["zip"], saved["dest_zip"]) == (
        "1401 Okie St NE", "Washington", "DC", "20002", "20002",
    )


def test_build_pallets_saves_a_blank_address_and_leaves_a_filled_street(rep):
    rep.post("/quotes", data={
        "_csrf": token(rep), "order_number": "SO22222", "customer_name": "Waygone Brewery",
        "dest_zip": "23238", "street": "10610 Patterson Ave", "city": "Henrico", "state": "VA",
        "lines": "CAN24 1",
    })
    conn = connect(rep.application.config["DATABASE"])
    row = conn.execute("SELECT line1, city, state FROM customers WHERE name = ?", ("Waygone Brewery",)).fetchone()
    assert (row["line1"], row["city"], row["state"]) == ("10610 Patterson Ave", "Henrico", "VA")
    conn.execute("UPDATE customers SET line1 = ?, city = '' WHERE name = ?", ("Saved Street", "Waygone Brewery"))
    conn.commit()
    conn.close()
    rep.post("/quotes", data={
        "_csrf": token(rep), "order_number": "SO22223", "customer_name": "Waygone Brewery",
        "dest_zip": "23238", "street": "999 Other Rd", "city": "Richmond", "state": "MD",
        "lines": "CAN24 1",
    })
    conn = connect(rep.application.config["DATABASE"])
    row = conn.execute("SELECT line1, city, state FROM customers WHERE name = ?", ("Waygone Brewery",)).fetchone()
    conn.close()
    assert row["line1"] == "Saved Street"
    assert row["city"] == "Richmond"
    assert row["state"] == "VA"


def test_a_different_destination_replaces_the_saved_address(rep):
    rep.post("/quotes", data={
        "_csrf": token(rep), "order_number": "SO33331", "customer_name": "Waygone Brewery",
        "dest_zip": "23219", "lines": "CAN24 1",
    })
    rep.post("/quotes", data={
        "_csrf": token(rep), "order_number": "SO33332", "customer_name": "Waygone Brewery",
        "dest_zip": "23238", "street": "10610 Patterson Ave", "city": "Henrico", "state": "VA",
        "lines": "CAN24 1",
    })
    conn = connect(rep.application.config["DATABASE"])
    row = conn.execute(
        "SELECT line1, city, state, zip FROM customers WHERE name = ?", ("Waygone Brewery",)
    ).fetchone()
    conn.close()
    assert (row["zip"], row["line1"], row["city"], row["state"]) == (
        "23238", "10610 Patterson Ave", "Henrico", "VA",
    )


def test_other_half_quote_uses_the_shipping_address_not_the_saved_invoice(rep):
    from io import BytesIO

    from synthetic_pdf import order_pdf

    pdf = order_pdf([
        (40, 740, 28, "Quotation SO98799"),
        (40, 700, 12, "Invoice Address"),
        (40, 680, 12, "Other Half Brewing Co."),
        (40, 664, 12, "195 Centre St"),
        (40, 648, 12, "Brooklyn NY 11231"),
        (320, 700, 12, "Shipping Address"),
        (320, 680, 12, "Other Half Brewing Co."),
        (320, 664, 12, "1401 Okie St NE"),
        (320, 648, 12, "Washington DC 20002"),
        (40, 600, 12, "Description"),
        (40, 580, 12, "[BTB10AB-FUNK] Bottles"),
        (360, 580, 12, "384.000"),
        (430, 580, 12, "Case"),
    ])
    rep.post("/quotes", data={
        "_csrf": token(rep), "order_number": "SO98799", "customer_name": "Other Half Brewing Co.",
        "dest_zip": "11231", "street": "195 Centre St", "city": "Brooklyn", "state": "NY",
        "lines": "BTB10AB-FUNK 1",
    })
    filled = rep.post("/quotes/pdf", data={
        "_csrf": token(rep),
        "order_pdf": (BytesIO(pdf), "Quotation - SO98799.pdf"),
    })
    form = filled.get_data(as_text=True)
    assert 'value="20002"' in form and 'value="1401 Okie St NE"' in form
    assert 'value="Washington"' in form and 'value="DC"' in form
    built = rep.post("/quotes", data={
        "_csrf": token(rep), "order_number": "SO98799", "customer_name": "Other Half Brewing Co.",
        "dest_zip": "20002", "street": "1401 Okie St NE", "city": "Washington", "state": "DC",
        "lines": "BTB10AB-FUNK 384",
    })
    assert built.status_code == 302
    quote = page(rep, built.headers["Location"])
    assert "1401 Okie St NE" in quote and "Washington" in quote and "20002" in quote
    assert "195 Centre St" not in quote and "Brooklyn" not in quote and "11231" not in quote


def test_a_missing_pdf_on_a_quote_keeps_the_draft(rep):
    location = new_quote(rep, lines="OLD 4")
    response = rep.post(location + "/pdf", data={"_csrf": token(rep, location), "lines": "OLD 4"})
    assert response.status_code == 400
    page = response.get_data(as_text=True)
    assert "OLD 4" in page and "Choose an order PDF" in page


def test_enter_submits_build_pallets(rep):
    page = rep.get("/").get_data(as_text=True)
    form = page.split("Quote freight", 1)[1].split("</form>", 1)[0]
    assert 'type="button"' in form and "Read PDF" in form
    assert form.count('type="submit"') == 1
    assert "Build pallets" in form
    assert "formaction" not in form


def test_wbs_rates_are_not_invented_when_the_file_is_missing(make_app, tmp_path):
    fake = FakeP1()
    app = make_app(
        fake, wbs_rates_file=str(tmp_path / "missing.json"), database_path=str(tmp_path / "plain.sqlite3"),
    )
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    text = page(client, decided(client))
    assert "WBS truck" in text and "will not guess" in text
    assert "WBS Delivery available" not in text
    assert fake.calls == []


def test_importing_the_app_module_does_not_build_an_app_or_a_database(tmp_path):
    """Importing web.app must not create the Flask app or touch SQLite."""

    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    database = tmp_path / "host.sqlite3"
    script = r"""
import os, sys
from importlib import util
for key in list(os.environ):
    if key.startswith("WBS_") or key.startswith("P1_") or key == "DATABASE_URL":
        del os.environ[key]
os.environ["WBS_DB"] = sys.argv[1]
os.environ["WBS_SECURE_COOKIES"] = "0"
path = sys.argv[2]
spec = util.spec_from_file_location("web.app", path)
mod = util.module_from_spec(spec)
sys.modules["web.app"] = mod
spec.loader.exec_module(mod)
if hasattr(mod, "app"):
    raise SystemExit("import built an app")
if hasattr(mod, "hosted_app"):
    raise SystemExit("hosted_app is still defined")
if os.path.exists(sys.argv[1]):
    raise SystemExit("import created a sqlite file")
os.environ["WBS_LOCAL_LOGIN"] = "1"
application = mod.create_app()
response = application.test_client().get("/")
if response.status_code not in (200, 302):
    raise SystemExit(f"front page status {response.status_code}")
print(response.status_code)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(database), str(root / "web" / "app.py")],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() in {"200", "302"}


def test_booking_puts_a_reefer_shipment_on_the_reefer(make_app, tmp_path, fake):
    rates_path = tmp_path / "wbs_rates.json"
    rates_path.write_text(json.dumps({
        "origin": "VA", "initial_pallet_fee": 40, "per_mile_rate": 2, "extra_pallet_fee": 15,
        "fuel_surcharge_percent": 7, "zones": [{"zip": "23219", "origin": "VA", "miles": 12.5}],
    }))
    app = make_app(fake, wbs_rates_file=str(rates_path), database_path=str(tmp_path / "reefer.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    url = decided(client)
    post(client, url + "/reefer", url, reefer="1")
    post(client, url + "/wbs", url)
    booked = book(client, url, expect_cents=expected_cents(client, url)).get_data(as_text=True)
    assert "Booked on the WBS truck (Reefer)." in booked


def test_a_salesperson_can_choose_the_wbs_region_for_an_out_of_state_zip(make_app, tmp_path, fake):
    rates_file = Path(__file__).resolve().parents[1] / "config" / "wbs_rates.json"
    app = make_app(fake, wbs_rates_file=str(rates_file), database_path=str(tmp_path / "region.sqlite3"))
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    url = decided(client, zip_code="20001")
    assert "not in a WBS fleet region" in page(client, url)

    chosen = post(client, url + "/wbs-region", url, region="Northern Virginia").get_data(as_text=True)
    assert "chosen by salesperson" in chosen and "Use this WBS price" in chosen
    post(client, url + "/wbs", url)
    saved = json.loads(quote_row(app, qid(url))["selected_json"])
    assert saved["wbs"]["region"] == "Northern Virginia" and saved["wbs"]["region_override"] is True
    assert saved["wbs"]["initial_pallet_fee"] == 175

    # A new region cannot keep the old saved price.
    post(client, url + "/wbs-region", url, region="Richmond City Local")
    assert quote_row(app, qid(url))["selected_json"] is None
    refused = post(client, url + "/wbs-region", url, region="Maryland").get_data(as_text=True)
    assert "not a WBS region" in refused
    assert quote_row(app, qid(url))["wbs_region"] == "Richmond City Local"
    post(client, url + "/wbs-region", url, region="")
    assert quote_row(app, qid(url))["wbs_region"] is None


@pytest.mark.parametrize("typed, pallets", [("CN24SV-32OZ 1200", 1), ("CN24SV-32OZ 2400", 2), ("CN24SV-32OZ 2", 2)])
def test_a_bare_can_count_is_cans_not_that_many_pallets(rep, typed, pallets):
    add_sku(
        rep, "CN24SV-32OZ", length_in="56", width_in="44", height_in="64", weight_lb="300",
        units_per_case="1200", cases_per_pallet="1", cases_per_layer="1",
        pallet_length_in="56", pallet_width_in="44",
    )
    url = new_quote(rep, lines=typed)
    from web.quotes import quote_lines

    app = rep.application
    with app.app_context():
        db = connect(app.config["DATABASE"])
        order, _missing = quote_lines(db, db.execute("SELECT * FROM quotes WHERE id = ?", (qid(url),)).fetchone())
        db.close()
    assert [line.quantity for line in order] == [pallets * 1200]


def test_an_uneven_can_count_is_not_priced(rep):
    add_sku(
        rep, "CN24SV-32OZ", length_in="56", width_in="44", height_in="64", weight_lb="300",
        units_per_case="1200", cases_per_pallet="1", cases_per_layer="1",
        pallet_length_in="56", pallet_width_in="44",
    )
    url = new_quote(rep, lines="CN24SV-32OZ 1300")
    assert "not an even number of 1200-unit cases" in page(rep, url)


def test_a_bare_count_of_ends_is_ends_not_that_many_sleeves(rep):
    add_sku(rep, "CN23SV-202LOE", length_in="40", width_in="2", height_in="2", weight_lb="4",
            units_per_case="624", cases_per_pallet="", cases_per_layer="")
    url = new_quote(rep, lines="CN23SV-202LOE 3120")
    from web.quotes import quote_lines

    app = rep.application
    with app.app_context():
        db = connect(app.config["DATABASE"])
        order, _missing = quote_lines(db, db.execute("SELECT * FROM quotes WHERE id = ?", (qid(url),)).fetchone())
        db.close()
    assert [line.quantity for line in order] == [3120]
