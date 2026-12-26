#!/usr/bin/env python3
"""Run palletquote plans against the Priority1 v2 LTL sandbox.

Dev harness only. The palletquote package makes no HTTP calls and this script
is not part of it. It builds plans for a few synthetic orders, turns each
plan's rate handoff into a Priority1 rate request, optionally sends it, and
ranks what comes back with palletquote's own ``rank_quotes``.

The API key is read from the P1_API_KEY environment variable and is never
printed or written anywhere. Use --dry-run to see the exact requests without
sending anything.

    export P1_API_KEY=...            # sandbox key from Priority1
    python3 scripts/priority1_sandbox.py --origin-zip 00000 --dest-zip 00000 --dry-run
    python3 scripts/priority1_sandbox.py --origin-zip ... --dest-zip ... --check-class
    python3 scripts/priority1_sandbox.py ... --accessorial LGPU --charges   # see each charge line
    python3 scripts/priority1_sandbox.py ... --all-offers --delay 2         # every offer; 2 s between calls
    python3 scripts/priority1_sandbox.py ... --confirm                      # re-quote the cheapest pick until steady
    python3 scripts/priority1_sandbox.py ... --probe --scenario full        # re-quote at 5,10,20,40,60 s; log throttling

Endpoints used (Priority1 API v2, header ``X-API-KEY``):
    POST /v2/ltl/quotes/rates
    POST /v2/ltl/quotes/suggestedclass
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from palletquote import OrderLine, Quote, Sku, Reading, build_plans, confirm_quote, markup_for, rank_quotes  # noqa: E402
from integrations.priority1 import (  # noqa: E402,F401
    CLASS_PATH,
    DEFAULT_BASE_URL,
    DESCRIPTION,
    KEY_VAR,
    RATES_PATH,
    THROTTLE_WORDS,
    _up,
    carrier_cost,
    charges_by_quote,
    class_mismatches,
    class_requests,
    items_from_handoff,
    next_business_day,
    post,
    quotes_from_response,
    rate_request,
    short_reason,
    throttled_carriers,
)



# --- request building ---------------------------------------------------------












# --- response handling --------------------------------------------------------








def offer_lines(quotes: list[Quote], picks) -> list[str]:
    """Every offer, cheapest carrier cost first, marking the ones that became picks."""

    roles: dict[str, list[str]] = {}
    for pick in picks:
        roles.setdefault(pick.quote.carrier, []).append(pick.role)
    lines = []
    for q in sorted(quotes, key=lambda item: (item.carrier_cost, item.carrier)):
        days = "?" if q.delivery_days is None else str(q.delivery_days)
        mark = ", ".join(roles.get(q.carrier, []))
        markup = markup_for(q.carrier_cost)
        lines.append(
            f"   {q.carrier:28} cost {q.carrier_cost:9.2f} + markup {markup:g} "
            f"= {q.carrier_cost + markup:9.2f}  {days:>2} day(s)" + (f"  <- {mark}" if mark else "")
        )
    return lines


class Pacer:
    """Waits ``delay`` seconds between calls, never before the first one."""

    def __init__(self, delay: float = 0.0):
        self.delay = max(0.0, delay)
        self._started = False

    def wait(self) -> None:
        if self._started and self.delay:
            time.sleep(self.delay)
        self._started = True




DEFAULT_PROBE_OFFSETS = (5.0, 10.0, 20.0, 40.0, 60.0)




def parse_offsets(text: str) -> tuple[float, ...]:
    """``"5,10,20"`` -> (5.0, 10.0, 20.0); must be positive and strictly increasing."""

    try:
        values = tuple(float(part) for part in text.split(",") if part.strip())
    except ValueError:
        raise ValueError(f"not a list of seconds: {text!r}") from None
    if not values or values[0] <= 0 or any(b <= a for a, b in zip(values, values[1:])):
        raise ValueError("offsets must be positive and strictly increasing, e.g. 5,10,20")
    return values


def probe_lines(carrier: str, readings) -> list[str]:
    """``readings`` are ``(seconds since the first read, cost or None, throttled carriers)``."""

    lines = [f"   probe {carrier}: cost and throttled carriers at each re-quote"]
    for elapsed, cost, throttled in readings:
        shown = "no rate" if cost is None else f"{cost:9.2f}"
        lines.append(f"     t={elapsed:5.1f}s  {shown}  throttled: {', '.join(throttled) or 'none'}")
    for label, wanted in (("clean responses", False), ("throttled responses", True)):
        costs = [cost for _, cost, throttled in readings if cost is not None and bool(throttled) == wanted]
        if costs:
            lines.append(f"   {label}: {min(costs):.2f} to {max(costs):.2f} ({len(costs)} reading(s))")
    priced = [cost for _, cost, _ in readings if cost is not None]
    tiers = sorted({markup_for(cost) for cost in priced})
    if len(tiers) > 1:
        lines.append(f"   ** readings fall in {len(tiers)} markup tiers: {', '.join(f'{t:g}' for t in tiers)} **")
    return lines


def confirm_lines(result) -> list[str]:
    """One summary line, then any notes, for a ConfirmResult. ``*`` marks a throttled reading."""

    flags = tuple(getattr(result, "reading_throttled", ()))
    shown = []
    for index, cost in enumerate(result.costs):
        mark = "*" if index < len(flags) and flags[index] else ""
        shown.append(f"{cost:.2f}{mark}")
    readings = ", ".join(shown) or "none"
    head = f"   confirm {result.carrier}: {result.status.upper()} (readings: {readings})"
    if result.confirmed:
        head += f" -> final cost {result.final_cost:.2f}, markup {markup_for(result.final_cost):g}"
    elif result.status == "throttled":
        head += " -> NO PRICE: retry after a pause; do not quote from a throttled response"
    if result.tier_changed:
        head += "  ** trusted readings fall in different markup tiers **"
    lines = [head]
    if result.discarded_costs:
        lines.append("     * = from a response where a carrier was rate limited; not counted")
    return lines + [f"     {note}" for note in result.notes]




# --- http ---------------------------------------------------------------------




# --- scenarios ----------------------------------------------------------------


def _scenarios() -> dict[str, list[OrderLine]]:
    cans = Sku("CAN24", "24-pack cans", 16, 12, 8, 24, cases_per_pallet=54, cases_per_layer=9, rigidity="soft")
    cans_by_unit = Sku(
        "CAN24U", "24-pack cans", 16, 12, 8, 24, units_per_case=24, cases_per_pallet=54, cases_per_layer=9, rigidity="soft"
    )
    grain = Sku("GRAIN", "Specialty grain, 55 lb bag", 22, 14, 6, 55, cases_per_pallet=40, cases_per_layer=4)
    return {
        "full": [OrderLine(cans, 54)],
        "mixed": [OrderLine(cans, 20), OrderLine(grain, 10)],
        "stray": [OrderLine(cans_by_unit, 24 * 20 + 7)],
    }


# --- main ---------------------------------------------------------------------


def review_lines(review) -> list[str]:
    """What a salesperson would be asked when the compact plan has a stacking issue."""

    if not review.required:
        return []
    lines = ["   STACKING REVIEW: a person must choose a plan before this order is quoted"]
    for issue in review.issues:
        lines.append(f"     [{issue.level}] {issue.message}")
    for option in review.options:
        mark = "  <- recommended" if option.recommended else ""
        lines.append(
            f"     {option.plan:8} {option.pallets} pallet(s), {option.weight_lb:g} lb, "
            f"{option.violations} violation(s): {option.label}{mark}"
        )
    return lines


def _plan_handoffs(bundle):
    seen, plans = [], []
    for plan in (bundle.compact, bundle.safe, bundle.split):
        key = tuple(plan.handoff)
        if not plan.handoff or key in seen:
            continue
        seen.append(key)
        plans.append(plan)
    return plans


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--origin-zip", required=True)
    parser.add_argument("--dest-zip", required=True)
    parser.add_argument("--scenario", action="append", choices=sorted(_scenarios()), help="default: all")
    parser.add_argument("--accessorial", action="append", default=[], metavar="CODE", help="Priority1 code, e.g. LGPU")
    parser.add_argument("--pickup", help="YYYY-MM-DD; default next business day")
    parser.add_argument("--base-url", default=os.environ.get("P1_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--check-class", action="store_true", help="compare our class with Priority1 suggestedclass")
    parser.add_argument("--charges", action="store_true", help="show the charge lines behind each pick")
    parser.add_argument("--all-offers", action="store_true", help="list every carrier offer, not just the picks")
    parser.add_argument("--delay", type=float, default=0.0, metavar="SECONDS", help="wait between API calls (ABF throttles bursts)")
    parser.add_argument("--confirm", action="store_true", help="re-quote the cheapest pick until its price holds steady")
    parser.add_argument("--probe", action="store_true", help="re-quote the cheapest pick at fixed offsets and log throttling")
    parser.add_argument("--probe-offsets", default=",".join(f"{v:g}" for v in DEFAULT_PROBE_OFFSETS), metavar="SECONDS", help="comma list, seconds after the first read")
    parser.add_argument("--dry-run", action="store_true", help="print the requests; send nothing")
    args = parser.parse_args(argv)

    key = os.environ.get(KEY_VAR, "")
    if not key and not args.dry_run:
        print(f"{KEY_VAR} is not set. Export the sandbox key, or use --dry-run.", file=sys.stderr)
        return 2
    try:
        offsets = parse_offsets(args.probe_offsets)
    except ValueError as error:
        parser.error(str(error))
    pickup = date.fromisoformat(args.pickup) if args.pickup else next_business_day()
    orders = _scenarios()
    pacer = Pacer(args.delay)

    for name in args.scenario or list(orders):
        bundle = build_plans(orders[name])
        print(f"\n=== {name} " + "=" * (60 - len(name)))
        if bundle.rejected:
            print("rejected:", *bundle.missing_data, *bundle.input_errors, sep="\n  ")
            continue
        if bundle.needs_stacking_decision:
            print(*review_lines(bundle.stacking_review), sep="\n")
        for plan in _plan_handoffs(bundle):
            weight = sum(record.weight_lb for record in plan.handoff)
            print(f"\n-- {plan.name}: {len(plan.handoff)} pallet(s), {weight:g} lb, violations: {len(plan.violations)}")
            request = rate_request(plan.handoff, args.origin_zip, args.dest_zip, pickup, args.accessorial)
            if args.dry_run:
                print(json.dumps(request, indent=2))
                if args.check_class:
                    print(json.dumps(class_requests(plan.handoff), indent=2))
                continue
            if args.probe:
                _probe(args.base_url, key, request, offsets)
                break
            _run_live(args.base_url, key, plan, request, args.check_class, args.charges, args.all_offers, pacer, args.confirm)
    return 0


def _probe(base_url, key, request, offsets) -> None:
    """Re-send one request at ``offsets`` seconds after the first and log what comes back."""

    start = time.monotonic()
    status, body = post(base_url, RATES_PATH, key, request)
    if status != 200 or not isinstance(body, dict):
        print(f"   rates: HTTP {status}: {json.dumps(body)[:300]}")
        return
    quotes, _ = quotes_from_response(body)
    result = rank_quotes(quotes)
    if not result.picks:
        print("   probe: no priced offers to follow")
        return
    carrier = result.picks[0].quote.carrier
    readings = [(0.0, carrier_cost(body, carrier), throttled_carriers(body))]
    for offset in offsets:
        wait = offset - (time.monotonic() - start)
        if wait > 0:
            time.sleep(wait)
        sent = time.monotonic() - start
        again_status, again = post(base_url, RATES_PATH, key, request)
        cost = carrier_cost(again, carrier) if again_status == 200 else None
        readings.append((sent, cost, throttled_carriers(again)))
    print(*probe_lines(carrier, readings), sep="\n")


def _run_live(base_url, key, plan, request, check_class, show_charges=False, all_offers=False, pacer=None, confirm=False) -> None:
    pacer = pacer or Pacer()
    pacer.wait()
    status, body = post(base_url, RATES_PATH, key, request)
    if status != 200 or not isinstance(body, dict):
        print(f"   rates: HTTP {status}: {json.dumps(body)[:300]}")
        return
    quotes, notes = quotes_from_response(body)
    for note in notes:
        print("   note:", note)
    limited = throttled_carriers(body)
    if limited:
        print(f"   WARNING: {', '.join(limited)} rate limited; other carriers' prices in this response may be too high")
    result = rank_quotes(quotes)
    charges = charges_by_quote(body) if show_charges else {}
    print(f"   {len(quotes)} carrier offer(s)")
    for pick in result.picks:
        q = pick.quote
        print(
            f"   {pick.role:13} {q.carrier:28} cost {q.carrier_cost:9.2f} + markup {q.markup:g} "
            f"= {q.customer_price:9.2f}  {q.delivery_days} day(s)"
        )
        if show_charges:
            lines = charges.get((q.carrier, q.carrier_cost))
            if not lines:
                print("                 (no charge lines in the response)")
            for code, description, amount in lines or []:
                print(f"                 {amount:9.2f}  {code:6} {description}")
    if all_offers:
        print("   all offers:")
        print(*offer_lines(quotes, result.picks), sep="\n")
    if confirm and result.picks:
        chosen = result.picks[0].quote

        def fetch():
            again_status, again = post(base_url, RATES_PATH, key, request)
            if again_status != 200:
                return Reading(None)
            return Reading(carrier_cost(again, chosen.carrier), throttled_carriers(again))

        first = Reading(chosen.carrier_cost, throttled_carriers(body))
        outcome = confirm_quote(fetch, chosen.carrier, first=first, sleep=time.sleep)
        print(*confirm_lines(outcome), sep="\n")
    if check_class:
        suggested = []
        for item in class_requests(plan.handoff):
            pacer.wait()
            code, answer = post(base_url, CLASS_PATH, key, item)
            suggested.append(answer.get("suggestedClass") if code == 200 and isinstance(answer, dict) else None)
        diffs = class_mismatches(plan.handoff, suggested)
        missing = sum(value is None for value in suggested)
        if missing:
            print(f"   class check: incomplete; no class returned for {missing} pallet(s)")
        else:
            print("   class check:", "all match Priority1" if not diffs else "")
        for line in diffs:
            print("     ", line)


if __name__ == "__main__":
    sys.exit(main())
