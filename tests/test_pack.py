"""Side-by-side placement uses extreme points and does not overlap."""

from palletquote.models import Limits, Sku
from palletquote.packing.layers import Piece
from palletquote.packing.pack import pack_pieces


def _case(code: str, length: float, width: float, height: float, weight: float) -> Piece:
    sku = Sku(code, code, length, width, height, weight)
    return Piece(
        sku=sku,
        kind="case",
        case_count=1,
        length_in=length,
        width_in=width,
        height_in=height,
        weight_lb=weight,
        pallet_length_in=48,
        pallet_width_in=40,
        cases_per_layer=1,
        case_length_in=length,
        case_width_in=width,
        case_height_in=height,
    )


def test_two_cases_sit_side_by_side_on_one_pallet():
    pallets = pack_pieces(
        [_case("A", 24, 20, 10, 10), _case("B", 24, 20, 10, 12)],
        height_cap=84,
        limits=Limits(),
    )
    assert len(pallets) == 1
    first, second = pallets[0].items
    assert first.z_in == 0 and second.z_in == 0
    separated = (
        first.x_in + first.length_in <= second.x_in
        or second.x_in + second.length_in <= first.x_in
        or first.y_in + first.width_in <= second.y_in
        or second.y_in + second.width_in <= first.y_in
    )
    assert separated
    assert pallets[0].weight_lb == 22
