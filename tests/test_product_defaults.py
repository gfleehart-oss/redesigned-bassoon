"""Product defaults: no WBS email domain, no Ashland origin, generic profile, booking off."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("flask")

from web.app import create_app  # noqa: E402
from web.auth import create_user  # noqa: E402
from web.config import load_settings  # noqa: E402
from web.db import connect  # noqa: E402
from test_web import (  # noqa: E402
    PASSWORD, add_sku, decided, login, new_quote, page, stocked, token,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_RATES = ROOT / "config" / "wbs_rates.json"


def test_allowed_email_domains_are_empty_unless_set():
    settings = load_settings(env={})
    assert settings.allowed_email_domains == ()
    assert "wineandbeersupply.com" not in settings.allowed_email_domains
    assert load_settings(env={"ALLOWED_EMAIL_DOMAINS": "Example.COM"}).allowed_email_domains == ("example.com",)


def test_origin_zip_is_not_ashland_unless_supplied():
    settings = load_settings(env={})
    assert settings.origin_zip == ""
    assert settings.origin_zip != "23005"
    assert load_settings(env={"WBS_ORIGIN_ZIP": "10001"}).origin_zip == "10001"
    assert load_settings(env={"ORIGIN_JSON": '{"address":{"postal_code":"30301"}}'}).origin_zip == "30301"


def test_generic_profile_is_the_default_and_does_not_load_example_rates():
    settings = load_settings(env={})
    assert settings.company_profile == "generic"
    assert settings.wbs_profile is False
    assert settings.wbs_rates_file == ""
    assert settings.allow_production_booking is False
    wbs = load_settings(env={"COMPANY_PROFILE": "wbs", "WBS_RATES_FILE": str(EXAMPLE_RATES)})
    assert wbs.wbs_profile is True
    assert wbs.wbs_rates_file == str(EXAMPLE_RATES)


def test_production_booking_stays_off_unless_explicitly_enabled():
    assert load_settings(env={}).allow_production_booking is False
    assert load_settings(env={"WBS_ALLOW_PRODUCTION_BOOKING": "1"}).allow_production_booking is True


def test_google_sign_in_needs_an_explicit_domain_list(tmp_path):
    settings = load_settings(
        env={},
        secret_key="k",
        database_path=str(tmp_path / "t.sqlite3"),
        google_client_id="id",
        google_client_secret="secret",
        local_login=True,
    )
    assert settings.allowed_email_domains == ()
    app = create_app(settings)
    app.config["TESTING"] = True
    page_html = app.test_client().get("/login").get_data(as_text=True)
    assert "Sign in with Google" not in page_html
    assert "PalletQuote" in page_html
    assert "Wine and Beer Supply" not in page_html
    assert "wbs-logo" not in page_html


def test_local_login_works_without_an_email_domain(tmp_path):
    settings = load_settings(
        env={"WBS_LOCAL_LOGIN": "1"},
        secret_key="k",
        database_path=str(tmp_path / "t.sqlite3"),
        origin={"address": {"postal_code": "10001"}},
    )
    assert settings.local_login is True
    assert settings.allowed_email_domains == ()
    app = create_app(settings)
    app.config["TESTING"] = True
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae Rep", PASSWORD)
    conn.close()
    client = app.test_client()
    html = client.get("/login").get_data(as_text=True)
    assert "Password" in html
    assert client.post(
        "/login", data={"_csrf": token(client), "email": "rep@example.com", "password": PASSWORD}
    ).status_code == 302


def test_generic_profile_does_not_apply_wbs_house_truck_pricing(tmp_path):
    settings = load_settings(
        env={},
        secret_key="test-secret",
        database_path=str(tmp_path / "generic.sqlite3"),
        origin={
            "address": {"line1": "1 Dock Rd", "city": "Anytown", "state": "NY", "postal_code": "10001"},
            "contact": {"company": "Example Co", "name": "Dock", "phone": "2125550100"},
            "emergency": {"name": "Pat", "phone": "2125550111"},
        },
        p1_key="test-key",
        local_login=True,
        driving=False,
        company_profile="generic",
        wbs_rates_file=str(EXAMPLE_RATES),
    )
    app = create_app(settings, client_factory=lambda _s: None)
    app.config["TESTING"] = True
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae Rep", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    stocked(client)
    url = decided(client, zip_code="23219")
    text = page(client, url)
    assert "WBS Delivery available" not in text
    assert "Book WBS Truck" not in text
    assert "WBS truck rates are not loaded" not in text
    assert client.post(url + "/wbs", data={"_csrf": token(client, url)}).status_code == 404
    home = page(client, "/")
    assert "PalletQuote" in home
    assert "Wine and Beer Supply" not in home


def test_generic_profile_accepts_a_plain_order_number(tmp_path):
    from web.orders import OrderError, parse_order_number

    assert parse_order_number("po-1001", profile="generic").number == "PO-1001"
    assert parse_order_number("po-1001", profile="generic").kind == "order"
    with pytest.raises(OrderError):
        parse_order_number("po-1001")
    settings = load_settings(
        env={},
        secret_key="k",
        database_path=str(tmp_path / "t.sqlite3"),
        origin={"address": {"postal_code": "10001"}},
        local_login=True,
    )
    app = create_app(settings)
    app.config["TESTING"] = True
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae Rep", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    home = page(client, "/")
    assert "SO or WBS" not in home
    assert "Robert and Doug" not in home
    add_sku(client, "CAN24")
    response = client.post("/quotes", data={
        "_csrf": token(client), "order_number": "PO-1001", "dest_zip": "30301",
        "lines": "CAN24 1", "customer_name": "Acme",
    }, follow_redirects=False)
    assert response.status_code == 302
    quote = page(client, response.headers["Location"])
    assert "Drop an order PDF" not in quote
    assert "Odoo order not marked confirmed" not in quote
    assert "see routes" not in quote
    assert "No route in the next" not in quote
    assert "Bonded" not in quote
    sku_form = page(client, "/skus/edit")
    assert "Can pallet version" not in sku_form
    assert "Nested or flat item" not in sku_form
    home = page(client, "/")
    assert "Odoo order PDF" not in home
    assert "CAN-12OZ" not in home


def test_quote_without_an_origin_zip_is_refused(tmp_path):
    settings = load_settings(
        env={},
        secret_key="k",
        database_path=str(tmp_path / "t.sqlite3"),
        local_login=True,
    )
    assert settings.origin_zip == ""
    app = create_app(settings)
    app.config["TESTING"] = True
    conn = connect(app.config["DATABASE"])
    create_user(conn, "rep@example.com", "Rae Rep", PASSWORD)
    conn.close()
    client = app.test_client()
    login(client)
    add_sku(client, "CAN24")
    response = client.post("/quotes", data={
        "_csrf": token(client), "order_number": "SO12345", "dest_zip": "23219",
        "lines": "CAN24 1", "customer_name": "Acme",
    }, follow_redirects=True)
    assert "origin ZIP is not guessed" in response.get_data(as_text=True)
