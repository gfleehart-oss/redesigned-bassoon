"""Name parsing and case counts."""

import pytest

from palletquote.models import OrderLine, Sku
from palletquote.packing.units import lines_to_cases, parse_cases_per_pallet, parse_half_pallet_count


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("112c/p", 112),
        ("99c/p", 99),
        ("2400/p", 2400),
        ("Widget 112c/p 12oz", 112),
        ("Bulk salt 2400/p", 2400),
        ("Pack 99C/P", 99),
        ("112 cases", None),
        ("112c/pallet", None),
    ],
)
def test_parse_cases_per_pallet(name, expected):
    assert parse_cases_per_pallet(name) == expected


def test_lines_to_cases_reads_the_name_and_counts_cases():
    sku = Sku("ALE", "Widget 112c/p", 12, 10, 8, 20)
    demand = lines_to_cases([OrderLine(sku, 112)])[0]
    assert demand.case_count == 112
    assert demand.sku.cases_per_pallet == 112
    assert any("parsed from name" in note for note in demand.warnings)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("16 oz (2HP)", 2),
        ("Ale 2 HP", 2),
        ("half pallet of lager", 1),
        ("Widget 112c/p", None),
    ],
)
def test_parse_half_pallet_count(name, expected):
    assert parse_half_pallet_count(name) == expected


def test_half_pallet_mark_is_kept_on_the_sku():
    sku = Sku("ALE", "16 oz (2HP)", 12, 10, 8, 20)
    demand = lines_to_cases([OrderLine(sku, 16)])[0]
    assert demand.sku.handling_unit == "half_pallet"
    assert any("half pallet count parsed from name: 2" in note for note in demand.warnings)


def test_units_per_case_carries_a_partial_case_as_leftover_units():
    sku = Sku("ALE", "Ale", 12, 10, 8, 20, units_per_case=12, cases_per_pallet=10)
    demand = lines_to_cases([OrderLine(sku, 30)])[0]
    assert demand.case_count == 2
    assert demand.leftover_units == 6
    assert not any("do not fill a case" in note for note in demand.warnings)
