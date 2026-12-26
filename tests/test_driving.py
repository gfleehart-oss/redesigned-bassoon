"""Miles from the warehouse to a ZIP center. Nothing is sent to a map."""

from palletquote.models import Pallet, PalletPlan
from palletquote.quoting.wbs_truck import DeliveryZone, WbsRateConfig

from integrations.driving import DrivingDistance, Drive
from web.config import load_settings
from web.wbs import WbsSetup, price_plan


def _pallet() -> Pallet:
    return Pallet(
        length_in=48, width_in=40, height_in=48, weight_lb=100,
        freight_class="100", handling_unit="pallet", items=(),
    )


def test_richmond_is_closer_to_ashland_than_the_other_yards():
    drive = DrivingDistance()("5 S 20th St, Richmond, VA 23223")
    assert drive is not None
    assert drive.origin == "Ashland"
    assert drive.address.startswith("12015 N Lakeridge")
    assert 0 < drive.miles < 50


def test_a_zip_that_is_not_in_the_table_is_not_priced():
    assert DrivingDistance()("00000") is None
    assert DrivingDistance()("no zip here") is None


def test_measured_miles_price_an_empty_zone_table_and_a_saved_zone_still_wins():
    rates = WbsRateConfig(150, 0.65, 35, 0, ())
    setup = WbsSetup(found=True, origin="Ashland", rates=rates)
    plan = PalletPlan("compact", (_pallet(),))
    address = "12015 N Lakeridge Pkwy Suite 100, Ashland, VA 23005"

    def near(_destination):
        return Drive("Ashland", address, 10)

    view = price_plan(setup, plan, "23223", measure=near, destination="5 S 20th St, Richmond, VA 23223")
    assert view.quote is not None and view.quote.measured
    assert view.quote.miles == 10 and view.quote.price == 156.5
    assert view.quote.origin == "Ashland" and view.distance_note == address

    def far(_destination):
        return Drive("Ashland", address, 180)

    outside = price_plan(setup, plan, "23223", measure=far, destination="23223")
    assert outside.quote is None and "180" in outside.reason and "outside" in outside.reason

    saved = WbsSetup(
        found=True, origin="Ashland",
        rates=WbsRateConfig(150, 0.65, 35, 0, (DeliveryZone("23223", "Ashland", 100),)),
    )
    called = []

    def spy(_destination):
        called.append(_destination)
        return Drive("Ashland", address, 1)

    kept = price_plan(saved, plan, "23223", measure=spy, destination="23223")
    assert called == [] and kept.quote is not None and kept.quote.miles == 100 and not kept.quote.measured


def test_the_sign_in_cookie_stays_off_unless_turned_on():
    assert load_settings(env={}).secure_cookies is False
    assert load_settings(env={"WBS_SECURE_COOKIES": "1", "WBS_SECRET_KEY": "k"}).secure_cookies is True
    assert load_settings(env={"WBS_SECURE_COOKIES": "0"}).secure_cookies is False
