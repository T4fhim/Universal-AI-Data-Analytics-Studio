# File: uadas_core/visualization/render_plan.py
"""How to draw one chart for *this much* data: the renderer, and whether to reduce, sample or draw as is (CI.4a).

``plans/phase-4-chart-intelligence.md`` sections 3.6, 9.3 and 9.6, and the CI.4 decisions in section 6. Today the
API's chart render reads the *first* ``render_max_rows`` rows of a file and builds the chart over them, so a bar's
totals on a 1M-row file are the totals of its first 5,000 rows. The rule this module states is **reduce, do not
sample**: a chart whose numbers are sums per group gets an exact reduction of the whole file (one row per group,
done by a worker job in the API, CI.4b), and the *unchanged* :meth:`BaseChart.build` draws the same figure from it.

Why the reduction is described here, in the core, and only executed in the API: whether a chart can be reduced
is a fact about what its builder computes, which this package owns, and the equivalence test that proves it
(``tests/visualization/test_render_plan.py``) must run next to the builders it is about. :func:`apply_reduction`
is the pandas reference the API's pyarrow executor is checked against.

Which charts reduce, and why only these: the unchanged builder gives the same figure from a reduced frame only
when its aggregate ``f`` satisfies ``f({f(group)}) == f(group)``, with one row per group. A *sum* does (pre-summed
with ``min_count=1``, an all-missing group stays missing, which every builder's own sum then treats exactly as it
treats the raw group). A *count* does not: the builders count rows (``value_counts``, a series of ones), so a
reduced frame would count groups. Raw-row charts (histogram, box plot, scatter) and charts that depend on the
file's row order (KPI, funnel, waterfall, line) cannot be pre-summed at all. So in CI.4 only the sum modes of the
bar (plain, stacked, grouped, paired), the pie (plain and panels), the treemap and the pivot heatmap reduce;
everything else keeps today's sample until its ECharts option builder takes reduced input natively (CI.8).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

import pandas as pd

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.chart_fit import ChartFit, Renderer

# Bump on ANY change to which charts reduce or how: a cached reduced frame is keyed on it (CI.4b).
REDUCER_VERSION = 1


class Strategy(StrEnum):
    """What the render does with the data."""

    AS_IS = "as_is"  # the whole dataset fits under the row limit: build over it
    REDUCE = "reduce"  # an exact reduction (one row per group) of the whole dataset
    SAMPLE = "sample"  # a bounded sample; the chart is disclosed as partial


class PlanReason(StrEnum):
    """Why the plan was chosen. A closed set, so a reason never carries tenant text."""

    WITHIN_LIMIT = "within_limit"
    EXACT_REDUCTION = "exact_reduction"
    COUNT_MODE = "count_mode"  # the builder counts rows; not reducible until CI.8
    ROW_LEVEL = "row_level"  # the builder needs every row or the file's order


@dataclass(frozen=True, slots=True)
class RenderPlan:
    """The render's renderer, strategy and the closed reason for both."""

    renderer: Renderer
    strategy: Strategy
    reason: PlanReason


@dataclass(frozen=True, slots=True)
class GroupReduction:
    """An exact reduction the unchanged builder gives the same figure from: sum ``value`` per ``keys``.

    Attributes:
        keys: The columns whose combinations become the reduced rows, as the spec names them.
        value: The summed column.
        non_negative: The builder refuses any negative value (a treemap's area). A sum can hide one, so the
            reduction must refuse it first, with the builder's own message.
    """

    keys: tuple[str, ...]
    value: str
    non_negative: bool = False


def _column(spec: Mapping[str, object], field: str) -> str | None:
    value = spec.get(field)
    return value if isinstance(value, str) and value else None


def reduction_for(chart_type: str, spec: Mapping[str, object]) -> GroupReduction | None:
    """The exact reduction for ``chart_type`` drawn with ``spec``, or ``None`` when it has none.

    ``spec`` holds the builder's keyword arguments (a ``ChartSpec``'s parameters). Only the sum modes reduce (see
    the module docstring); a spec without a value column counts rows and does not.
    """
    value = _column(spec, "value_column")
    if value is None:
        return None
    if chart_type == "bar":
        category = _column(spec, "category_column")
        if category is None:
            return None
        series = _column(spec, "series_column")
        return GroupReduction((category, *((series,) if series else ())), value)
    if chart_type == "pie":
        category = _column(spec, "category_column")
        if category is None:
            return None
        panel = _column(spec, "panel_column")
        return GroupReduction((category, *((panel,) if panel else ())), value)
    if chart_type == "treemap":
        path = spec.get("path_columns")
        if not isinstance(path, Sequence) or isinstance(path, str) or not path:
            return None
        if not all(isinstance(column, str) and column for column in path):
            return None
        return GroupReduction(tuple(str(c) for c in path), value, non_negative=True)
    if chart_type == "heatmap":
        row, column = _column(spec, "row_column"), _column(spec, "column_column")
        if row is None or column is None:
            return None  # the correlation mode takes no columns and cannot reduce
        return GroupReduction((row, column), value)
    return None


def render_plan(
    chart_type: str,
    fit: ChartFit | None,
    spec: Mapping[str, object],
    row_count: int,
    max_rows: int,
) -> RenderPlan:
    """Choose the renderer and the data strategy for one render. Pure: the same input always gives the same plan.

    Args:
        chart_type: The registry key.
        fit: The chart's fit, whose ``renderers`` are in preference order; ``None`` (a plugin chart that declared
            none) is drawn by Plotly, which draws every built-in today.
        spec: The builder's keyword arguments.
        row_count: The dataset's total rows.
        max_rows: The most rows a synchronous render builds over (``ApiConfig.render_max_rows``).

    The plan is computed at render time and never stored with the chart, so it follows the data: the same spec
    is drawn as is on a small dataset and reduced on a large one.
    """
    renderer = fit.renderers[0] if fit is not None else Renderer.PLOTLY
    if row_count <= max_rows:
        return RenderPlan(renderer, Strategy.AS_IS, PlanReason.WITHIN_LIMIT)
    if reduction_for(chart_type, spec) is not None:
        return RenderPlan(renderer, Strategy.REDUCE, PlanReason.EXACT_REDUCTION)
    counts_rows = chart_type in ("bar", "pie", "heatmap") and not _column(
        spec, "value_column"
    )
    reason = PlanReason.COUNT_MODE if counts_rows else PlanReason.ROW_LEVEL
    return RenderPlan(renderer, Strategy.SAMPLE, reason)


def apply_reduction(frame: pd.DataFrame, reduction: GroupReduction) -> pd.DataFrame:
    """The reference reduction: one row per observed combination of ``keys``, ``value`` summed (pandas).

    The result keeps the original column names and dtypes, so the unchanged builder takes it in place of the
    whole frame. Missing keys stay a group of their own (``dropna=False``), as the builders draw them; a group
    whose values are all missing sums to missing (``min_count=1``), which the builder's own sum turns into exactly
    what it makes of the raw group; ``observed=True`` keeps unobserved levels of a categorical key out, since a
    builder that labels by text never sees them.

    A frame the builder would refuse anyway (a missing column, a non-numeric value) is returned unchanged, so the
    user sees the builder's own error rather than one from the reduction.

    Raises:
        ServiceError: With the builder's own message, when the reduction needs non-negative values and the frame
            has a negative one (a sum would hide it from the builder).
    """
    keys = list(reduction.keys)
    named = [*keys, reduction.value]
    if not set(named) <= set(frame.columns) or len(set(named)) != len(named):
        return frame  # nothing to reduce: the builder reports a missing or repeated column itself
    values = frame[reduction.value]
    if not pd.api.types.is_numeric_dtype(values):
        return frame  # the builder refuses a non-numeric value with its own message
    if reduction.non_negative and bool((values < 0).any()):
        raise ServiceError(
            f"value_column '{reduction.value}' contains negative "
            f"values; a treemap segment cannot have negative area."
        )
    reduced = (
        frame.groupby(keys, dropna=False, observed=True, sort=True)[reduction.value]
        .sum(min_count=1)
        .reset_index()
    )
    for column in keys:
        if isinstance(frame[column].dtype, pd.CategoricalDtype):
            reduced[column] = reduced[column].astype(frame[column].dtype)
    return reduced
