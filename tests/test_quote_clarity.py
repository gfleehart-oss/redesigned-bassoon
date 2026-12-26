import json

from web.display import event_text, plan_checks


def test_known_messages_are_plain_and_unknown_ones_stay_on_the_check_list():
    check, details = plan_checks([
        "A: cases_per_layer derived as 24 on 48x40",
        "A: 12 stray unit(s) do not fill a case; repacked into one 12x10x8 in catalog box weighing 4 lb "
        "(estimate from 500 units per case; confirm box size)",
        "something nobody worded yet",
    ])
    assert details == ["A: cases per layer is not saved on this SKU, so 24 was worked out from the case size."]
    assert check == [
        "A: 12 loose units go in one 12x10x8 in box, about 4 lb. This is an estimate, so confirm the box size.",
        "something nobody worded yet",
    ]


def test_history_says_what_changed_and_older_events_still_read():
    new = json.dumps({"lines": 2, "removed": ["TRAY 250"], "added": ["TRAY 300"]})
    assert event_text("lines", new) == "Changed the order lines: removed TRAY 250; added TRAY 300"
    assert event_text("lines", json.dumps({"lines": 2})) == "Changed the order lines (2 now)"
    assert event_text("rates", json.dumps({"prices": [["Carrier A", 412.5]]})) == "Got carrier rates: Carrier A $412.50"
    assert event_text("lines", "not json") == "lines"
