"""Re-quoting a selected carrier until its price holds steady."""

import pytest

from palletquote import Reading, confirm_quote


def _feed(*readings):
    queue = list(readings)
    calls = []

    def fetch():
        calls.append(1)
        return queue.pop(0)

    return fetch, calls


def test_a_price_that_repeats_is_confirmed_using_the_first_reading():
    fetch, calls = _feed(325.78)
    result = confirm_quote(fetch, "R&L", first=325.80)
    assert result.confirmed and result.status == "confirmed"
    assert result.final_cost == 325.78
    assert result.costs == (325.80, 325.78)
    assert len(calls) == 1
    assert not result.tier_changed and result.notes == ()


def test_a_flip_across_a_markup_tier_is_flagged_and_retried_until_it_holds():
    fetch, calls = _feed(325.78, 325.80)
    result = confirm_quote(fetch, "R&L", first=406.57)
    assert result.confirmed
    assert result.final_cost == 325.80
    assert result.costs == (406.57, 325.78, 325.80)
    assert result.tier_changed  # 112 vs 152 markup
    assert any("price moved before it held" in note for note in result.notes)
    assert len(calls) == 2


def test_a_price_that_keeps_flipping_is_unstable_and_gives_no_final_price():
    fetch, calls = _feed(325.78, 406.57, 325.80, 406.60)
    result = confirm_quote(fetch, "R&L", first=406.57, max_reads=5)
    assert result.status == "unstable"
    assert result.final_cost is None
    assert len(result.costs) == 5 and len(calls) == 4
    assert result.tier_changed
    assert any("did not hold steady" in note for note in result.notes)


def test_tolerance_decides_what_counts_as_the_same_price():
    fetch, _ = _feed(102.0)
    assert confirm_quote(fetch, "A", first=100.0, tolerance_pct=2.5).confirmed
    fetch, _ = _feed(102.0, 102.0)
    assert confirm_quote(fetch, "A", first=100.0, tolerance_pct=0.5).final_cost == 102.0
    fetch, _ = _feed(102.0, 110.0, 120.0)
    assert confirm_quote(fetch, "A", first=100.0, tolerance_pct=0.5, max_reads=4).status == "unstable"


def test_without_a_first_reading_it_takes_two_calls():
    fetch, calls = _feed(200.0, 200.0)
    result = confirm_quote(fetch, "A")
    assert result.confirmed and len(calls) == 2


def test_a_missing_rate_restarts_the_streak():
    fetch, calls = _feed(None, 300.0, 300.0)
    result = confirm_quote(fetch, "A", first=300.0, max_reads=5)
    assert result.confirmed
    assert result.costs == (300.0, 300.0, 300.0)
    assert any("no rate on re-quote 1" in note for note in result.notes)


def test_a_carrier_that_never_prices_is_unavailable():
    fetch, calls = _feed(None, None, None)
    result = confirm_quote(fetch, "A", max_reads=3)
    assert result.status == "unavailable"
    assert result.costs == () and result.final_cost is None
    assert len(calls) == 3


def test_delays_grow_then_repeat_and_nothing_sleeps_before_the_first_call():
    slept = []
    fetch, _ = _feed(1.0, 2.0, 3.0, 4.0, 5.0)
    confirm_quote(fetch, "A", first=9.0, delays=(2.0, 4.0), sleep=slept.append, max_reads=6)
    assert slept == [2.0, 4.0, 4.0, 4.0, 4.0]
    slept.clear()
    fetch, _ = _feed(50.0)
    confirm_quote(fetch, "A", first=50.0, sleep=slept.append)
    assert slept == [15.0]  # the default wait, once, before the one re-quote


def test_no_sleep_callable_means_no_waiting():
    fetch, _ = _feed(10.0)
    assert confirm_quote(fetch, "A", first=10.0).confirmed


def test_bad_settings_are_rejected():
    with pytest.raises(ValueError):
        confirm_quote(lambda: 1.0, "A", stable_reads=0)
    with pytest.raises(ValueError):
        confirm_quote(lambda: 1.0, "A", stable_reads=3, max_reads=2)


# --- readings from throttled responses are never trusted -----------------------

THR = ("ABF Freight",)


def test_a_throttled_first_reading_does_not_count_and_is_not_the_final_price():
    fetch, calls = _feed(Reading(325.78), Reading(325.80))
    result = confirm_quote(fetch, "R&L", first=Reading(406.63, THR))
    assert result.confirmed
    assert result.final_cost == 325.80
    assert result.clean_costs == (325.78, 325.80)
    assert result.discarded_costs == (406.63,)
    assert result.costs == (406.63, 325.78, 325.80)
    assert not result.tier_changed  # the trusted readings agree
    assert any("throttled responses and were not counted" in note for note in result.notes)
    assert len(calls) == 2


def test_two_matching_throttled_readings_never_confirm():
    # The old behavior would have confirmed 406.60 here.
    fetch, calls = _feed(Reading(406.60, THR), Reading(406.60, THR), Reading(406.60, THR))
    result = confirm_quote(fetch, "R&L", first=Reading(406.63, THR), max_reads=4)
    assert result.status == "throttled"
    assert result.final_cost is None and not result.confirmed
    assert result.clean_costs == () and len(result.discarded_costs) == 4
    assert len(calls) == 3
    assert any("retry after a pause" in note for note in result.notes)


def test_a_throttled_reading_between_clean_ones_neither_breaks_nor_extends_the_streak():
    fetch, _ = _feed(Reading(406.58, THR), Reading(325.76))
    result = confirm_quote(fetch, "R&L", first=Reading(325.80))
    assert result.confirmed and result.final_cost == 325.76
    assert result.clean_costs == (325.80, 325.76) and result.discarded_costs == (406.58,)


def test_clean_readings_that_disagree_are_unstable_not_throttled():
    fetch, _ = _feed(Reading(406.0), Reading(325.0, THR), Reading(325.0), Reading(406.0))
    result = confirm_quote(fetch, "R&L", first=Reading(325.0), max_reads=5)
    assert result.status == "unstable"
    assert result.tier_changed
    assert result.discarded_costs == (325.0,)


def test_one_clean_reading_among_throttled_ones_is_still_throttled():
    fetch, _ = _feed(Reading(406.0, THR), Reading(406.0, THR))
    result = confirm_quote(fetch, "R&L", first=Reading(325.0), max_reads=3)
    assert result.status == "throttled"
    assert result.clean_costs == (325.0,)


def test_plain_numbers_still_count_as_clean_readings():
    fetch, _ = _feed(200.0)
    result = confirm_quote(fetch, "A", first=Reading(200.0))
    assert result.confirmed and result.discarded_costs == ()


def test_a_throttled_reading_with_no_price_is_just_a_missing_rate():
    fetch, _ = _feed(Reading(None, THR), Reading(300.0), Reading(300.0))
    result = confirm_quote(fetch, "A", first=Reading(300.0), max_reads=5)
    assert result.confirmed and result.discarded_costs == ()
    assert any("no rate on re-quote 1" in note for note in result.notes)


def test_default_spacing_is_fifteen_seconds_for_every_retry():
    slept = []
    fetch, _ = _feed(*[Reading(400.0 + i * 50, THR) for i in range(4)])
    confirm_quote(fetch, "A", first=Reading(1.0, THR), sleep=slept.append)
    assert slept == [15.0] * 4
