"""History parsing and match rates. Unreadable sizes stay on the cleanup list."""

from pathlib import Path

from palletquote.training.backtest import PlannedShipment, backtest
from palletquote.training.history import DimensionGroup, parse_dimension_string, parse_row, parse_sheet

FIXTURE = Path(__file__).parent / "fixtures" / "quote_sheet_sample.csv"


def test_unparsable_dimension_strings_are_not_guessed():
    parsed = parse_sheet(FIXTURE)
    assert parsed.cleanup == ("not a size",)
    bad = [row for row in parsed.rows if not row.parsed]
    assert [row.raw_dimensions for row in bad] == ["not a size"]
    assert all(row.length_in is None and row.pallet_count is None and row.groups == () for row in bad)
    assert parse_dimension_string("") is None
    assert parse_dimension_string("48x40x60x0") is None
    assert parse_dimension_string("48x40xx52") is None
    assert parse_dimension_string("48X40X481") is None
    assert parse_dimension_string("48X40X92x19.5") is None

    good = [row for row in parsed.rows if row.parsed]
    assert [(row.length_in, row.width_in, row.height_in, row.pallet_count) for row in good] == [
        (48, 40, 60, 1),
        (48, 40, 48, 2),
        (56, 44, 72, 1),
        (48, 40, 60, None),
    ]
    assert [row.weight_lb for row in good] == [800, 1200, 900, 400]
    assert [row.freight_class for row in good] == ["70", "65", "85", "50"]


def test_dimension_strings_from_the_sheet():
    assert parse_dimension_string("48x40x52") == (48, 40, 52, None)
    assert parse_dimension_string("48X40X48") == (48, 40, 48, None)
    assert parse_dimension_string("56X44X64") == (56, 44, 64, None)

    no_count = parse_row({"dimension": "48x40x92,72x2", "weight_lb": 400, "freight_class": "250"})
    assert no_count.parsed
    assert no_count.pallet_count is None
    assert no_count.groups == (
        DimensionGroup(48, 40, 92, None),
        DimensionGroup(48, 40, 72, 2),
    )

    counted = parse_row({"dimension": "48x40x86x4,72x2"})
    assert counted.parsed
    assert (counted.length_in, counted.width_in, counted.height_in, counted.pallet_count) == (48, 40, 86, 4)
    assert counted.groups[1] == DimensionGroup(48, 40, 72, 2)


def test_backtest_reports_count_dimension_and_weight_match_rates():
    parsed = parse_sheet(FIXTURE)
    planned = [
        PlannedShipment(1, 48, 40, 60, 800),
        PlannedShipment(2, 48, 40, 48, 1200),
        PlannedShipment(1, 56, 44, 72, 900),
        PlannedShipment(9, 48, 40, 60, 400),
    ]
    report = backtest(parsed, planned)
    assert report.parsed_rows == 4
    assert report.rows_without_count == 1
    assert report.cleanup == ("not a size",)
    assert report.count_match_rate == 1
    assert report.dimension_match_rate == 1
    assert report.weight_match_rate == 1

    missed = [
        PlannedShipment(2, 48, 40, 60, 800),
        PlannedShipment(2, 48, 40, 44, 1000),
        PlannedShipment(1, 56, 44, 72, 900),
        PlannedShipment(1, 44, 40, 60, 400),
    ]
    partial = backtest(parsed, missed)
    assert partial.count_match_rate == 2 / 3
    assert partial.dimension_match_rate == 2 / 4
    assert partial.weight_match_rate == 3 / 4
    assert partial.rows_without_count == 1
