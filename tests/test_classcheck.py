"""Tare and deck hypotheses against a small stand-in for the quote sheet."""

from pathlib import Path

from palletquote.training.classcheck import score_sheet_classes
from palletquote.training.history import parse_sheet

FIXTURE = Path(__file__).parent / "fixtures" / "class_offset_sample.csv"


def test_tare_explains_a_one_step_class_offset_and_deck_does_not():
    score = score_sheet_classes(parse_sheet(FIXTURE), tare_lb=45, deck_in=6)
    assert score.compared == 3
    # Two rows are class 250 only after adding about 45 lb. One row is already 300.
    # Dropping 6 in of deck does not add matches. Tare still clears 3 pcf after that.
    assert score.billed_matches == 1
    assert score.tare_matches == 2
    assert score.deck_matches == 1
    assert score.tare_and_deck_matches == 2
