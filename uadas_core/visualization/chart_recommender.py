# File: uadas_core/visualization/chart_recommender.py
"""Smart Visualization Selection: ranks candidate charts for a dataset, each with a stated reason (CI.3).

Backs the orchestrator's VISUALIZE stage through
:class:`~uadas_core.services.guidance_service.GuidanceService`, and from CI.5 the automatic "Suggested" shelf
(``plans/phase-4-chart-intelligence.md``). Version 2 replaces milestone 11's seven fixed rules over the *first*
column of each type with stages 2 and 4 of that plan, over a
:class:`~uadas_core.analysis.fingerprint.DataFingerprint`:

1. **Intent** (:func:`dataset_intents`): every question the fingerprint supports, with a strength in [0, 1] (a
   date, a category and two measures support trend, comparison, composition and relationship at once).
2. **Candidates** (:func:`~uadas_core.visualization.chart_candidates.generate_candidates`): every chart, variant
   and column binding that passes the hard constraints declared in each chart's
   :class:`~uadas_core.visualization.chart_fit.ChartFit`. An invalid chart never reaches the scorer.
3. **Score**: a weighted sum of named terms, each in [0, 1] (:data:`WEIGHTS`), **returned with the suggestion**,
   and the reason sentence is generated from the same terms, so the explanation cannot drift from the ranking.
4. **Diversify**: greedy maximal-marginal-relevance, so the top five are not five scatters of one pair.

Still deliberately rule-based rather than learned, for milestone 11's reason: a stated, inspectable reason for
each suggestion matters more here than marginal accuracy a black-box model might offer, consistent with this
project's "Explain Everything" feature. The rules are now *declared* (the fits) and *weighed* (the terms)
instead of hardcoded per chart, and the weights are tuned against the gold set
(``tests/visualization/gold_set.py``), not by feel. Every stage is a pure function of the fingerprint, so the
same dataset always gives the same suggestions, and a cached fingerprint is enough to recommend again.

A column selection narrows the candidates (``focus``, CI.5's "suggest for this selection"). Not built here: a
free-text goal and the AI re-ranker (CI.7).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

import pandas as pd

from uadas_core.analysis.fingerprint import (
    ColumnFingerprint,
    CorrelationPair,
    DataFingerprint,
    SemanticRole,
    build_fingerprint,
)
from uadas_core.visualization.chart_candidates import (
    Candidate,
    generate_candidates,
    hint_matches,
    is_exact,
    levels_of,
)
from uadas_core.visualization.chart_fit import Bounds, ChartIntent, Encoding, Need
from uadas_core.visualization.chart_registry import (
    ChartRegistration,
    display_name_for,
)

# Bump on ANY change to a weight, term, threshold or candidate cap: a cached recommendation set is keyed on it
# (plan section 3.10), together with the fingerprint's own version.
RECOMMENDER_VERSION = 1

# The scoring terms and their weights (they sum to 1, so a score is in [0, 1] before diversity). Tuned on the gold
# set: see "As built (CI.3)" in the plan for what each change bought.
#   fit            the slots' sweet spots and the soft needs (additive, ordered, signed) the data supports
#   effectiveness  how accurately the chart's main encoding is read (ChartFit.encoding)
#   intent_match   how strongly the dataset supports the question this chart answers
#   signal         how much there is to see in the bound columns (a trend, a correlation, a skew, ...)
#   readability    penalties for too few rows, overplotting and missing values
#   coverage       the share of the dataset's chartable columns the chart shows; this is what lets a
#                  specialised chart (a candlestick of all six OHLC columns) beat a generic one (a line of one)
WEIGHTS: dict[str, float] = {
    "fit": 0.20,
    "effectiveness": 0.15,
    "intent_match": 0.20,
    "signal": 0.20,
    "readability": 0.10,
    "coverage": 0.15,
}
# How much a candidate loses for resembling one already chosen (1.0 = the same chart type).
DIVERSITY_PENALTY = 0.5

_ENCODING_RANK: dict[Encoding, float] = {
    Encoding.POSITION: 1.0,
    Encoding.LENGTH: 0.85,
    Encoding.ANGLE: 0.6,
    Encoding.AREA: 0.5,
    Encoding.HUE: 0.45,
}
# A plugin fit that declares no encoding is scored in the middle, neither rewarded nor excluded.
_UNKNOWN_ENCODING = 0.5

_LEVEL_ROLES = frozenset(
    {SemanticRole.DIMENSION, SemanticRole.ORDINAL, SemanticRole.BINARY}
)
# A dimension with more levels than this is not something a reader compares group by group.
_COMPARABLE_LEVELS = 50
# A distribution needs this many values to have a shape (the histogram's own floor).
_DISTRIBUTION_ROWS = 30
# Overplotting: a relationship chart past these row counts is a cloud, not a pattern.
_DENSE_ROWS = 5_000
_VERY_DENSE_ROWS = 50_000
# A correlation pair the fingerprint did not list is outside its top pairs, so it is weak.
_UNLISTED_PAIR_R = 0.2

_INTENT_PHRASE: dict[ChartIntent, str] = {
    ChartIntent.TREND: "shows how it changes over time",
    ChartIntent.COMPARISON: "compares the values across groups",
    ChartIntent.COMPOSITION: "shows each part's share of the whole",
    ChartIntent.DISTRIBUTION: "shows the shape and spread of the values",
    ChartIntent.RELATIONSHIP: "shows whether the values move together",
    ChartIntent.DEVIATION: "shows what adds to and takes away from a total",
    ChartIntent.FLOW: "shows how much remains at each stage",
    ChartIntent.PROFILE: "compares several measures for a few items",
    ChartIntent.SUMMARY: "puts the headline number first",
    ChartIntent.PATTERN: "shows where the values concentrate across two dimensions",
}


@dataclass
class ChartSuggestion:
    """One recommended chart.

    Attributes:
        chart_type: A :mod:`~uadas_core.visualization.chart_registry` key
            (lowercase, underscore-separated -- e.g. ``"box_plot"``),
            resolvable via :func:`~uadas_core.visualization.chart_registry.get_chart`.
            Milestone 24 fixed this to be the registry key rather than a
            title-cased display string (``"Box Plot"``) -- the mismatch
            meant every caller that tried to actually build a suggested
            chart (rather than just display its name) had to re-derive
            the registry key from the display text itself, a
            normalization :func:`~uadas_core.visualization.chart_registry.
            display_name_for` already exists to do in the other
            direction. Callers that want the human-readable label call
            ``display_name_for(suggestion.chart_type)``.
        columns: Every column the suggestion binds, in the order of the chart's slots. Kept for display and for
            existing callers; it cannot say which parameter each column fills, so build from :attr:`params`.
        reason: Human-readable explanation of why this chart fits these columns, generated from :attr:`terms`
            -- always populated, never a bare score, matching this project's "Explain Everything" principle.
        score: 0 to 10, higher is a better fit (the weighted terms, after diversity, times ten: the same scale
            :class:`~uadas_core.services.guidance_service.GuidanceService` ranks its other suggestions on). An
            ordering device, not a calibrated probability.
        params: The builder's keyword arguments (field -> column, or a list of columns, plus the variant's
            literals such as ``variant="donut"``): exactly what ``BaseChart.build`` and a ``ChartSpec`` take.
            CI.0 finding 1: a bare ``columns`` list cannot name the parameter each column fills.
        variant: The :class:`~uadas_core.visualization.chart_fit.Variant` name, or ``None`` for the plain chart.
        intent: The question this suggestion answers.
        terms: The named score terms in [0, 1] (see :data:`WEIGHTS`) plus ``diversity`` (1.0 = unlike anything
            ranked above it), so a reader or the UI can see why it ranked where it did.
    """

    chart_type: str
    columns: list[str]
    reason: str
    score: float
    params: dict[str, str | list[str]] = field(default_factory=dict)
    variant: str | None = None
    intent: ChartIntent | None = None
    terms: dict[str, float] = field(default_factory=dict)


def recommend_charts(
    dataframe: pd.DataFrame, max_suggestions: int = 5
) -> list[ChartSuggestion]:
    """Rank candidate charts for ``dataframe`` with a stated reason for each.

    Builds the dataset's fingerprint and hands it to :func:`recommend_from_fingerprint`; a caller that already
    holds a fingerprint (the CI.5 job) calls that directly and reads no data.

    Args:
        dataframe: The dataset to suggest charts for. Not mutated.
        max_suggestions: Maximum number of suggestions to return, highest-scored first.

    Returns:
        Suggestions sorted best-first. An empty list is a valid result (e.g. a dataframe with no rows or
        columns) -- this function never raises for a dataframe that simply has nothing worth suggesting a
        chart for, since "no good chart exists yet" is a legitimate, expected state early in an analysis
        session, not an error condition.
    """
    if dataframe.empty or len(dataframe.columns) == 0:
        return []
    return recommend_from_fingerprint(build_fingerprint(dataframe), max_suggestions)


def recommend_from_fingerprint(
    fingerprint: DataFingerprint,
    max_suggestions: int = 5,
    charts: Mapping[str, ChartRegistration] | None = None,
    focus: Collection[str] | None = None,
) -> list[ChartSuggestion]:
    """Rank candidate charts for a fingerprinted dataset (stages 2 to 4). Deterministic and never raises on one.

    Args:
        fingerprint: The dataset's description.
        max_suggestions: Maximum number of suggestions to return.
        charts: The chart registrations to choose from; the live registry by default.
        focus: A column selection ("suggest for this selection", CI.5): only charts that show at least one of
            these columns are ranked (see :func:`~uadas_core.visualization.chart_candidates.generate_candidates`).
            The scoring is unchanged, so the same selection always gives the same list; ``None`` ranks them all.
    """
    if max_suggestions <= 0:
        return []
    intents = dataset_intents(fingerprint)
    scored = [
        _score(candidate, intents, fingerprint)
        for candidate in generate_candidates(fingerprint, charts, focus)
    ]
    # A chart that answers no question this dataset supports (a line whose x is a measure, where there is no
    # time column) is valid but pointless, and its reason would state a question the data cannot answer.
    scored = [entry for entry in scored if entry.terms["intent_match"] > 0]
    scored.sort(key=lambda s: (-s.base, s.candidate.sort_key()))
    return [
        _suggestion(entry, final, diversity, fingerprint)
        for entry, final, diversity in _diversify(scored, max_suggestions)
    ]


# ------------------------------------------------------------------------------------ stage 2: intent


def dataset_intents(fingerprint: DataFingerprint) -> dict[ChartIntent, float]:
    """Every question ``fingerprint`` supports, with a strength in [0, 1]; an unsupported one is absent.

    Stated over the dataset, not over one chart, so the strengths can be shown and reused (a goal the user
    types narrows this map in CI.5). The numbers are starting values tuned on the gold set.
    """
    usable = [column for column in fingerprint.columns if column.usable]
    measures = [c for c in usable if c.role is SemanticRole.MEASURE]
    times = [c for c in usable if c.role is SemanticRole.TIME]
    levels = [
        c
        for c in usable
        if c.role in _LEVEL_ROLES and levels_of(c) <= _COMPARABLE_LEVELS
    ]
    rows = fingerprint.rows
    found: dict[ChartIntent, float] = {}
    if times and measures:
        found[ChartIntent.TREND] = 1.0
    if levels:
        found[ChartIntent.COMPARISON] = 0.8 if measures else 0.6
        if not measures or any(_non_negative(m) for m in measures):
            found[ChartIntent.COMPOSITION] = 0.8 if fingerprint.hierarchies else 0.6
    if len(levels) + len(times) >= 2:
        found[ChartIntent.PATTERN] = 0.6
    if measures and rows >= _DISTRIBUTION_ROWS:
        found[ChartIntent.DISTRIBUTION] = 0.6 + 0.3 * max(
            _distribution_signal(m) for m in measures
        )
    if len(measures) >= 2:
        strongest = max((_r(pair) for pair in fingerprint.correlations), default=0.0)
        found[ChartIntent.RELATIONSHIP] = 0.4 + 0.6 * strongest
    if any(_signed(m) for m in measures):
        found[ChartIntent.DEVIATION] = 0.8
    elif len(measures) >= 2 and levels:
        found[ChartIntent.DEVIATION] = (
            0.3  # two measures per group: maybe actual against plan
        )
    if is_exact(fingerprint) and any(m.row_order == "descending" for m in measures):
        found[ChartIntent.FLOW] = 0.8
    if len(measures) >= 3 and rows <= 8:
        found[ChartIntent.PROFILE] = 0.7
    if measures:
        found[ChartIntent.SUMMARY] = 1.0 if rows <= 3 else 0.4
    return found


# ------------------------------------------------------------------------------------ stage 4: score


@dataclass(frozen=True, slots=True)
class _Scored:
    candidate: Candidate
    intent: ChartIntent
    terms: dict[str, float]
    base: float


def _score(
    candidate: Candidate,
    intents: Mapping[ChartIntent, float],
    fingerprint: DataFingerprint,
) -> _Scored:
    answered = candidate.fit.intents_for(candidate.variant)
    # The question this candidate answers best for this dataset (declaration order breaks a tie).
    intent = max(answered, key=lambda i: intents.get(i, 0.0))
    encoding = candidate.fit.encoding
    terms = {
        "fit": _fit(candidate),
        "effectiveness": (
            _UNKNOWN_ENCODING if encoding is None else _ENCODING_RANK[encoding]
        ),
        "intent_match": intents.get(intent, 0.0),
        "signal": _signal(candidate, intent, fingerprint),
        "readability": _readability(candidate, intent, fingerprint),
        "coverage": _coverage(candidate, fingerprint),
    }
    terms = {name: round(value, 4) for name, value in terms.items()}
    base = sum(WEIGHTS[name] * value for name, value in terms.items())
    return _Scored(candidate, intent, terms, base)


def _fit(candidate: Candidate) -> float:
    """Mean over the bound columns of: inside the slot's sweet spot, times the soft-need evidence."""
    values: list[float] = []
    for binding in candidate.bindings:
        slot = binding.slot
        for column in binding.columns:
            value = _sweet(levels_of(column), slot.distinct) * _soft_evidence(
                column, slot.needs
            )
            if slot.name_hints and not slot.hint_required:
                value *= 1.0 if hint_matches(column, slot) else 0.6
            values.append(value)
    return sum(values) / len(values) if values else 0.0


def _sweet(levels: int, bounds: Bounds) -> float:
    """1.0 inside the sweet spot, falling with the ratio outside it (never below 0.2: the hard bound held)."""
    if bounds.sweet_min is not None and levels < bounds.sweet_min:
        return max(0.2, levels / bounds.sweet_min)
    if bounds.sweet_max is not None and levels > bounds.sweet_max:
        return max(0.2, bounds.sweet_max / levels)
    return 1.0


def _soft_evidence(column: ColumnFingerprint, needs: frozenset[Need]) -> float:
    """How far the fingerprint supports the slot's soft needs (hard ones were enforced in stage 3)."""
    evidence = 1.0
    if Need.ADDITIVE in needs:
        evidence *= 1.0 if _non_negative(column) else 0.6
    if Need.SIGNED in needs:
        evidence *= 1.0 if _signed(column) else 0.3
    if Need.ORDERED in needs:
        evidence *= _order_evidence(column)
    return evidence


def _order_evidence(column: ColumnFingerprint) -> float:
    """Whether the column's order means something: time does; a sorted column does; a label may; a jumble not."""
    if column.role is SemanticRole.TIME or column.row_order in (
        "ascending",
        "descending",
    ):
        return 1.0
    if column.role is SemanticRole.ORDINAL:
        return 0.8
    if column.role is SemanticRole.MEASURE:
        return 0.1
    # A label's file order may or may not be meaningful (funnel stages, waterfall steps).
    return 0.6


def _signal(
    candidate: Candidate, intent: ChartIntent, fingerprint: DataFingerprint
) -> float:
    """How much there is to see in the bound columns, judged for the question the candidate answers."""
    if _named_for(candidate):
        # Columns called open/high/low/close are an OHLC series: the data was made for this chart, which is
        # stronger evidence than any statistic (without it, a bubble of the prices outranked the candlestick).
        return 1.0
    measures = [c for c in candidate.columns if c.role is SemanticRole.MEASURE]
    if intent is ChartIntent.TREND:
        return _trend_signal(candidate, measures, fingerprint)
    if intent is ChartIntent.RELATIONSHIP:
        return _pair_r(measures, fingerprint) if len(measures) >= 2 else 0.2
    if intent is ChartIntent.DISTRIBUTION:
        return _distribution_signal(measures[0]) if measures else 0.4
    if intent is ChartIntent.DEVIATION:
        return 1.0 if any(_signed(m) for m in measures) else 0.3
    if intent is ChartIntent.FLOW:
        descending = is_exact(fingerprint) and any(
            m.row_order == "descending" for m in measures
        )
        return 1.0 if descending else 0.4
    if intent is ChartIntent.COMPOSITION:
        return 0.9 if any(b.slot.nested for b in candidate.bindings) else 0.6
    if intent is ChartIntent.SUMMARY:
        return 1.0 if fingerprint.rows <= 3 else 0.3
    # Comparison, profile, pattern: nothing in a fingerprint measures group separation yet.
    return 0.6


def _trend_signal(
    candidate: Candidate,
    measures: list[ColumnFingerprint],
    fingerprint: DataFingerprint,
) -> float:
    axis = next((c for c in candidate.columns if c.role is SemanticRole.TIME), None)
    if axis is None:
        return 0.3  # a measure as the x axis: a line, but rarely a trend
    if not measures:
        return 0.5
    for signal in fingerprint.time_signals:
        if signal.time == axis.position and signal.measure == measures[0].position:
            tau = abs(signal.trend_tau or 0.0)
            return max(tau, signal.seasonality_strength or 0.0)
    return 0.5  # the fingerprint reports signals for one time column only


def _readability(
    candidate: Candidate, intent: ChartIntent, fingerprint: DataFingerprint
) -> float:
    value = 1.0
    min_rows, _ = candidate.fit.rows_for(candidate.variant)
    if fingerprint.rows < 3 * min_rows:
        value *= 0.8  # barely enough rows for the chart to say anything
    if intent is ChartIntent.RELATIONSHIP and fingerprint.rows > _DENSE_ROWS:
        value *= 0.8 if fingerprint.rows <= _VERY_DENSE_ROWS else 0.6
    columns = candidate.columns
    if columns:
        value *= 1.0 - 0.5 * sum(c.missing_share for c in columns) / len(columns)
    return value


def _coverage(candidate: Candidate, fingerprint: DataFingerprint) -> float:
    chartable = sum(1 for column in fingerprint.columns if column.chartable)
    if not chartable:
        return 0.0
    shown = sum(1 for column in candidate.columns if column.chartable)
    return min(1.0, shown / chartable)


# ------------------------------------------------------------------------------------ diversity


def _diversify(scored: list[_Scored], k: int) -> list[tuple[_Scored, float, float]]:
    """Greedy maximal-marginal-relevance: each pick maximises ``base * (1 - penalty * similarity)``.

    Returns ``(entry, final score, diversity term)``. The final scores never increase down the list: a
    candidate's penalty only grows as more are chosen, so the one picked next scores at most what the one
    picked before it did.
    """
    chosen: list[tuple[_Scored, float, float]] = []
    pool = list(scored)
    while pool and len(chosen) < k:
        best_index, best_final, best_similarity = 0, -1.0, 0.0
        for index, entry in enumerate(pool):
            similarity = max(
                (_similarity(entry, picked) for picked, _, _ in chosen), default=0.0
            )
            final = entry.base * (1.0 - DIVERSITY_PENALTY * similarity)
            if (
                final > best_final
            ):  # strict: the earlier (better-sorted) entry wins a tie
                best_index, best_final, best_similarity = index, final, similarity
        chosen.append((pool.pop(best_index), best_final, 1.0 - best_similarity))
    return chosen


def _similarity(a: _Scored, b: _Scored) -> float:
    """1.0 for the same chart type, 0.5 for the same question, else a quarter of the column overlap."""
    if a.candidate.chart == b.candidate.chart:
        return 1.0
    if a.intent is b.intent:
        return 0.5
    left = {c.position for c in a.candidate.columns}
    right = {c.position for c in b.candidate.columns}
    union = left | right
    return 0.25 * len(left & right) / len(union) if union else 0.0


# ------------------------------------------------------------------------------------ the suggestion


def _suggestion(
    entry: _Scored, final: float, diversity: float, fingerprint: DataFingerprint
) -> ChartSuggestion:
    candidate = entry.candidate
    terms = {**entry.terms, "diversity": round(diversity, 4)}
    return ChartSuggestion(
        chart_type=candidate.chart,
        columns=[column.name for column in candidate.columns],
        reason=_reason(entry, fingerprint),
        score=round(10.0 * final, 4),
        params=candidate.params,
        variant=candidate.variant_name,
        intent=entry.intent,
        terms=terms,
    )


def _reason(entry: _Scored, fingerprint: DataFingerprint) -> str:
    """The sentence a user reads, built from the terms that ranked the chart (never written separately).

    It names columns, never a cell value: a reason is shown, cached and may be logged.
    """
    candidate = entry.candidate
    label = display_name_for(candidate.chart)
    if candidate.variant is not None:
        label += f" ({candidate.variant.name.replace('_', ' ')})"
    names = ", ".join(f"'{column.name}'" for column in candidate.columns)
    notes = [f"{label} of {names}: {_INTENT_PHRASE[entry.intent]}"]
    if entry.terms["signal"] >= 0.7:
        notes.append(_signal_note(entry, fingerprint))
    if entry.terms["fit"] < 0.5:
        notes.append("more or fewer levels than read comfortably")
    if entry.terms["readability"] < 0.8:
        notes.append("few rows or many points, so read it with care")
    return "; ".join(notes) + "."


def _signal_note(entry: _Scored, fingerprint: DataFingerprint) -> str:
    if _named_for(entry.candidate):
        return "the column names say the data is made for it"
    measures = [c for c in entry.candidate.columns if c.role is SemanticRole.MEASURE]
    if entry.intent is ChartIntent.RELATIONSHIP and len(measures) >= 2:
        return f"they are strongly related (|r| = {_pair_r(measures, fingerprint):.2f})"
    return {
        ChartIntent.TREND: "there is a clear trend or cycle",
        ChartIntent.DISTRIBUTION: "the values are skewed or have outliers",
        ChartIntent.DEVIATION: "the values both rise and fall",
        ChartIntent.FLOW: "the values fall at every step",
        ChartIntent.COMPOSITION: "the categories nest into a hierarchy",
        ChartIntent.SUMMARY: "there are too few rows for a chart to show more",
    }.get(entry.intent, "the data suits it well")


# ------------------------------------------------------------------------------------ helpers


def _named_for(candidate: Candidate) -> bool:
    """Whether the candidate fills a slot that is meaningless without its name (stage 3 matched the name)."""
    return any(binding.slot.hint_required for binding in candidate.bindings)


def _non_negative(column: ColumnFingerprint) -> bool:
    return column.distribution is not None and column.distribution.negative_share == 0


def _signed(column: ColumnFingerprint) -> bool:
    shape = column.distribution
    return shape is not None and 0 < shape.negative_share < 1


def _distribution_signal(column: ColumnFingerprint) -> float:
    """More to see in a skewed, heavy-tailed or two-humped distribution than in a symmetric bell."""
    shape = column.distribution
    if shape is None:
        return 0.4
    value = (
        0.3 + min(abs(shape.skew or 0.0) / 3, 0.4) + min(shape.outlier_share * 3, 0.3)
    )
    if shape.bimodal_hint:
        value += 0.2
    return min(value, 1.0)


def _r(pair: CorrelationPair) -> float:
    return max(abs(pair.pearson), abs(pair.spearman))


def _pair_r(measures: list[ColumnFingerprint], fingerprint: DataFingerprint) -> float:
    """|r| of the first two bound measures (a pair the fingerprint did not list is weak)."""
    wanted = {measures[0].position, measures[1].position}
    for pair in fingerprint.correlations:
        if {pair.left, pair.right} == wanted:
            return _r(pair)
    return _UNLISTED_PAIR_R
