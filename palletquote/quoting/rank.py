"""Filter carrier offers, apply markup, and pick three distinct quotes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from palletquote.models import Quote, RankPrefs

# Neutral score on the injected 1-5 scale when a carrier is absent from it.
NEUTRAL_RELIABILITY = 3.0


def markup_for(carrier_cost: float) -> float:
    """Dollars added to carrier cost.

    Under 150 → 78. 150–250 → 90. 250–400 → 112. 400–800 → 152.
    800–1500 → 262, with 1500 included. Above 1500 → 379.
    The boundary belongs to the tier that starts there, except 1500.
    """

    if carrier_cost < 150:
        return 78
    if carrier_cost < 250:
        return 90
    if carrier_cost < 400:
        return 112
    if carrier_cost < 800:
        return 152
    if carrier_cost <= 1500:
        return 262
    return 379


@dataclass(frozen=True, slots=True)
class RankedPick:
    role: str
    quote: Quote


@dataclass(frozen=True, slots=True)
class RankResult:
    """``considered`` is every offer that passed the filters, with markup and customer
    price applied, in the order given. ``balance_scores`` maps each of those carriers
    to its best-balance score (0 to 1), so a screen can explain the third pick."""

    picks: tuple[RankedPick, ...]
    dropped: tuple[tuple[str, str], ...]
    flags: tuple[str, ...]
    considered: tuple[Quote, ...] = ()
    balance_scores: tuple[tuple[str, float], ...] = ()


def rank_quotes(
    quotes: Sequence[Quote],
    prefs: RankPrefs | None = None,
    reliability: Mapping[str, float] | None = None,
) -> RankResult:
    """Return up to three distinct quotes: cheapest, fastest, best balance.

    Filters run first. A carrier that would win a second slot keeps the
    earlier role, and the next distinct carrier fills the open slot.
    """

    prefs = prefs or RankPrefs()
    reliability = reliability or {}
    kept: list[Quote] = []
    dropped: list[tuple[str, str]] = []
    flags: list[str] = []
    excluded = set(prefs.excluded_carriers)
    required = set(prefs.required_accessorials)

    for quote in quotes:
        reason = _reject_reason(quote, excluded, required)
        if reason is not None:
            dropped.append((quote.carrier, reason))
            continue
        score, missing = _reliability(quote.carrier, reliability)
        if missing:
            flags.append(f"reliability unknown for {quote.carrier}; scored neutral {NEUTRAL_RELIABILITY:g}")
        markup = markup_for(quote.carrier_cost)
        kept.append(
            replace(
                quote,
                customer_price=quote.carrier_cost + markup,
                markup=markup,
                reliability=score,
                reliability_missing=missing,
            )
        )

    priced = _with_balance(kept, prefs)
    used: set[str] = set()
    picks: list[RankedPick] = []
    _take(picks, used, _cheapest(priced, prefs.reliability_floor), "cheapest")
    _take(picks, used, _fastest(priced), "fastest")
    _take(picks, used, _balance(priced), "best_balance")
    return RankResult(
        picks=tuple(picks),
        dropped=tuple(dropped),
        flags=tuple(flags),
        considered=tuple(kept),
        balance_scores=tuple((quote.carrier, round(score, 6)) for quote, score in priced),
    )


def _reject_reason(quote: Quote, excluded: set[str], required: set[str]) -> str | None:
    if quote.carrier in excluded:
        return "carrier excluded"
    capabilities = set(quote.capabilities or ())
    missing = [name for name in sorted(required) if name not in capabilities]
    if missing:
        return "cannot serve " + ", ".join(missing)
    if quote.delivery_days is None:
        return "no delivery estimate"
    return None


def _reliability(carrier: str, table: Mapping[str, float]) -> tuple[float, bool]:
    if carrier not in table:
        return NEUTRAL_RELIABILITY, True
    return float(table[carrier]), False


def _with_balance(quotes: Sequence[Quote], prefs: RankPrefs) -> list[tuple[Quote, float]]:
    if not quotes:
        return []
    costs = [float(quote.customer_price) for quote in quotes]
    days = [float(quote.delivery_days) for quote in quotes]
    scores = [float(quote.reliability) for quote in quotes]
    cost_norm = _invert(_span(costs))
    speed_norm = _invert(_span(days))
    reliability_norm = _span(scores)
    ranked: list[tuple[Quote, float]] = []
    for index, quote in enumerate(quotes):
        balance = (
            prefs.cost_weight * cost_norm[index]
            + prefs.speed_weight * speed_norm[index]
            + prefs.reliability_weight * reliability_norm[index]
        )
        ranked.append((quote, balance))
    return ranked


def _span(values: list[float]) -> list[float]:
    low, high = min(values), max(values)
    if high == low:
        return [1.0 for _ in values]
    return [(value - low) / (high - low) for value in values]


def _invert(values: list[float]) -> list[float]:
    return [1.0 - value for value in values]


def _cheapest(ranked: Sequence[tuple[Quote, float]], floor: float) -> list[Quote]:
    pool = [quote for quote, _ in ranked if quote.reliability is not None and quote.reliability >= floor]
    return sorted(pool, key=lambda quote: (quote.customer_price, quote.delivery_days, quote.carrier))


def _fastest(ranked: Sequence[tuple[Quote, float]]) -> list[Quote]:
    return sorted(
        (quote for quote, _ in ranked),
        key=lambda quote: (quote.delivery_days, quote.customer_price, quote.carrier),
    )


def _balance(ranked: Sequence[tuple[Quote, float]]) -> list[Quote]:
    return [quote for quote, _ in sorted(ranked, key=lambda pair: (-pair[1], pair[0].customer_price, pair[0].carrier))]


def _take(picks: list[RankedPick], used: set[str], ordered: Sequence[Quote], role: str) -> None:
    for quote in ordered:
        if quote.carrier in used:
            continue
        used.add(quote.carrier)
        picks.append(RankedPick(role=role, quote=quote))
        return
