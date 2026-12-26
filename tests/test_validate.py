"""Validator catches height, weight, support, stackability, upright, and fragile."""

from palletquote.models import Limits, Pallet, PlacedItem
from palletquote.packing.validate import validate_pallet


def _item(**overrides) -> PlacedItem:
    values = dict(
        sku="S",
        x_in=0.0,
        y_in=0.0,
        z_in=0.0,
        length_in=10.0,
        width_in=10.0,
        height_in=10.0,
        weight_lb=10.0,
        upright_only=False,
        fragile=False,
        stackable=True,
        kind="case",
        case_count=1,
        case_length_in=10.0,
        case_width_in=10.0,
        case_height_in=10.0,
        cases_per_layer=1,
        original_length_in=10.0,
        original_width_in=10.0,
        original_height_in=10.0,
    )
    values.update(overrides)
    return PlacedItem(**values)


def _pallet(items, *, height=20.0, weight=20.0) -> Pallet:
    return Pallet(
        length_in=48,
        width_in=40,
        height_in=height,
        weight_lb=weight,
        freight_class="100",
        handling_unit="pallet",
        items=tuple(items),
    )


def test_height_and_weight_limits():
    messages = validate_pallet(_pallet((_item(),), height=100, weight=3000), Limits(), height_limit=92)
    assert any(message.startswith("height:") for message in messages)
    assert any(message.startswith("weight:") for message in messages)


def test_support_ratio_flags_overhang():
    base = _item(length_in=10, width_in=10, height_in=10, original_length_in=10, original_width_in=10)
    top = _item(sku="T", x_in=8, z_in=10, length_in=10, width_in=10)
    messages = validate_pallet(_pallet((base, top)), Limits(support_ratio=1), height_limit=84)
    assert any(message.startswith("support:") and "support ratio" in message for message in messages)


def test_non_stackable_base_is_flagged():
    base = _item(stackable=False)
    top = _item(sku="T", z_in=10)
    messages = validate_pallet(_pallet((base, top)), height_limit=84)
    assert any(message.startswith("stackability:") for message in messages)


def test_upright_item_must_keep_its_orientation():
    rotated = _item(
        length_in=10,
        width_in=10,
        height_in=30,
        upright_only=True,
        original_length_in=30,
        original_width_in=10,
        original_height_in=10,
    )
    messages = validate_pallet(_pallet((rotated,), height=30, weight=10), height_limit=84)
    assert any(message.startswith("upright:") for message in messages)


def test_heavy_item_on_fragile_is_flagged():
    base = _item(sku="F", length_in=20, width_in=20, weight_lb=5, fragile=True, original_length_in=20, original_width_in=20)
    top = _item(sku="H", z_in=10, weight_lb=40)
    messages = validate_pallet(_pallet((base, top), weight=45), height_limit=84)
    assert any(message.startswith("fragile:") for message in messages)


def test_yaw_may_swap_length_and_width_but_not_tip():
    swapped = _item(length_in=20, width_in=10, original_length_in=10, original_width_in=20, orientation="yaw_only")
    tipped = _item(height_in=20, original_height_in=10, orientation="yaw_only")
    assert validate_pallet(_pallet((swapped,), height=10, weight=10), height_limit=84) == ()
    messages = validate_pallet(_pallet((tipped,), height=20, weight=10), height_limit=84)
    assert any(message.startswith("upright:") and "tipped" in message for message in messages)


def test_heavy_below_fragile_is_allowed():
    base = _item(sku="H", length_in=20, width_in=20, weight_lb=40, original_length_in=20, original_width_in=20)
    top = _item(sku="F", z_in=10, weight_lb=5, fragile=True)
    messages = validate_pallet(_pallet((base, top), weight=45), height_limit=84)
    assert not any(message.startswith("fragile:") for message in messages)
