"""LTL cans quote on the elongated pallet, 5.5 in taller than the SKU stack."""

from dataclasses import replace
from datetime import date

import pytest

from integrations.priority1 import rate_request
from palletquote.models import OrderLine, Sku
from palletquote.packing.plans import build_plans

# Published 16 oz cans are 56 x 44 x 64 in. The dimension row stays 64.
PUBLISHED_HEIGHT_IN = 64.0
QUOTE_EXTRA_IN = 5.5


def _can(**overrides) -> Sku:
    values = dict(
        sku="CN23SV-16OZ",
        name="16oz can silver",
        length_in=56.0,
        width_in=44.0,
        height_in=PUBLISHED_HEIGHT_IN,
        weight_lb=300.0,
        cases_per_pallet=1,
        cases_per_layer=1,
        pallet_length_in=56.0,
        pallet_width_in=44.0,
        nmfc_class="250",
    )
    values.update(overrides)
    return Sku(**values)


def test_dunnage_is_not_added_to_a_can_pallet():
    """FRAME, PALLET, and SLIP are already in the published can weight."""

    dunnage = Sku("CN23-PALLET", "Dunnage-Pallet-Ardagh", 48, 40, 6, 40)
    frame = Sku("CN23-FRAME", "Dunnage-Frame", None, None, None, None)
    bundle = build_plans([OrderLine(_can(), 1), OrderLine(dunnage, 2), OrderLine(frame, 1)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 1
    assert bundle.compact.pallets[0].weight_lb == 300
    assert bundle.compact.pallets[0].height_in == 69.5
    assert {item.sku for item in bundle.compact.pallets[0].items} == {"CN23SV-16OZ"}
    notes = " ".join(bundle.compact.warnings)
    assert "CN23-PALLET ignored" in notes and "CN23-FRAME ignored" in notes


def test_can_ends_sit_on_a_half_pallet_without_a_second_extra():
    half = _can(name="16 oz (2HP)", height_in=50, weight_lb=200)
    ends = Sku(
        "CN23SV-202LOE", "202 ends", 12, 10, 6, 8,
        cases_per_pallet=40, cases_per_layer=10,
    )
    bundle = build_plans([OrderLine(half, 1), OrderLine(ends, 2)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 1
    pallet = bundle.compact.pallets[0]
    assert pallet.handling_unit == "half_pallet"
    assert pallet.pallet_type == "can"
    assert {item.sku for item in pallet.items} == {"CN23SV-16OZ", "CN23SV-202LOE"}
    assert pallet.height_in == 50 + 6 + 5.5
    assert pallet.weight_lb == 200 + 16

    alone = build_plans([OrderLine(ends, 2)])
    assert alone.compact.pallets[0].pallet_type == "standard"
    assert alone.compact.pallets[0].height_in == 6
    assert not any("extra 5.5 in" in note for note in alone.compact.warnings)

    own_can = Sku(
        "CN23SV-202LOE", "202 ends", 56, 44, 8, 40,
        cases_per_pallet=1, cases_per_layer=1, pallet_length_in=56, pallet_width_in=44,
    )
    billed = build_plans([OrderLine(own_can, 1)])
    assert billed.compact.pallets[0].height_in == 8 + 5.5
    assert billed.compact.pallets[0].pallet_type == "can"

    missing = Sku("CN23SV-202LOE", "202 ends")
    flagged = build_plans([OrderLine(half, 1), OrderLine(missing, 624)])
    assert flagged.rejected
    assert flagged.compact.handoff == ()
    assert any("CN23SV-202LOE" in note and "missing" in note for note in flagged.missing_data)


def test_leftover_sleeves_pack_with_other_cases_when_the_can_pallet_is_full():
    """A sleeve that does not fit on the can pallet does not start a pallet of its own."""

    half = _can(name="16 oz (2HP)", height_in=86, weight_lb=200)
    small = Sku("BOX", "small case", 12, 10, 8, 10, cases_per_pallet=10, cases_per_layer=5)
    ends = Sku(
        "CN23SV-202LOE", "202 ends", 12, 10, 6, 8,
        cases_per_pallet=40, cases_per_layer=10,
    )
    bundle = build_plans([OrderLine(half, 1), OrderLine(small, 1), OrderLine(ends, 1)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 2
    can = next(pallet for pallet in bundle.compact.pallets if pallet.pallet_type == "can")
    mixed = next(pallet for pallet in bundle.compact.pallets if pallet.pallet_type != "can")
    assert {item.sku for item in can.items} == {"CN23SV-16OZ"}
    assert {item.sku for item in mixed.items} == {"BOX", "CN23SV-202LOE"}
    assert can.height_in == 86 + 5.5
    assert all(record.weight_lb != 8 for record in bundle.compact.handoff)


def test_full_pallets_of_ends_stay_whole():
    """cases_per_pallet still forms a full pallet. Only the remainder can sit on a half pallet."""

    ends = Sku(
        "CN23SV-202LOE", "202 ends", 12, 10, 6, 8,
        cases_per_pallet=4, cases_per_layer=2,
    )
    half = _can(name="16 oz (2HP)", height_in=50, weight_lb=200)
    bundle = build_plans([OrderLine(ends, 5), OrderLine(half, 1)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 2
    full = next(
        pallet for pallet in bundle.compact.pallets
        if any(item.kind == "full_pallet" and item.sku == "CN23SV-202LOE" for item in pallet.items)
    )
    assert full.pallet_type == "standard"
    assert full.height_in == 12
    assert full.items[0].case_count == 4
    assert not any("extra 5.5 in" in note for note in full.warnings)
    topped = next(pallet for pallet in bundle.compact.pallets if pallet.handling_unit == "half_pallet")
    assert topped.height_in == 50 + 6 + 5.5
    assert any(item.sku == "CN23SV-202LOE" and item.kind != "full_pallet" for item in topped.items)


def test_a_half_supported_sleeve_is_not_kept_or_rated():
    from palletquote.models import Limits, Pallet, PlacedItem
    from palletquote.packing.layers import Piece
    from palletquote.packing.plans import _end_on_half_can, _handoff
    from palletquote.packing.validate import covered_fraction, validate_pallet

    def placed(**kwargs):
        values = dict(
            sku="CN23SV-16OZ", x_in=0.0, y_in=0.0, z_in=0.0, length_in=40.0, width_in=44.0,
            height_in=50.0, weight_lb=200.0, upright_only=False, fragile=False, stackable=True,
            kind="full_pallet", case_count=1, case_length_in=40.0, case_width_in=44.0,
            case_height_in=50.0, cases_per_layer=1, original_length_in=40.0, original_width_in=44.0,
            original_height_in=50.0,
        )
        values.update(kwargs)
        return PlacedItem(**values)

    pallet = Pallet(
        length_in=56.0, width_in=44.0, height_in=55.5, weight_lb=200.0, freight_class="250",
        handling_unit="half_pallet", items=(placed(),),
    )
    wide = Sku("CN23SV-202LOE", "202 ends", 50, 20, 6, 8, orientation="fixed")
    wide_piece = Piece(
        sku=wide, kind="case", case_count=1, length_in=50, width_in=20, height_in=6, weight_lb=8,
        pallet_length_in=48, pallet_width_in=40, cases_per_layer=1,
        case_length_in=50, case_width_in=20, case_height_in=6,
    )
    assert covered_fraction(0, 0, 50, 20, [(0, 0, 40, 44)]) < 1
    assert _end_on_half_can(pallet, wide_piece, 84, Limits(), False) is None
    assert _handoff((pallet,), ())[0].weight_lb == 200
    assert {item.sku for item in pallet.items} == {"CN23SV-16OZ"}

    offset = replace(pallet, items=(placed(x_in=20.0, length_in=30.0, original_length_in=30.0, case_length_in=30.0),))
    sleeve = Sku("CN23SV-202LOE", "202 ends", 24, 40, 6, 8, orientation="fixed")
    sleeve_piece = replace(
        wide_piece, sku=sleeve, length_in=24, width_in=40, case_length_in=24, case_width_in=40,
    )
    accepted = _end_on_half_can(offset, sleeve_piece, 84, Limits(), False)
    assert accepted is not None
    added = next(item for item in accepted.items if item.sku == "CN23SV-202LOE")
    assert added.x_in == 20
    assert covered_fraction(added.x_in, added.y_in, added.length_in, added.width_in, [(20, 0, 50, 44)]) == 1
    assert validate_pallet(accepted, Limits(), height_limit=92) == ()
    assert _handoff((accepted,), ())[0].weight_lb == 208


def test_a_sleeve_sits_on_a_partial_half_pallet_of_cans():
    """Leftover can layers are packed before the sleeve, so it can sit on them."""

    cans = Sku(
        "P16", "16 oz (2HP)", 50, 40, 30, 100,
        cases_per_pallet=4, cases_per_layer=1,
        pallet_length_in=56, pallet_width_in=44,
    )
    ends = Sku(
        "CN23SV-202LOE", "202 ends", 12, 10, 6, 8,
        cases_per_pallet=40, cases_per_layer=10,
    )
    bundle = build_plans([OrderLine(cans, 2), OrderLine(ends, 1)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 1
    pallet = bundle.compact.pallets[0]
    assert pallet.handling_unit == "half_pallet"
    assert pallet.pallet_type == "can"
    assert {item.sku for item in pallet.items} == {"P16", "CN23SV-202LOE"}
    sleeve = next(item for item in pallet.items if item.sku == "CN23SV-202LOE")
    assert sleeve.z_in == 60
    assert pallet.height_in == 60 + 6 + 5.5
    assert pallet.weight_lb == 208
    assert len(bundle.compact.handoff) == 1
    assert not any("support:" in note for note in bundle.compact.violations)


def test_a_can_pallet_quotes_5_5_in_taller_on_a_44_by_56_footprint():
    bundle = build_plans([OrderLine(_can(), 1)])
    assert not bundle.rejected
    pallet = bundle.compact.pallets[0]
    assert {pallet.length_in, pallet.width_in} == {44.0, 56.0}
    assert (pallet.length_in, pallet.width_in) == (56.0, 44.0)
    assert pallet.height_in == PUBLISHED_HEIGHT_IN + QUOTE_EXTRA_IN == 69.5
    assert pallet.items[0].height_in == PUBLISHED_HEIGHT_IN
    handoff = bundle.compact.handoff
    assert len(handoff) == 1
    assert {handoff[0].length_in, handoff[0].width_in} == {44.0, 56.0}
    assert handoff[0].height_in == 69.5
    assert handoff[0].weight_lb == 300
    assert handoff[0].freight_class == "250"
    assert any("extra 5.5 in" in note for note in bundle.compact.warnings)

    standard = Sku("BOX", "Box", 12, 10, 8, 20, cases_per_pallet=4, cases_per_layer=2)
    plain = build_plans([OrderLine(standard, 4)])
    assert (plain.compact.pallets[0].length_in, plain.compact.pallets[0].width_in) == (48, 40)
    assert plain.compact.pallets[0].height_in == 16
    assert plain.compact.handoff[0].height_in == 16
    assert not any("extra 5.5 in" in note for note in plain.compact.warnings)

    half = Sku("ALE16", "16 oz (2HP)", 12, 10, 8, 20, cases_per_pallet=8, cases_per_layer=4)
    halves = build_plans([OrderLine(half, 8)])
    assert (halves.compact.pallets[0].length_in, halves.compact.pallets[0].width_in) == (48, 20)
    assert halves.compact.pallets[0].height_in == 16
    assert halves.compact.pallets[0].handling_unit == "half_pallet"
    assert not any("extra 5.5 in" in note for note in halves.compact.warnings)

    other = Sku("LAGER", "lager (2HP)", 12, 10, 8, 20, cases_per_pallet=8, cases_per_layer=4)
    plain_half = build_plans([OrderLine(other, 8)])
    assert (plain_half.compact.pallets[0].length_in, plain_half.compact.pallets[0].width_in) == (48, 20)
    assert plain_half.compact.pallets[0].height_in == 16
    assert not any("extra 5.5 in" in note for note in plain_half.compact.warnings)


def test_both_caps_reserve_the_can_extra():
    """The quote cap is 84 in, so one full 16 oz can stays one pallet at 69.5.

    A can pallet may be stacked to 92 in in the safe plan too (Greg, 2026-12-14), so
    69.5 is rated there. Standard pallets keep the 64 in safe cap.
    """

    bundle = build_plans([OrderLine(_can(), 1)])
    quote = bundle.compact
    assert len(quote.pallets) == 1
    assert (quote.pallets[0].length_in, quote.pallets[0].width_in) == (56.0, 44.0)
    assert quote.pallets[0].height_in == 69.5
    assert quote.violations == ()
    assert quote.handoff[0].height_in == 69.5
    assert bundle.safe.handoff == quote.handoff
    assert bundle.safe.violations == ()

    # A stack over 92 in is still sliced.
    tall_layers = _can(height_in=45, weight_lb=150, cases_per_pallet=2, cases_per_layer=1)
    divided = build_plans([OrderLine(tall_layers, 2)])
    assert [pallet.height_in for pallet in divided.safe.pallets] == [50.5, 50.5]
    assert divided.safe.violations == ()

    standard = Sku("BOX", "Box", 48, 40, 30, 20, cases_per_pallet=10, cases_per_layer=1)
    plain = build_plans([OrderLine(standard, 2)])
    assert len(plain.compact.pallets) == 1
    assert plain.compact.pallets[0].height_in == 60
    assert len(plain.safe.pallets) == 1
    assert plain.safe.pallets[0].height_in == 60
    assert (plain.safe.pallets[0].length_in, plain.safe.pallets[0].width_in) == (48, 40)


def test_can_half_pallets_of_any_size_skip_the_safe_cap():
    """A half pallet of 12 oz or 16 oz cans stays one pallet on 44x56.

    The safe plan does not slice it, and it does not call 65.5 in over 64.
    """

    for name in ("16 oz (2HP)", "12 oz (2HP)"):
        sku = Sku(
            name, name, 12, 10, 30, 40,
            cases_per_pallet=2, cases_per_layer=1,
            pallet_length_in=56, pallet_width_in=44,
        )
        bundle = build_plans([OrderLine(sku, 2)])
        for plan in (bundle.compact, bundle.safe):
            assert len(plan.pallets) == 1
            pallet = plan.pallets[0]
            assert {pallet.length_in, pallet.width_in} == {44.0, 56.0}
            assert pallet.height_in == 65.5
            assert pallet.handling_unit == "half_pallet"
            assert plan.handoff[0].height_in == 65.5
            assert plan.violations == ()
            assert not any("does not fit within the 64" in note for note in plan.warnings)

    # Two layers that do not fill the half pallet still stack past 64 in.
    # The case is too wide to sit beside another, so the only way to keep one
    # pallet is to ignore the safe cap.
    partial = Sku(
        "P16", "16 oz (2HP)", 50, 40, 30, 40,
        cases_per_pallet=4, cases_per_layer=1,
        pallet_length_in=56, pallet_width_in=44,
    )
    loose = build_plans([OrderLine(partial, 2)])
    assert [pallet.height_in for pallet in loose.safe.pallets] == [65.5]
    assert loose.safe.handoff[0].height_in == 65.5

    # A half pallet that is not cans is still held to 64 in on the 48x20 deck.
    lager = Sku("LAGER", "half pallet of lager", 12, 10, 40, 40, cases_per_pallet=2, cases_per_layer=1)
    kegs = build_plans([OrderLine(lager, 2)])
    assert (kegs.compact.pallets[0].length_in, kegs.compact.pallets[0].width_in) == (48, 20)
    assert kegs.compact.pallets[0].height_in == 80
    assert [pallet.height_in for pallet in kegs.safe.pallets] == [40, 40]


def test_saved_pallet_size_wins_over_a_can_half_name():
    """An explicit 48x20 stays 48x20. A saved 56x44 still gets the 5.5 in."""

    saved = Sku(
        "ALE16", "16 oz (2HP)", 12, 10, 8, 20,
        cases_per_pallet=8, cases_per_layer=4,
        pallet_length_in=48, pallet_width_in=20,
    )
    bundle = build_plans([OrderLine(saved, 8)])
    pallet = bundle.compact.pallets[0]
    assert (pallet.length_in, pallet.width_in) == (48, 20)
    assert pallet.height_in == 16
    assert pallet.pallet_type is None
    assert not any("extra 5.5 in" in note for note in bundle.compact.warnings)

    wide = Sku(
        "ALE16", "16 oz (2HP)", 12, 10, 30, 40,
        cases_per_pallet=2, cases_per_layer=1,
        pallet_length_in=56, pallet_width_in=44,
    )
    quoted = build_plans([OrderLine(wide, 2)])
    assert (quoted.safe.pallets[0].length_in, quoted.safe.pallets[0].width_in) == (56, 44)
    assert quoted.safe.pallets[0].height_in == 65.5
    assert quoted.safe.handoff[0].height_in == 65.5
    assert quoted.safe.violations == ()


def test_a_can_half_above_the_upper_end_can_still_split():
    """Two 50 in layers bill at 105.5, past the 92 in upper end.

    The half pallet is not cut to 64 in. It splits at that upper end into two
    55.5 in pallets.
    """

    sku = Sku(
        "TALL", "16 oz (2HP)", 50, 40, 50, 40,
        cases_per_pallet=2, cases_per_layer=1,
        pallet_length_in=56, pallet_width_in=44,
    )
    bundle = build_plans([OrderLine(sku, 2)])
    assert [pallet.height_in for pallet in bundle.compact.pallets] == [105.5]
    assert bundle.compact.violations
    assert [pallet.height_in for pallet in bundle.safe.pallets] == [55.5, 55.5]
    assert [pallet.height_in for pallet in bundle.split.pallets] == [55.5, 55.5]
    assert bundle.safe.handoff and bundle.split.handoff
    assert not any("does not fit within the 64" in note for note in bundle.safe.warnings)
    for plan in (bundle.safe, bundle.split):
        assert all(pallet.height_in <= 92 for pallet in plan.pallets)


def test_a_can_stack_that_does_not_fit_does_not_rate_the_rest():
    """A can too tall for 92 in is not dropped while the other goods are rated.
    """

    # A can that bills over 92 in blocks a split that would otherwise drop it and quote the rest.
    light = Sku("LIGHT", "Light", 48, 40, 10, 10, cases_per_layer=1)
    heavy = Sku("HEAVY", "Heavy", 10, 10, 10, 100, cases_per_layer=1)
    tall = _can(height_in=90, weight_lb=300)
    mixed = build_plans([OrderLine(tall, 1), OrderLine(light, 1), OrderLine(heavy, 1)])
    assert any(pallet.height_in == 95.5 for pallet in mixed.compact.pallets)
    assert mixed.compact.handoff
    assert mixed.split.pallets == mixed.compact.pallets
    assert any(pallet.height_in == 95.5 for pallet in mixed.split.pallets)
    assert any("not rated in part" in note for note in mixed.split.warnings)
    assert mixed.safe.handoff == ()
    assert any("plan unavailable" in note for note in mixed.safe.warnings)
    assert rate_request(mixed.safe.handoff, "23005", "20164", date(2026, 11, 18))["items"] == []
    assert "safe" not in [option.plan for option in mixed.stacking_review.options]
    assert mixed.stacking_review.recommended == "compact"


def test_a_partial_can_pallet_gets_the_same_extra_height():
    sku = _can(
        length_in=12, width_in=10, height_in=8, weight_lb=20,
        cases_per_pallet=10, cases_per_layer=5, nmfc_class=None,
    )
    bundle = build_plans([OrderLine(sku, 5)])
    assert not bundle.rejected
    pallet = bundle.compact.pallets[0]
    assert {pallet.length_in, pallet.width_in} == {44.0, 56.0}
    assert pallet.height_in == 8 + QUOTE_EXTRA_IN
    assert bundle.compact.handoff[0].height_in == 13.5
    assert bundle.compact.handoff[0].freight_class


def test_missing_weight_still_rejects_a_can_pallet():
    bundle = build_plans([OrderLine(replace(_can(), weight_lb=None), 1)])
    assert bundle.rejected
    assert bundle.compact.pallets == ()
    assert bundle.compact.handoff == ()
    assert bundle.missing_data
    assert "300" not in " ".join(bundle.missing_data)
    assert "69.5" not in " ".join(bundle.missing_data)


@pytest.mark.parametrize(
    "code, per_sleeve, diameter",
    [("CN23SV-202LOE", 624, 2), ("CN24SV-300LOE", 384, 3), ("CN24SV-300LOE-WEBKIT of 384", 1, 3),
     ("CN27BK-202LOE500-BPANI", 500, 2), ("CN23SV-202LOE-WEBKIT of 624", 1, 2)],
)
def test_sleeves_ride_on_a_can_pallet_that_is_not_named_a_half_pallet(code, per_sleeve, diameter):
    """The saved can rows say nothing about a half pallet. The sleeves still add no pallet."""

    cans = _can(units_per_case=3112)
    ends = Sku(code, "can ends", 40, diameter, diameter, 3.5, units_per_case=per_sleeve)
    bundle = build_plans([OrderLine(cans, 3112), OrderLine(ends, per_sleeve * 4)])
    assert not bundle.rejected
    assert len(bundle.compact.pallets) == 1
    pallet = bundle.compact.pallets[0]
    assert pallet.pallet_type == "can"
    assert {item.sku for item in pallet.items} == {"CN23SV-16OZ", code}
    assert pallet.height_in == 64 + diameter + 5.5
    assert pallet.weight_lb == 300 + 4 * 3.5
    assert bundle.compact.violations == ()
