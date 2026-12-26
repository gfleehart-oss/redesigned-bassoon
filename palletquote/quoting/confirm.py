"""Confirm a selected carrier's price by re-quoting until it holds steady.

Pure logic. The caller supplies ``fetch``, a function that asks the carrier
again and returns its current cost, and optionally ``sleep``. This module makes
no HTTP calls and never sleeps unless the caller passes a real ``sleep``.

A reading taken from a response in which any carrier was rate limited is not
trusted: the sandbox priced R&L about 25% high in exactly those responses. Such
readings are recorded but never count toward "steady" and never become the
final price.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from palletquote.quoting.rank import markup_for

CONFIRMED = "confirmed"
UNSTABLE = "unstable"
UNAVAILABLE = "unavailable"
THROTTLED = "throttled"


@dataclass(frozen=True)
class Reading:
    """One re-quote: the carrier's cost (None when it gave no rate) and the
    carriers that were rate limited in the same response."""

    cost: float | None
    throttled: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfirmResult:
    """``status`` is confirmed, unstable, throttled, or unavailable.

    ``final_cost`` is set only when confirmed, and is always a clean reading.
    ``costs`` holds every priced reading in order, ``clean_costs`` the trusted
    ones, ``discarded_costs`` those from throttled responses. ``reading_throttled``
    is one flag per cost, in the same order. ``tier_changed`` is True when the
    trusted readings would carry different markups.
    """

    status: str
    carrier: str
    costs: tuple[float, ...]
    final_cost: float | None
    tier_changed: bool
    notes: tuple[str, ...]
    clean_costs: tuple[float, ...] = ()
    discarded_costs: tuple[float, ...] = ()
    reading_throttled: tuple[bool, ...] = ()

    @property
    def confirmed(self) -> bool:
        return self.status == CONFIRMED


def _close(a: float, b: float, tolerance_pct: float) -> bool:
    return abs(a - b) <= max(abs(a), abs(b)) * tolerance_pct / 100.0 + 1e-9


def _as_reading(value: float | Reading | None) -> Reading:
    return value if isinstance(value, Reading) else Reading(None if value is None else float(value))


def confirm_quote(
    fetch: Callable[[], float | Reading | None],
    carrier: str,
    *,
    first: float | Reading | None = None,
    tolerance_pct: float = 1.0,
    stable_reads: int = 2,
    max_reads: int = 5,
    delays: Sequence[float] = (15.0,),
    sleep: Callable[[float], None] | None = None,
) -> ConfirmResult:
    """Re-quote until ``stable_reads`` consecutive clean readings agree within ``tolerance_pct``.

    ``first`` is a reading already in hand (the quote the sales team saw); it
    counts as the first read and costs no call. ``fetch`` may return a plain
    number (treated as clean), a ``Reading``, or None for no rate. ``delays[i]``
    seconds pass before call ``i`` (the last delay repeats); with ``sleep``
    left as None nothing waits. A throttled reading is kept for the record but
    skipped: it neither extends nor breaks a streak. A missing rate restarts the
    streak. Up to ``max_reads`` reads are made.

    The result is confirmed with a clean final cost; throttled when throttled
    responses kept it from getting two clean readings; unstable when clean
    readings disagree; unavailable when no price ever came back.
    """

    if stable_reads < 1 or max_reads < stable_reads:
        raise ValueError("need 1 <= stable_reads <= max_reads")
    priced: list[float] = []
    throttled_flags: list[bool] = []
    clean: list[float] = []
    discarded: list[float] = []
    notes: list[str] = []
    streak = 0
    attempts = 0
    calls = 0

    def take(reading: Reading, label: str) -> None:
        nonlocal streak
        if reading.cost is None:
            notes.append(f"{carrier}: no rate on {label}")
            streak = 0
            return
        cost = float(reading.cost)
        priced.append(cost)
        throttled_flags.append(bool(reading.throttled))
        if reading.throttled:
            discarded.append(cost)
            return
        streak = streak + 1 if clean and streak and _close(clean[-1], cost, tolerance_pct) else 1
        clean.append(cost)

    if first is not None:
        attempts = 1
        take(_as_reading(first), "the first read")
    while streak < stable_reads and attempts < max_reads:
        if delays and sleep is not None:
            sleep(float(delays[min(calls, len(delays) - 1)]))
        calls += 1
        attempts += 1
        take(_as_reading(fetch()), f"re-quote {calls}")

    tier_changed = len({markup_for(cost) for cost in clean}) > 1
    if discarded:
        notes.append(
            f"{carrier}: {len(discarded)} reading(s) came from throttled responses and were not counted "
            f"({_spread(discarded)})"
        )
    common = dict(
        clean_costs=tuple(clean),
        discarded_costs=tuple(discarded),
        reading_throttled=tuple(throttled_flags),
    )
    if streak >= stable_reads:
        if len(clean) > stable_reads:
            notes.append(f"{carrier}: price moved before it held ({_spread(clean)})")
        return ConfirmResult(CONFIRMED, carrier, tuple(priced), clean[-1], tier_changed, tuple(notes), **common)
    if not priced:
        notes.append(f"{carrier}: no price on any of {attempts} read(s)")
        return ConfirmResult(UNAVAILABLE, carrier, (), None, False, tuple(notes), **common)
    if discarded and len(clean) < 2:
        notes.append(f"{carrier}: only {len(clean)} clean reading(s) in {attempts}; retry after a pause")
        return ConfirmResult(THROTTLED, carrier, tuple(priced), None, tier_changed, tuple(notes), **common)
    notes.append(f"{carrier}: price did not hold steady in {attempts} read(s) ({_spread(clean)})")
    return ConfirmResult(UNSTABLE, carrier, tuple(priced), None, tier_changed, tuple(notes), **common)


def _spread(costs: Sequence[float]) -> str:
    return ", ".join(f"{cost:.2f}" for cost in costs)
