"""Hand-edited pallets, price changes by permitted users only, and price versions."""

import json

from scripts.price_admin import set_permission, set_price
from test_web import (  # noqa: F401 - fixtures are used by name
    app, book, confirmed, decided, expected_cents, fake, login, make_app, page, post, qid, quote_row, rates, re,
    rep, sleeps,
)
from web.db import connect


def figures(rep, url, **change):
    """The edit form as the page shows it, with the given fields replaced."""

    html = page(rep, url)
    data = {"shown": re.search(r'name="shown" value="(\w+)"', html).group(1), "reason": "Weighed it"}
    form = html[html.index('name="shown"'):html.index("Save pallets")]
    for name, value in re.findall(r'name="((?:p\d+|new)-\w+)" type="number"[^>]*value="([^"]*)"', form):
        data[name] = value
    for name, body in re.findall(r'<select id="[^"]*" name="((?:p\d+|new)-class)">(.*?)</select>', form, re.S):
        chosen = re.search(r'value="([\d.]+)" selected', body)
        data[name] = chosen.group(1) if chosen else ""
    data.update(change)
    return data


def allow(app, email="rep@example.com"):
    conn = connect(app.config["DATABASE"])
    set_permission(conn, email, True)
    conn.close()


def change(rep, url, price, reason="Freight discounted", **over):
    selected = json.loads(quote_row(rep.application, qid(url))["selected_json"])
    data = {"price": price, "reason": reason, "expect_cents": str(round(selected["customer_price"] * 100)), **over}
    return post(rep, url + "/price", url, **data)


def test_edited_pallets_are_what_the_carrier_is_asked_to_price(rep, fake):
    url = decided(rep)
    rates(rep, url)
    before = fake.calls[-1][1]["items"]
    post(rep, url + "/pallets", url, **figures(rep, url, **{"p0-weight": "999", "p0-height": "70"}))
    row = quote_row(rep.application, qid(url))
    assert row["rates_json"] is None and row["status"] == "new"
    text = page(rep, url)
    assert "Edited by Rae Rep" in text and "Weighed it" in text
    rates(rep, url)
    items = fake.calls[-1][1]["items"]
    assert items[0]["totalWeight"] == 999 and items[0]["height"] == 70 and len(items) == len(before)


def test_a_pallet_edit_needs_a_reason_and_can_be_undone(rep, fake):
    url = decided(rep)
    refused = post(rep, url + "/pallets", url, **figures(rep, url, **{"p0-weight": "999", "reason": " "}))
    assert "Enter why" in refused.get_data(as_text=True)
    assert quote_row(rep.application, qid(url))["pallet_edits_json"] is None
    post(rep, url + "/pallets", url, **figures(rep, url, **{"p0-weight": "999"}))
    post(rep, url + "/pallets", url, **figures(rep, url), action="reset")
    assert quote_row(rep.application, qid(url))["pallet_edits_json"] is None


def test_a_pallet_can_be_added_and_new_order_lines_drop_the_edits(rep, fake):
    url = decided(rep)
    rates(rep, url)
    count = len(fake.calls[-1][1]["items"])
    post(rep, url + "/pallets", url, **figures(rep, url, **{
        "new-weight": "100", "new-length": "48", "new-width": "40", "new-height": "20", "new-class": "100"}))
    rates(rep, url)
    assert len(fake.calls[-1][1]["items"]) == count + 1
    post(rep, url + "/lines", url, lines="CAN24 4\nGRAIN 2")
    assert quote_row(rep.application, qid(url))["pallet_edits_json"] is None


def test_without_permission_there_is_no_price_box_and_the_post_is_refused(rep, fake):
    url = confirmed(rep, fake)
    assert "Change the price" not in page(rep, url)
    assert change(rep, url, "0").status_code == 403


def test_an_admin_without_permission_cannot_change_a_price(app, fake, rep):
    url = confirmed(rep, fake)
    boss = app.test_client()
    login(boss, "boss@example.com")
    assert "Change the price" not in page(boss, url)
    assert post(boss, url + "/price", url, price="1", reason="x").status_code == 403


def test_a_price_can_go_to_zero_and_is_booked_at_zero(rep, fake):
    url = confirmed(rep, fake)
    allow(rep.application)
    assert "Enter why" in change(rep, url, "0", reason="").get_data(as_text=True)
    text = change(rep, url, "0").get_data(as_text=True)
    assert "Customer price is now $0.00" in text and "Price changed by Rae Rep: Freight discounted" in text
    assert "Price versions" in text and "price set by hand: Freight discounted" in text
    assert expected_cents(rep, url) == "0"
    book(rep, url, expect_cents="0")
    row = quote_row(rep.application, qid(url))
    assert row["status"] == "booked" and json.loads(row["booking_json"])["quoted_customer_price"] == 0
    assert "after it is confirmed and before it is booked" in change(rep, url, "5").get_data(as_text=True)


def test_undo_restores_the_calculated_price_and_versions_keep_every_step(rep, fake):
    url = confirmed(rep, fake)
    allow(rep.application)
    first = json.loads(quote_row(rep.application, qid(url))["selected_json"])["customer_price"]
    change(rep, url, "10")
    change(rep, url, "20", action="undo")
    row = quote_row(rep.application, qid(url))
    assert json.loads(row["selected_json"])["customer_price"] == first
    assert [v["price"] for v in json.loads(row["versions_json"])] == [first, 10, first]
    post(rep, url + "/lines", url, lines="CAN24 4")
    assert len(json.loads(quote_row(rep.application, qid(url))["versions_json"])) == 3


def test_a_developer_change_is_recorded_as_developer(rep, fake):
    url = confirmed(rep, fake)
    conn = connect(rep.application.config["DATABASE"])
    set_price(conn, qid(url), "12.50", "Back-end correction")
    conn.close()
    text = page(rep, url)
    assert "$12.50" in text and "by a developer" in text and "Price changed by developer" in text
