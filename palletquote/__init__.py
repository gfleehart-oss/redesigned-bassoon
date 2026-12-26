"""Pallet planning and LTL quote ranking.

Planning turns order lines into pallet plans. Ranking chooses among carrier
offers that the caller already priced. This package does not make HTTP calls.
"""

from palletquote.models import (
    HandoffRecord,
    Limits,
    OrderLine,
    Pallet,
    PalletPlan,
    PlanBundle,
    Quote,
    RankPrefs,
    Sku,
    StackingDecisionRequired,
    StackingIssue,
    StackingOption,
    StackingReview,
)
from palletquote.packing.classify import VALID_CLASSES, density_pcf, suggest_class
from palletquote.packing.plans import build_plans
from palletquote.packing.repack import RepackSettings
from palletquote.quoting.confirm import ConfirmResult, Reading, confirm_quote
from palletquote.quoting.rank import markup_for, rank_quotes

__all__ = [
    "ConfirmResult",
    "HandoffRecord",
    "Limits",
    "OrderLine",
    "Pallet",
    "PalletPlan",
    "PlanBundle",
    "Quote",
    "RankPrefs",
    "Reading",
    "RepackSettings",
    "Sku",
    "StackingDecisionRequired",
    "StackingIssue",
    "StackingOption",
    "StackingReview",
    "VALID_CLASSES",
    "build_plans",
    "confirm_quote",
    "density_pcf",
    "markup_for",
    "rank_quotes",
    "suggest_class",
]
