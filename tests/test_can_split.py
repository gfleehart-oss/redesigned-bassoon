"""Ordering two half pallets or more asks which can pallets to send."""

from __future__ import annotations

from datetime import date

from tests.test_web import (  # noqa: F401 - fixtures
    add_sku, app, fake, make_app, monday, new_quote, page, post, qid, quote_row, rep, sleeps,
)


def _can(client, sku, units, height, weight, family="", layers=""):
    add_sku(client, sku, name=sku, length_in="56", width_in="44", height_in=height, weight_lb=weight,
            units_per_case=str(units), cases_per_pallet="1", cases_per_layer="1", nmfc_class="250",
            pallet_length_in="56", pallet_width_in="44", family=family, layer_count=layers)


def _colours(client):
    _can(client, "CAN12 10", 3890, "64", "300", "CAN12", "10")
    _can(client, "CAN12 11", 4279, "64", "300", "CAN12", "11")
    _can(client, "CAN12 FULL21", 8169, "102.5", "285", "CAN12", "21")
    _can(client, "CAN16", 3112, "64", "300")
    _can(client, "CAN16 FULL", 6224, "103.5", "270", "CAN16", "16")


def _split(client, url, pick, **extra):
    return post(client, url + "/cans", url, index="0", pick=pick, agreed="1", **extra).get_data(as_text=True)


def test_a_full_pallet_of_12oz_asks_before_building(rep):
    _colours(rep)
    url = new_quote(rep, lines="CAN12 8169")
    text = page(rep, url)
    assert "How should the cans ship?" in text and "No pallet is built" in text
    assert "matches the order" in text and "389 more than ordered" in text and "Carrier rates" not in text


def test_one_of_each_layer_builds_two_half_pallets(rep, app):
    _colours(rep)
    url = new_quote(rep, lines="CAN12 8169")
    text = _split(rep, url, "CAN12 10=1|CAN12 11=1")
    assert "Carrier rates" in text and "1 x CAN12 10" in text and "1 x CAN12 11" in text
    assert text.count("56 x 44 x 69.5") >= 2
    assert quote_row(app, qid(url))["lines_json"] == '[["CAN12", 8169]]'


def test_a_different_mix_says_the_count_changed(rep):
    _colours(rep)
    url = new_quote(rep, lines="CAN12 8169")
    text = _split(rep, url, "custom", count_0="0", count_1="2", count_2="0")
    assert "Shipping 8,558 cans, 389 more than the 8,169 ordered" in text


def test_the_customer_has_to_agree(rep, app):
    _colours(rep)
    url = new_quote(rep, lines="CAN16 6224")
    post(rep, url + "/cans", url, index="0", pick="CAN16=2")
    assert quote_row(app, qid(url))["can_split_json"] is None


def test_full_height_is_for_our_own_truck(rep, fake):
    _colours(rep)
    url = new_quote(rep, lines="CAN16 6224")
    text = _split(rep, url, "CAN16 FULL=1")
    assert "56 x 44 x 109" in text and "our own truck only" in text and ">Get rates</button>" not in text
    after = post(rep, url + "/rates", url, pickup=monday().isoformat()).get_data(as_text=True)
    assert "our own truck only" in after and not fake.calls


def test_one_half_pallet_is_not_asked(rep):
    _colours(rep)
    url = new_quote(rep, lines="CAN16 3112")
    assert "How should the cans ship?" not in page(rep, url)


def test_editing_the_lines_asks_again(rep, app):
    _colours(rep)
    url = new_quote(rep, lines="CAN16 6224")
    _split(rep, url, "CAN16=2")
    post(rep, url + "/lines", url, lines="CAN16 9336")
    assert quote_row(app, qid(url))["can_split_json"] is None
    assert "9,336 cans ordered" in page(rep, url) and "3 half pallets" in page(rep, url)


def test_the_ordered_count_stays_and_full_height_has_no_height_warning(rep):
    _colours(rep)
    url = new_quote(rep, lines="CAN12 8169")
    mixed = _split(rep, url, "custom", count_0="0", count_1="2", count_2="0")
    assert "8169 units" in mixed
    tall = _split(rep, url, "CAN12 FULL21=1")
    assert "A pallet is taller than" not in tall
