"""Filters, markup tiers, reliability floor, and distinct picks."""

import pytest

from palletquote.models import Quote, RankPrefs
from palletquote.quoting.rank import markup_for, rank_quotes


@pytest.mark.parametrize(
    ("cost", "markup"),
    [
        (0, 78),
        (149.99, 78),
        (150, 90),
        (249.99, 90),
        (250, 112),
        (399.99, 112),
        (400, 152),
        (799.99, 152),
        (800, 262),
        (1500, 262),
        (1500.01, 379),
        (2000, 379),
    ],
)
def test_markup_tiers(cost, markup):
    assert markup_for(cost) == markup


def test_filters_drop_exclusions_unsupported_accessorials_and_missing_delivery():
    quotes = [
        Quote("OUT", 100, 3, frozenset({"lift_gate"})),
        Quote("NOLIFT", 110, 3, frozenset()),
        Quote("NODEST", 90, None, frozenset({"lift_gate"})),
        Quote("OK", 120, 4, frozenset({"lift_gate", "residential"})),
    ]
    prefs = RankPrefs(
        excluded_carriers=frozenset({"OUT"}),
        required_accessorials=frozenset({"lift_gate"}),
    )
    result = rank_quotes(quotes, prefs, reliability={"OK": 5, "NOLIFT": 5, "OUT": 5, "NODEST": 5})
    assert [(pick.role, pick.quote.carrier) for pick in result.picks] == [("cheapest", "OK")]
    assert pick_price(result) == 120 + 78
    reasons = dict(result.dropped)
    assert reasons["OUT"] == "carrier excluded"
    assert reasons["NOLIFT"] == "cannot serve lift_gate"
    assert reasons["NODEST"] == "no delivery estimate"


def test_cheapest_respects_the_reliability_floor():
    quotes = [Quote("CHEAP", 100, 3), Quote("SOLID", 200, 3)]
    result = rank_quotes(quotes, RankPrefs(reliability_floor=4), {"CHEAP": 2, "SOLID": 5})
    cheapest = next(pick for pick in result.picks if pick.role == "cheapest")
    assert cheapest.quote.carrier == "SOLID"
    assert cheapest.quote.customer_price == 200 + 90


def test_missing_reliability_is_neutral_and_flagged():
    quotes = [Quote("GHOST", 100, 2), Quote("KNOWN", 400, 2)]
    result = rank_quotes(quotes, RankPrefs(reliability_floor=4), {"KNOWN": 5})
    cheapest = next(pick for pick in result.picks if pick.role == "cheapest")
    assert cheapest.quote.carrier == "KNOWN"
    ghost = next(pick.quote for pick in result.picks if pick.quote.carrier == "GHOST")
    assert ghost.reliability == 3
    assert ghost.reliability_missing
    assert any("GHOST" in flag for flag in result.flags)


def test_one_carrier_cannot_fill_two_slots():
    quotes = [
        Quote("A", 100, 4),
        Quote("B", 200, 1),
        Quote("C", 180, 3),
    ]
    result = rank_quotes(quotes, RankPrefs(), {"A": 5, "B": 4, "C": 4})
    assert [pick.role for pick in result.picks] == ["cheapest", "fastest", "best_balance"]
    assert [pick.quote.carrier for pick in result.picks] == ["A", "B", "C"]
    assert len({pick.quote.carrier for pick in result.picks}) == 3


def test_balance_weights_are_overridable():
    quotes = [
        Quote("A", 100, 6),
        Quote("B", 700, 1),
        Quote("C", 200, 4),
        Quote("D", 600, 2),
    ]
    reliability = {"A": 3, "B": 3, "C": 5, "D": 3}
    default = rank_quotes(quotes, RankPrefs(), reliability)
    tilted = rank_quotes(
        quotes,
        RankPrefs(cost_weight=0, speed_weight=1, reliability_weight=0),
        reliability,
    )
    assert [pick.quote.carrier for pick in default.picks] == ["A", "B", "C"]
    assert [pick.quote.carrier for pick in tilted.picks] == ["A", "B", "D"]


def pick_price(result):
    return result.picks[0].quote.customer_price


def test_the_result_lists_every_considered_offer_and_its_balance_score():
    from palletquote import Quote, RankPrefs, rank_quotes

    quotes = [
        Quote("A", 100.0, 3),
        Quote("B", 200.0, 2),
        Quote("C", 300.0, 1),
        Quote("X", 50.0, None),  # no delivery estimate: dropped, not considered
    ]
    result = rank_quotes(quotes, RankPrefs(excluded_carriers=frozenset({"B"})))
    assert [q.carrier for q in result.considered] == ["A", "C"]
    assert [q.customer_price for q in result.considered] == [178.0, 412.0]
    assert [name for name, _ in result.balance_scores] == ["A", "C"]
    scores = dict(result.balance_scores)
    assert all(0.0 <= value <= 1.0 for value in scores.values())
    assert ("B", "carrier excluded") in result.dropped and ("X", "no delivery estimate") in result.dropped
    # The winner of best balance has the top score among the offers not already picked.
    assert result.picks[0].quote.carrier == "A"


def test_an_empty_offer_list_has_no_scores():
    from palletquote import rank_quotes

    result = rank_quotes([])
    assert result.considered == () and result.balance_scores == () and result.picks == ()
