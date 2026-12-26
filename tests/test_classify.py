"""Prototype density table and class boundaries."""

from palletquote.packing.classify import (
    VALID_CLASSES,
    _DENSITY_TABLE,
    density_pcf,
    freight_class,
    suggest_class,
)


def test_density_table_matches_prototype():
    assert VALID_CLASSES == [
        "50", "55", "60", "65", "70", "77.5", "85", "92.5", "100", "110",
        "125", "150", "175", "200", "250", "300", "400", "500",
    ]
    assert _DENSITY_TABLE == [
        (50, "50"), (35, "55"), (30, "60"), (22.5, "65"), (15, "70"),
        (13.5, "77.5"), (12, "85"), (10.5, "92.5"), (9, "100"), (8, "110"),
        (7, "125"), (6, "150"), (5, "175"), (4, "200"), (3, "250"),
        (2, "300"), (1, "400"), (0, "500"),
    ]


def test_density_just_above_50_is_class_50():
    assert suggest_class(50.0001, 12, 12, 12) == "50"


def test_density_just_above_35_is_class_55():
    assert suggest_class(35.0001, 12, 12, 12) == "55"


def test_density_just_above_22_5_is_class_65():
    assert suggest_class(22.5001, 12, 12, 12) == "65"


def test_density_under_1_is_class_500():
    assert density_pcf(0.5, 12, 12, 12) == 0.5
    assert suggest_class(0.5, 12, 12, 12) == "500"
    assert suggest_class(0.9999, 12, 12, 12) == "500"


def test_missing_or_zero_dimensions_have_no_class():
    assert suggest_class(None, 12, 12, 12) is None
    assert suggest_class(10, None, 12, 12) is None
    assert suggest_class(10, 12, 0, 12) is None
    assert suggest_class(0, 12, 12, 12) is None
    assert freight_class(0, 12, 12, 12, nmfc_override="70") is None


def test_nmfc_override_replaces_density_when_weight_is_present():
    assert suggest_class(80, 12, 12, 12) == "50"
    assert freight_class(80, 12, 12, 12, nmfc_override="100") == "100"
