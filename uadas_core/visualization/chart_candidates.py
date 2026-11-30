# File: uadas_core/visualization/chart_candidates.py
"""Stage 3 of chart intelligence: every valid way to draw each registered chart from one dataset (CI.3).

``plans/phase-4-chart-intelligence.md`` section 3.4. For every chart that declares a
:class:`~uadas_core.visualization.chart_fit.ChartFit`, and every variant of it that may be offered unprompted,
this binds fingerprint columns to the fit's slots and drops every binding that breaks a **hard constraint**: a
required slot with no column of an allowed role, a column outside a slot's hard distinct-value bounds, a hard
need the fingerprint shows is broken (a negative value under a pie, a funnel that rises), a repeated value where
the chart draws one mark per row, a name a slot cannot do without (a candlestick's open/high/low/close), a
dataset outside the chart's row bounds, or one column in two slots. What survives can be built; how *good* it is
is stage 4's question (:mod:`~uadas_core.visualization.chart_recommender`).

Why the constraints live here and not as a zero from the scorer: "an invalid suggestion cannot appear" (plan
section 4) is easier to hold as a property of the candidate list than as a property of a number, and a test can
assert it without knowing the weights.

Why it reads only the fingerprint: stages 2 to 5 are pure functions of a
:class:`~uadas_core.analysis.fingerprint.DataFingerprint` (plan section 3), so a cached fingerprint is enough to
recommend again with no data read, and nothing here can see a cell value.

Bounded on purpose: a 200-column frame would otherwise produce millions of bubble bindings. Each slot considers
at most :data:`MAX_COLUMNS_PER_SLOT` columns, the most salient first (a measure that correlates strongly with
another, then file order), and each chart variant keeps at most :data:`MAX_BINDINGS_PER_VARIANT` bindings in
that order. The caps change which candidates exist, so changing one changes
:data:`~uadas_core.visualization.chart_recommender.RECOMMENDER_VERSION`.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from uadas_core.analysis.fingerprint import (
    CardinalityClass,
    ColumnFingerprint,
    DataFingerprint,
    SemanticRole,
    name_tokens,
)
from uadas_core.visualization.chart_fit import (
    HARD_NEEDS,
    Bounds,
    ChartFit,
    Need,
    Slot,
    Variant,
)
from uadas_core.visualization.chart_registry import ChartRegistration, list_charts

# Columns one slot considers, most salient first. Eight is more than any built-in slot binds at once (a radar takes
# at most eight measures) and keeps a 200-measure frame to 8 x 7 scatter pairs instead of 200 x 199.
MAX_COLUMNS_PER_SLOT = 8
# Bindings one chart variant contributes, in salience order.
MAX_BINDINGS_PER_VARIANT = 64
# Combinations sorted by rank before the cap applies; the largest built-in needs 9 ** 4 = 6,561.
_MAX_RANKED_COMBINATIONS = 20_000

# The row order a funnel's measure needs: non-strictly falling ("flat" is a constant column, blocked anyway).
_NON_INCREASING_ORDERS = frozenset({"descending", "flat"})


@dataclass(frozen=True, slots=True)
class Binding:
    """The columns bound to one slot, in the order the builder takes them."""

    slot: Slot
    columns: tuple[ColumnFingerprint, ...]


@dataclass(frozen=True, slots=True)
class Candidate:
    """One valid way to draw a chart: a chart, at most one variant, and a column for each filled slot.

    Attributes:
        chart: The registry key.
        fit: The chart's fit (the scorer reads its encoding, intents and row bounds).
        variant: The variant, or ``None`` for the plain chart.
        bindings: The filled slots in the fit's slot order; an optional slot left empty is absent.
        list_fields: The chart's parameters that take a list of columns (from its registration), so
            :attr:`params` passes ``["region", "country"]`` where the builder wants a list.
    """

    chart: str
    fit: ChartFit
    variant: Variant | None
    bindings: tuple[Binding, ...]
    list_fields: frozenset[str] = frozenset()

    @property
    def variant_name(self) -> str | None:
        """The variant's name, or ``None`` for the plain chart."""
        return None if self.variant is None else self.variant.name

    @property
    def columns(self) -> tuple[ColumnFingerprint, ...]:
        """Every bound column, in slot order."""
        return tuple(column for binding in self.bindings for column in binding.columns)

    def bound(self, field: str) -> tuple[ColumnFingerprint, ...]:
        """The columns bound to the slot that fills ``field`` (empty when it is not filled)."""
        for binding in self.bindings:
            if binding.slot.field == field:
                return binding.columns
        return ()

    @property
    def params(self) -> dict[str, str | list[str]]:
        """The builder's keyword arguments: one entry per filled slot, plus the variant's literals.

        This is what a ``ChartSpec`` stores and what ``BaseChart.build`` takes, so a suggestion can be built
        without re-deriving which column fills which parameter (CI.0 finding 1).
        """
        params: dict[str, str | list[str]] = {}
        for binding in self.bindings:
            names = [column.name for column in binding.columns]
            params[binding.slot.field] = (
                names if binding.slot.field in self.list_fields else names[0]
            )
        if self.variant is not None:
            params.update(self.variant.literals)
        return params

    def sort_key(self) -> tuple[str, str, tuple[tuple[str, tuple[int, ...]], ...]]:
        """A total order on candidates that does not depend on the order they were generated in."""
        return (
            self.chart,
            self.variant_name or "",
            tuple(
                (b.slot.field, tuple(c.position for c in b.columns))
                for b in self.bindings
            ),
        )


def is_exact(fingerprint: DataFingerprint) -> bool:
    """Whether the fingerprint saw every row (so row order and exact distinct counts are known)."""
    return fingerprint.sampled_rows >= fingerprint.rows


def levels_of(column: ColumnFingerprint) -> int:
    """Distinct values as the builders draw them: nulls of a non-measure become one ``(missing)`` level.

    :class:`~uadas_core.visualization.chart_fit.Bounds` is stated in these units.
    """
    missing_level = column.missing_share > 0 and column.role is not SemanticRole.MEASURE
    return column.distinct + (1 if missing_level else 0)


def _within(levels: int, bounds: Bounds) -> bool:
    return levels >= bounds.hard_min and (
        bounds.hard_max is None or levels <= bounds.hard_max
    )


def _is_unique(
    column: ColumnFingerprint, fingerprint: DataFingerprint, exact: bool
) -> bool:
    """One distinct value per row, and no nulls: a builder draws every null of a label as the same
    ``(missing)`` level, so two nulls are a repeated step. Exact when it can be; by the cardinality class on a
    sample, which tolerates up to 5 % repeats (``UNIQUE_KEY_RATIO``): a sample cannot prove uniqueness, and
    refusing every sampled axis would leave a large time series without a line.
    """
    if column.missing_share > 0:
        return False
    if not (exact and column.distinct_exact):
        return column.cardinality is CardinalityClass.UNIQUE_KEY
    return fingerprint.rows > 0 and column.distinct == fingerprint.rows


def _hard_needs_hold(
    column: ColumnFingerprint, needs: frozenset[Need], exact: bool
) -> bool:
    """Whether the fingerprint *proves* the slot's hard needs (``chart_fit.HARD_NEEDS``).

    Only an exact fingerprint can: a sample can miss the one negative row a treemap's builder refuses, and it
    has lost the file's order a funnel needs. Until a whole-file minimum reaches the fingerprint (the API's
    DuckDB pass could supply one), a hard need on a sampled fingerprint is unproven and the binding is not
    offered: "an invalid suggestion cannot appear" (plan section 4) outranks offering a treemap of a
    120,000-row file. The CI.5 dataset gate stays the backstop for accepting a spec by hand.
    """
    hard = needs & HARD_NEEDS
    if not hard:
        return True
    if not exact:
        return False
    shape = column.distribution
    if Need.NON_NEGATIVE in hard and (shape is None or shape.negative_share > 0):
        return False
    return not (
        Need.NON_INCREASING in hard and column.row_order not in _NON_INCREASING_ORDERS
    )


def hint_matches(column: ColumnFingerprint, slot: Slot) -> bool:
    """Whether the column's name contains one of the slot's name hints as a whole token."""
    tokens = set(name_tokens(column.name))
    return any(hint in tokens for hint in slot.name_hints)


def _eligible(
    slot: Slot,
    columns: Sequence[ColumnFingerprint],
    fingerprint: DataFingerprint,
    exact: bool,
) -> list[ColumnFingerprint]:
    """The columns that may fill ``slot`` on their own (before the one-column-one-slot rule), best first.

    Not capped here: a nested slot pairs columns through the hierarchies, and a cap before pairing would drop
    a valid pair whose columns rank ninth (:func:`_options` caps what it offers).
    """
    found = [
        column
        for column in columns
        if column.usable
        and column.role in slot.roles
        and _within(levels_of(column), slot.distinct)
        and _hard_needs_hold(column, slot.needs, exact)
        and (not slot.unique or _is_unique(column, fingerprint, exact))
        and (not slot.hint_required or hint_matches(column, slot))
    ]
    if slot.name_hints:
        # Stable: a column whose name matches (a "volume" column for the volume slot) goes first.
        found.sort(key=lambda column: not hint_matches(column, slot))
    return found


def _chains(
    eligible: Sequence[ColumnFingerprint], fingerprint: DataFingerprint
) -> list[tuple[ColumnFingerprint, ...]]:
    """Two-level hierarchies among ``eligible``, outermost first (``region, country``).

    Only two levels: the fingerprint reports parent/child *pairs*, and the one nested built-in (the treemap)
    takes exactly two. A nested slot that needs three levels therefore has no option and is never recommended.
    """
    allowed = {column.position: column for column in eligible}
    chains: list[tuple[ColumnFingerprint, ...]] = []
    for pair in fingerprint.hierarchies:
        parent, child = allowed.get(pair.parent), allowed.get(pair.child)
        if parent is not None and child is not None:
            chains.append((parent, child))
    return chains


def _options(
    slot: Slot, eligible: list[ColumnFingerprint], fingerprint: DataFingerprint
) -> list[tuple[ColumnFingerprint, ...] | None]:
    """The ways to fill one slot; ``None`` stands for "leave it empty" and is offered only when it is optional."""
    options: list[tuple[ColumnFingerprint, ...] | None]
    if slot.nested:
        chains = _chains(eligible, fingerprint) if slot.min_count <= 2 else []
        options = list(chains[:MAX_COLUMNS_PER_SLOT])
    elif slot.max_count == 1:
        options = [(column,) for column in eligible[:MAX_COLUMNS_PER_SLOT]]
    elif len(eligible) >= slot.min_count:
        # A multi-column slot (a radar's measures) takes the most salient ones it can hold, as one option:
        # every subset would be a combinatorial number of near-identical charts.
        options = [tuple(eligible[: slot.max_count])]
    else:
        options = []
    if not slot.required:
        options.append(None)
    return options


def _by_rank(
    per_slot: Sequence[Sequence[tuple[ColumnFingerprint, ...] | None]],
) -> Iterator[tuple[tuple[ColumnFingerprint, ...] | None, ...]]:
    """The combinations of per-slot options, best first by the sum of their ranks in each slot.

    ``itertools.product`` alone varies the last slot fastest, so a cap would keep only the first slot's best
    column paired with everything else (a bubble whose x is always the same measure). Ordered by rank sum,
    the cap keeps the combinations of the best columns of *every* slot. Above
    :data:`_MAX_RANKED_COMBINATIONS` (more slots than any built-in has) the plain product order is used, so
    the work stays bounded for a plugin fit with many slots.
    """
    sizes = [len(options) for options in per_slot]
    indices: Iterable[tuple[int, ...]] = itertools.product(*(range(n) for n in sizes))
    if math.prod(sizes) <= _MAX_RANKED_COMBINATIONS:
        indices = sorted(indices, key=lambda index: (sum(index), index))
    for index in indices:
        yield tuple(options[i] for options, i in zip(per_slot, index, strict=True))


def _salience_order(fingerprint: DataFingerprint) -> list[ColumnFingerprint]:
    """Columns ordered by how much there is to show about them, then by position (deterministic).

    Today the only salience signal is the strongest correlation a measure takes part in, so the scatter of
    the most correlated pair is generated even when 200 measures exceed the per-slot cap.
    """
    strength = {column.position: 0.0 for column in fingerprint.columns}
    for pair in fingerprint.correlations:
        r = max(abs(pair.pearson), abs(pair.spearman))
        for position in (pair.left, pair.right):
            if position in strength:
                strength[position] = max(strength[position], r)
    return sorted(
        fingerprint.columns,
        key=lambda column: (-strength[column.position], column.position),
    )


def generate_candidates(
    fingerprint: DataFingerprint,
    charts: Mapping[str, ChartRegistration] | None = None,
) -> list[Candidate]:
    """Every valid candidate for ``fingerprint``, in a deterministic order.

    Args:
        fingerprint: The dataset's description.
        charts: The registrations to consider; the live registry by default. A registration without a fit is
            skipped (a plugin chart that declared none is never recommended), and so is every variant marked
            ``explicit`` (offered only when the user asks).

    Returns:
        The candidates, chart by chart (sorted by name), each chart's plain form before its variants. Never
        raises on a fingerprint; an empty list means nothing can be drawn.
    """
    registry = list_charts() if charts is None else charts
    exact = is_exact(fingerprint)
    # A builder addresses a column by name, so a name the frame holds twice cannot be bound unambiguously.
    name_counts = Counter(column.name for column in fingerprint.columns)
    columns = [
        column
        for column in _salience_order(fingerprint)
        if name_counts[column.name] == 1
    ]
    candidates: list[Candidate] = []
    for chart in sorted(registry):
        registration = registry[chart]
        fit = registration.fit
        if fit is None:
            continue
        list_fields = frozenset(registration.list_fields)
        for variant in (None, *(v for v in fit.variants if not v.explicit)):
            candidates.extend(
                _variant_candidates(
                    chart, fit, variant, list_fields, fingerprint, columns, exact
                )
            )
    return candidates


def _variant_candidates(
    chart: str,
    fit: ChartFit,
    variant: Variant | None,
    list_fields: frozenset[str],
    fingerprint: DataFingerprint,
    columns: Sequence[ColumnFingerprint],
    exact: bool,
) -> list[Candidate]:
    """The candidates of one chart variant (see :func:`generate_candidates`)."""
    min_rows, max_rows = fit.rows_for(variant)
    if fingerprint.rows < min_rows or (
        max_rows is not None and fingerprint.rows > max_rows
    ):
        return []
    slots = fit.slots_for(variant)
    per_slot: list[list[tuple[ColumnFingerprint, ...] | None]] = []
    for slot in slots:
        options = _options(
            slot, _eligible(slot, columns, fingerprint, exact), fingerprint
        )
        if not options:  # a required slot nothing can fill
            return []
        per_slot.append(options)

    found: list[Candidate] = []
    for combination in _by_rank(per_slot):
        bindings = tuple(
            Binding(slot, chosen)
            for slot, chosen in zip(slots, combination, strict=True)
            if chosen is not None
        )
        positions = [column.position for b in bindings for column in b.columns]
        if len(positions) != len(set(positions)):  # one column in two slots
            continue
        # A variant whose own slots are all left empty draws the plain chart again under another name.
        if variant is not None and variant.slots:
            own = {slot.field for slot in variant.slots}
            if not any(b.slot.field in own for b in bindings):
                continue
        found.append(Candidate(chart, fit, variant, bindings, list_fields))
        if len(found) >= MAX_BINDINGS_PER_VARIANT:
            break
    return found
