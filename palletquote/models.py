"""Domain records for pallet planning and quote ranking."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Sku:
    """One shippable case definition.

    ``weight_lb`` and the three dimensions are per case. A zero or missing
    weight or dimension is incomplete data: planning must reject it rather
    than invent a value. ``nmfc_class`` overrides density when a class is
    allowed at all.

    ``orientation`` is ``yaw_only`` by default: the case may turn in the
    plane and may not tip onto a side. ``fixed`` allows no rotation.
    ``any`` may tip. ``upright_only`` still forces ``fixed``.
    ``handling_unit`` ``half_pallet`` uses a 48x20 footprint unless the SKU
    sets a pallet size or a history hint says otherwise.

    ``rigidity`` is ``soft`` (cans, anything that gives under weight),
    ``normal`` (case trays), or ``rigid`` (hard packaging that carries load).
    It sets how much heavier an item on top may be before the stack is flagged;
    see ``Limits``. An unknown value is treated as ``soft`` and warned.

    ``cold_chain`` is the reefer flag. ``True`` means this SKU ships
    refrigerated. ``None`` and ``False`` are dry freight. A product name
    does not set it.
    """

    sku: str
    name: str = ""
    length_in: float | None = None
    width_in: float | None = None
    height_in: float | None = None
    weight_lb: float | None = None
    cases_per_pallet: int | None = None
    cases_per_layer: int | None = None
    units_per_case: int = 1
    nmfc_class: str | None = None
    upright_only: bool = False
    fragile: bool = False
    stackable: bool = True
    pallet_length_in: float | None = None
    pallet_width_in: float | None = None
    orientation: str = "yaw_only"
    handling_unit: str = "pallet"
    rigidity: str = "normal"
    cold_chain: bool | None = None
    # Nested trays and flat boxes: ``weight_lb`` is one piece, ``cases_per_pallet``
    # is how many fill a pallet, ``length_in`` x ``width_in`` is the pallet, and
    # ``height_in`` is the full pallet height including the wood pallet.
    pallet_share: bool = False


@dataclass(frozen=True, slots=True)
class OrderLine:
    sku: Sku
    quantity: int


@dataclass(frozen=True, slots=True)
class PlacedItem:
    sku: str
    x_in: float
    y_in: float
    z_in: float
    length_in: float
    width_in: float
    height_in: float
    weight_lb: float
    upright_only: bool
    fragile: bool
    stackable: bool
    kind: str
    case_count: int
    case_length_in: float
    case_width_in: float
    case_height_in: float
    cases_per_layer: int
    original_length_in: float
    original_width_in: float
    original_height_in: float
    nmfc_class: str | None = None
    orientation: str = "yaw_only"
    units: int = 0  # stray units inside a repacked box; 0 for everything else
    rigidity: str = "normal"
    layers: int = 0  # published can-pallet layers; 0 when the SKU name does not say
    share_height_in: float = 0.0  # full pallet height of a ``pallet_share`` SKU; else 0


@dataclass(frozen=True, slots=True)
class Pallet:
    """One packed pallet.

    ``pallet_type`` is ``standard`` for 48x40 and ``can`` for 56x44 (the same
    footprint as 44x56). A 48x20 half pallet stays untyped. A half pallet whose
    footprint is already 56x44 is typed ``can`` and includes
    ``CAN_QUOTE_EXTRA_HEIGHT_IN`` for the LTL quote. The SKU row is unchanged.
    """

    length_in: float
    width_in: float
    height_in: float
    weight_lb: float
    freight_class: str | None
    handling_unit: str
    items: tuple[PlacedItem, ...]
    warnings: tuple[str, ...] = ()
    full_single_sku: bool = False

    @property
    def pallet_type(self) -> str | None:
        return footprint_type(self.length_in, self.width_in)


# Cans are wider than a 48x40 deck, so they ship on the existing 44x56 pallet.
# The published SKU height is the product stack. The LTL quote adds this much.
CAN_QUOTE_EXTRA_HEIGHT_IN = 5.5


# The wood pallet under a ``pallet_share`` stack, already inside its full height.
SHARE_DECK_HEIGHT_IN = 5.5


def can_quote_extra_height_in(length_in: float, width_in: float) -> float:
    """Inches added to a can pallet before it is quoted. Other footprints add none."""

    if footprint_type(length_in, width_in) == "can":
        return CAN_QUOTE_EXTRA_HEIGHT_IN
    return 0.0


def footprint_type(length_in: float, width_in: float) -> str | None:
    """Return ``standard`` for 48x40, ``can`` for 56x44, or None.

    Either axis order counts. A 48x20 half pallet is neither type.
    """

    pair = (float(length_in), float(width_in))
    for length, width, name in (
        (48.0, 40.0, "standard"),
        (40.0, 48.0, "standard"),
        (56.0, 44.0, "can"),
        (44.0, 56.0, "can"),
    ):
        if abs(pair[0] - length) <= 1e-6 and abs(pair[1] - width) <= 1e-6:
            return name
    return None


@dataclass(frozen=True, slots=True)
class HandoffRecord:
    """One rating record per pallet. No carrier call is made from this package."""

    length_in: float
    width_in: float
    height_in: float
    weight_lb: float
    freight_class: str | None
    handling_unit: str
    accessorials: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PalletPlan:
    name: str
    pallets: tuple[Pallet, ...]
    warnings: tuple[str, ...] = ()
    handoff: tuple[HandoffRecord, ...] = ()
    violations: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Limits:
    """Hard pallet limits.

    Default stack height is 84 in. 92 in is the upper end a compact plan may
    use. The safe plan stacks to the common 64 in height. Support ratio 1
    means a placed item's base is fully supported, so nothing overhangs.

    A heavier item on a lighter one is a violation only when it is heavier by
    more than the tolerance for the LOWER item's rigidity: pounds, or percent of
    the lower item's weight, whichever allowance is larger. ``normal`` uses
    ``heavy_on_light_tolerance_lb`` / ``_pct`` (5 lb, 5%), ``soft`` uses
    ``soft_tolerance_lb`` / ``_pct`` (0, so anything heavier on top is flagged),
    and ``rigid`` uses ``rigid_tolerance_lb`` / ``_pct`` (25 lb, 15%). Set both
    of a class to 0 for a strict check. The fragile rule never uses these.

    ``pallet_tare_lb`` and ``deck_height_in`` default to 0. Set them when the
    billed weight should include the pallet and the billed height should
    include the deck. Product still has to fit in the cap that remains.
    """

    max_height_in: float = 84.0
    upper_height_in: float = 92.0
    safe_height_in: float = 64.0
    max_weight_lb: float = 2500.0
    support_ratio: float = 1.0
    pallet_length_in: float = 48.0
    pallet_width_in: float = 40.0
    pallet_tare_lb: float = 0.0
    deck_height_in: float = 0.0
    heavy_on_light_tolerance_lb: float = 5.0
    heavy_on_light_tolerance_pct: float = 5.0
    soft_tolerance_lb: float = 0.0
    soft_tolerance_pct: float = 0.0
    rigid_tolerance_lb: float = 25.0
    rigid_tolerance_pct: float = 15.0

    def tolerance(self, rigidity: str) -> tuple[float, float]:
        """``(pounds, percent)`` a heavier item may exceed an item of this rigidity."""

        if rigidity == "rigid":
            return self.rigid_tolerance_lb, self.rigid_tolerance_pct
        if rigidity == "soft":
            return self.soft_tolerance_lb, self.soft_tolerance_pct
        return self.heavy_on_light_tolerance_lb, self.heavy_on_light_tolerance_pct


ORIENTATIONS = ("any", "yaw_only", "fixed")
RIGIDITIES = ("soft", "normal", "rigid")
_RIGIDITY_ALIASES = {"ridgid": "rigid"}


def resolve_rigidity(sku: Sku) -> str:
    """Return ``soft``, ``normal``, or ``rigid``.

    Blank or missing means ``normal``. ``ridgid`` is accepted as ``rigid``. Any
    other value is treated as ``soft``, the strictest, never guessed as looser;
    ``rigidity_problem`` says so.
    """

    raw = (sku.rigidity or "").strip().lower() or "normal"
    raw = _RIGIDITY_ALIASES.get(raw, raw)
    return raw if raw in RIGIDITIES else "soft"


def rigidity_problem(sku: Sku) -> str | None:
    """A warning when the SKU's rigidity is not one of soft, normal, rigid."""

    raw = (sku.rigidity or "").strip().lower() or "normal"
    if _RIGIDITY_ALIASES.get(raw, raw) in RIGIDITIES:
        return None
    return f"{sku.sku}: unknown rigidity {sku.rigidity!r}; treated as soft (use soft, normal, or rigid)"


def resolve_orientation(sku: Sku) -> str:
    """Return ``any``, ``yaw_only``, or ``fixed``.

    ``yaw_only`` is the default. ``upright_only`` forces ``fixed``. An
    unknown value also falls back to ``yaw_only``.
    """

    if sku.upright_only:
        return "fixed"
    orientation = (sku.orientation or "yaw_only").strip().lower()
    if orientation in ORIENTATIONS:
        return orientation
    return "yaw_only"


@dataclass(frozen=True, slots=True)
class Quote:
    carrier: str
    carrier_cost: float
    delivery_days: int | None = None
    capabilities: frozenset[str] = frozenset()
    customer_price: float | None = None
    markup: float | None = None
    reliability: float | None = None
    reliability_missing: bool = False


@dataclass(frozen=True, slots=True)
class RankPrefs:
    """Balance weights are fractions of the score. They default to 50/30/20."""

    cost_weight: float = 0.50
    speed_weight: float = 0.30
    reliability_weight: float = 0.20
    reliability_floor: float = 1.0
    excluded_carriers: frozenset[str] = frozenset()
    required_accessorials: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class StackingIssue:
    """One place on the compact plan where a person should check the stacking.

    ``level`` is ``violation`` (breaks a rule) or ``question`` (inside the
    heavy-on-light tolerance, but still a heavier item on a lighter one that
    only a person can judge, for example a soft case under grain).
    ``kind`` is heavy_on_light, within_tolerance, fragile, or non_stackable.
    """

    pallet: int
    kind: str
    level: str
    upper_sku: str
    lower_sku: str
    upper_lb: float
    lower_lb: float
    message: str


@dataclass(frozen=True, slots=True)
class StackingOption:
    """A plan the person may choose, named by ``plan`` (compact, safe, or split)."""

    plan: str
    label: str
    pallets: int
    weight_lb: float
    violations: int
    recommended: bool = False


@dataclass(frozen=True, slots=True)
class StackingReview:
    """The decision a person must make before the order is quoted.

    ``required`` is True when the compact plan has any stacking issue. The
    interface shows ``issues`` and ``options`` and passes the chosen plan name
    to ``PlanBundle.plan_for``. ``recommended`` is the safest option.
    """

    issues: tuple[StackingIssue, ...] = ()
    options: tuple[StackingOption, ...] = ()
    recommended: str | None = None

    @property
    def required(self) -> bool:
        return bool(self.issues)


class StackingDecisionRequired(Exception):
    """A plan was requested before a person chose how to handle a stacking issue."""


PLAN_NAMES = ("compact", "safe", "split")


@dataclass(frozen=True, slots=True)
class PlanBundle:
    compact: PalletPlan
    safe: PalletPlan
    split: PalletPlan
    missing_data: tuple[str, ...] = ()
    input_errors: tuple[str, ...] = ()
    stacking_review: StackingReview = StackingReview()

    @property
    def needs_stacking_decision(self) -> bool:
        return self.stacking_review.required

    def plan_for(self, choice: str | None = None) -> PalletPlan:
        """The plan to quote. When a stacking review is required a choice is mandatory.

        ``choice`` is a plan name: compact, safe, or split. Raises
        ``StackingDecisionRequired`` when a decision is pending and none was given,
        and ``ValueError`` for an unknown name or a rejected order.
        """

        if self.rejected:
            raise ValueError("the order was rejected; there is no plan to quote")
        if choice is None:
            if self.stacking_review.required:
                raise StackingDecisionRequired(
                    "stacking needs a decision: choose one of "
                    + ", ".join(option.plan for option in self.stacking_review.options)
                )
            return self.compact
        if choice not in PLAN_NAMES:
            raise ValueError(f"unknown plan {choice!r}; use one of {', '.join(PLAN_NAMES)}")
        return getattr(self, choice)

    @property
    def rejected(self) -> bool:
        """True when the order was refused: missing data or unusable input.

        A rejected bundle has no pallets, no class, and no rate handoff.
        """

        return bool(self.missing_data or self.input_errors)
