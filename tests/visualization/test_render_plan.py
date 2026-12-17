# File: tests/visualization/test_render_plan.py
"""CI.4a: the render plan, and the equivalence that makes "reduce, do not sample" safe.

The equivalence test is the point (plan section 9.3): for every chart shape :func:`reduction_for` claims to
reduce, the *unchanged* builder must give the same figure (or refuse with the same message) from
:func:`apply_reduction`'s one-row-per-group frame as from the whole frame. Hypothesis draws the frames: missing
keys, missing values, negative values, more than fifteen categories (so the top-14 + "Other" fold runs), dates and
categorical dtypes. Values are multiples of 1/4, so every sum is exact in binary floating point and the comparison
can be exact: with arbitrary floats, summing per group first changes the last bits, which can swap two bars of
equal height (an inherent, harmless difference the API's executor will meet on real data).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.chart_fit import Renderer
from uadas_core.visualization.chart_registry import fit_for, get_chart
from uadas_core.visualization.render_plan import (
    GroupReduction,
    PlanReason,
    Strategy,
    apply_reduction,
    reduction_for,
    render_plan,
)

# The spec shapes CI.4 reduces: bar (plain, stacked, grouped, paired), pie (plain, panels), treemap, pivot heatmap.
_REDUCIBLE: list[tuple[str, dict[str, object]]] = [
    ("bar", {"category_column": "k1", "value_column": "v"}),
    ("bar", {"category_column": "k1", "series_column": "k2", "value_column": "v"}),
    (
        "bar",
        {
            "category_column": "k1",
            "series_column": "k2",
            "value_column": "v",
            "variant": "grouped",
        },
    ),
    (
        "bar",
        {
            "category_column": "k2",
            "series_column": "k3",
            "value_column": "v",
            "variant": "paired",
        },
    ),
    ("pie", {"category_column": "k2", "value_column": "v"}),
    ("pie", {"category_column": "k2", "panel_column": "k1", "value_column": "v"}),
    ("treemap", {"path_columns": ["k2", "k1"], "value_column": "v"}),
    ("heatmap", {"row_column": "k1", "column_column": "k2", "value_column": "v"}),
]
_LABELS = [f"c{i:02d}" for i in range(20)]


def _normalise(node: Any) -> Any:
    """A figure dict with arrays as lists, so two figures compare structurally."""
    if isinstance(node, dict):
        return {key: _normalise(value) for key, value in node.items()}
    if isinstance(node, list | tuple):
        return [_normalise(value) for value in node]
    if isinstance(node, np.ndarray):
        return [_normalise(value) for value in node.tolist()]
    if isinstance(node, np.generic):
        return node.item()
    return node


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, float) and isinstance(right, float):
        return (math.isnan(left) and math.isnan(right)) or left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same(left[k], right[k]) for k in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_same, left, right))
    return bool(left == right)


def _outcome(chart_type: str, frame: pd.DataFrame, spec: Mapping[str, object]) -> Any:
    try:
        figure = get_chart(chart_type).chart_class.build(frame, **spec)
    except ServiceError as error:
        return ("refused", str(error))
    return ("figure", _normalise(figure.to_dict()))


@st.composite
def _frames(draw: st.DrawFn) -> pd.DataFrame:
    rows = draw(st.integers(min_value=1, max_value=80))
    k1 = draw(st.lists(st.sampled_from([*_LABELS, None]), min_size=rows, max_size=rows))
    k2 = draw(
        st.lists(st.sampled_from(["x", "y", "z", None]), min_size=rows, max_size=rows)
    )
    k3 = draw(st.lists(st.sampled_from(["base", "cmp"]), min_size=rows, max_size=rows))
    quarters = st.one_of(
        st.integers(min_value=-400, max_value=4000).map(lambda q: q / 4), st.none()
    )
    v = draw(st.lists(quarters, min_size=rows, max_size=rows))
    frame = pd.DataFrame(
        {"k1": k1, "k2": k2, "k3": k3, "v": pd.Series(v, dtype="float64")}
    )
    if draw(st.booleans()):
        frame["k2"] = frame["k2"].astype("category")
    if draw(st.booleans()):
        # A date axis: labels become dates, ordered as dates, missing last.
        frame["k1"] = pd.to_datetime("2024-01-01") + pd.to_timedelta(
            frame["k1"].str[1:].astype("float64"), unit="D"
        )
    return frame


@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(frame=_frames(), shape=st.sampled_from(range(len(_REDUCIBLE))))
def test_property_the_reduced_frame_draws_the_same_figure(
    frame: pd.DataFrame, shape: int
) -> None:
    chart_type, spec = _REDUCIBLE[shape]
    reduction = reduction_for(chart_type, spec)
    assert reduction is not None
    try:
        reduced = apply_reduction(frame, reduction)
    except ServiceError as error:
        # The reduction refuses only what the builder refuses, with the same words (a treemap's negatives).
        assert _outcome(chart_type, frame, spec) == ("refused", str(error))
        return
    assert len(reduced) <= len(frame)
    full, small = _outcome(chart_type, frame, spec), _outcome(chart_type, reduced, spec)
    assert _same(full, small), (chart_type, spec)


def test_the_reduction_is_one_row_per_observed_group() -> None:
    frame = pd.DataFrame(
        {
            "region": pd.Categorical(["n", "s", "n", None], categories=["n", "s", "w"]),
            "sales": [1.0, 2.0, 3.0, 4.0],
        }
    )
    reduced = apply_reduction(frame, GroupReduction(("region",), "sales"))
    assert len(reduced) == 3  # n, s and the missing key; never the unobserved "w"
    assert reduced["sales"].sum() == 10.0
    assert isinstance(reduced["region"].dtype, pd.CategoricalDtype)


def test_a_group_whose_values_are_all_missing_stays_missing() -> None:
    frame = pd.DataFrame({"k": ["a", "a", "b"], "v": [np.nan, np.nan, 2.0]})
    reduced = apply_reduction(frame, GroupReduction(("k",), "v")).set_index("k")
    assert math.isnan(reduced.loc["a", "v"]) and reduced.loc["b", "v"] == 2.0


def test_a_frame_the_builder_would_refuse_is_left_for_the_builder() -> None:
    text = pd.DataFrame({"k": ["a", "b"], "v": ["1", "2"]})
    assert apply_reduction(text, GroupReduction(("k",), "v")) is text
    assert apply_reduction(text, GroupReduction(("k",), "missing")) is text


def test_only_the_sum_modes_reduce() -> None:
    assert reduction_for("bar", {"category_column": "k"}) is None  # counts rows
    assert reduction_for("pie", {"category_column": "k"}) is None
    assert reduction_for("heatmap", {"value_column": "v"}) is None  # correlation mode
    assert reduction_for("histogram", {"column": "v"}) is None
    assert reduction_for("line", {"x_column": "t", "y_column": "v"}) is None
    assert reduction_for("treemap", {"path_columns": "k", "value_column": "v"}) is None
    assert reduction_for(
        "treemap", {"path_columns": ["a", "b"], "value_column": "v"}
    ) == GroupReduction(("a", "b"), "v", non_negative=True)


@pytest.mark.parametrize(
    ("chart_type", "spec", "rows", "strategy", "reason"),
    [
        (
            "bar",
            {"category_column": "k", "value_column": "v"},
            5_000,
            Strategy.AS_IS,
            PlanReason.WITHIN_LIMIT,
        ),
        (
            "bar",
            {"category_column": "k", "value_column": "v"},
            5_001,
            Strategy.REDUCE,
            PlanReason.EXACT_REDUCTION,
        ),
        (
            "bar",
            {"category_column": "k"},
            1_000_000,
            Strategy.SAMPLE,
            PlanReason.COUNT_MODE,
        ),
        (
            "histogram",
            {"column": "v"},
            1_000_000,
            Strategy.SAMPLE,
            PlanReason.ROW_LEVEL,
        ),
        (
            "line",
            {"x_column": "t", "y_column": "v"},
            1_000_000,
            Strategy.SAMPLE,
            PlanReason.ROW_LEVEL,
        ),
    ],
)
def test_the_plan_follows_the_size_of_the_data(
    chart_type: str,
    spec: dict[str, object],
    rows: int,
    strategy: Strategy,
    reason: PlanReason,
) -> None:
    plan = render_plan(chart_type, fit_for(chart_type), spec, rows, max_rows=5_000)
    assert (plan.strategy, plan.reason) == (strategy, reason)
    fit = fit_for(chart_type)
    assert fit is not None and plan.renderer is fit.renderers[0]
    # A CI.8 wave puts ECharts first for the charts it ported (CI.8b: line, candlestick; CI.8c: bar, pie); the rest stay Plotly.
    ported = {
        "line",
        "candlestick",
        "bar",
        "pie",
        "scatter",
        "histogram",
        "box_plot",
        "heatmap",
        "bubble",
        "treemap",
        "radar",
        "waterfall",
        "funnel",
    }
    expected = Renderer.ECHARTS if chart_type in ported else Renderer.PLOTLY
    assert plan.renderer is expected


def test_a_chart_without_a_fit_is_drawn_by_plotly() -> None:
    plan = render_plan("plugin_chart", None, {}, 10, max_rows=5_000)
    assert plan.renderer is Renderer.PLOTLY and plan.strategy is Strategy.AS_IS
