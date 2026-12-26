"""How stored values read on screen."""

from web.display import local_time, rep_warnings


def test_times_show_in_eastern():
    assert local_time("2026-12-09T20:36:00+00:00") == "Dec 9, 2026 3:36 PM ET"
    assert local_time("2026-07-01T04:05:00+00:00") == "Jul 1, 2026 12:05 AM ET"
    assert local_time("not a time") == "not a time"
    assert local_time(None) == ""


def test_routine_builder_notes_are_hidden_and_the_rest_kept():
    kept = "CAN24: cases_per_pallet unknown; no full pallets were formed"
    assert rep_warnings(["default footprint 48x40", "height cap 64 in", "lighter tops", kept]) == [kept]
