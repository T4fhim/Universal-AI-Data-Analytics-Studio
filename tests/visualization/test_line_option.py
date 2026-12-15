# File: tests/visualization/test_line_option.py
"""The line chart's ECharts option (chart intelligence, CI.8b): the first chart ported to the core renderer.

The equivalence tests are the point: :class:`LineChart` (Plotly) and :class:`LineOptionBuilder` (ECharts) read the
same shaped data, so every point the figure draws is a point the option draws, and a renderer switch cannot
change a number a user reads.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.base_option_builder import (
    axis_values,
    number_values,
    validate_option,
)
from uadas_core.visualization.chart_fit import Renderer
from uadas_core.visualization.chart_registry import get_chart, option_builder_for
from uadas_core.visualization.continuous_charts import LineChart, LineOptionBuilder


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "day": pd.date_range("2026-01-01", periods=5, freq="D"),
            "step": [1, 2, 3, 4, 5],
            "sales": [10.5, np.nan, 12.25, 11.0, 13.0],
            "units": [3, 4, 5, 6, 7],
        }
    )


def _figure_points(figure: object) -> list[list[object]]:
    # The trace's own arrays: Plotly 6's to_json base64-encodes numeric arrays, so its JSON is no oracle.
    trace = figure.data[0]  # type: ignore[attr-defined]
    ys = [None if pd.isna(y) else float(y) for y in trace.y]
    return [[int(x), y] for x, y in zip(trace.x, ys, strict=True)]


@pytest.mark.parametrize("x_column", ["step", None])
def test_the_option_draws_exactly_the_points_of_the_figure(
    x_column: str | None,
) -> None:
    frame = _frame()
    option = LineOptionBuilder.build_option(frame, "sales", x_column=x_column)
    validate_option(option)
    figure = LineChart.build(frame, "sales", x_column=x_column)
    # Plotly writes a missing y as null, as the option does.
    assert option["series"][0]["data"] == _figure_points(figure)
    assert option["xAxis"]["type"] == "value"
    assert option["xAxis"]["name"] == (x_column or "Index")
    assert option["title"]["text"] == figure.layout.title.text


def test_a_datetime_axis_is_a_time_axis_of_iso_text() -> None:
    option = LineOptionBuilder.build_option(_frame(), "units", x_column="day")
    validate_option(option)
    assert option["xAxis"]["type"] == "time"
    assert option["series"][0]["data"][0] == ["2026-01-01T00:00:00", 3]


def test_values_are_plain_json_with_gaps_for_missing_and_non_finite() -> None:
    assert number_values(pd.Series([1.5, np.nan, math.inf])) == [1.5, None, None]
    ints = number_values(pd.Series([1, 2], dtype="int64"))
    assert ints == [1, 2] and all(type(v) is int for v in ints)
    assert axis_values(pd.Series(["a", None]))[1] == "category"
    assert axis_values(pd.Series([True, False])) == (["True", "False"], "category")


def test_the_area_fills_and_dots_the_same_point_as_the_figure() -> None:
    # The last row has no value, so the dot belongs on the row before it, in both renderers.
    frame = _frame().assign(sales=[10.5, np.nan, 12.25, 11.0, np.nan])
    option = LineOptionBuilder.build_option(
        frame, "sales", x_column="step", variant="area"
    )
    validate_option(option)
    figure = LineChart.build(frame, "sales", x_column="step", variant="area")
    series = option["series"][0]
    assert series["areaStyle"] == {} and series["clip"] is False
    sizes = [p["symbolSize"] if isinstance(p, dict) else 0 for p in series["data"]]
    assert sizes == list(figure.data[0].marker.size) == [0, 0, 0, 8, 0]
    points = [p["value"] if isinstance(p, dict) else p for p in series["data"]]
    assert points == _figure_points(figure)


def test_the_dual_axis_line_draws_both_figure_traces_on_two_axes() -> None:
    frame = _frame()
    option = LineOptionBuilder.build_option(
        frame, "sales", x_column="step", y2_column="units"
    )
    validate_option(option)
    figure = LineChart.build(frame, "sales", x_column="step", y2_column="units")
    first, second = option["series"]
    assert first["data"] == _figure_points(figure)
    assert second["data"] == [
        [x, int(y)] for x, y in zip(figure.data[1].x, figure.data[1].y, strict=True)
    ]
    assert (first["name"], second["name"]) == ("sales", "units")
    assert second["yAxisIndex"] == 1
    assert [axis["name"] for axis in option["yAxis"]] == ["sales", "units"]
    assert option["yAxis"][1]["splitLine"] == {"show": False}
    assert option["title"]["text"] == figure.layout.title.text


def test_the_builder_refuses_what_the_chart_refuses() -> None:
    with pytest.raises(ServiceError):
        LineOptionBuilder.build_option(_frame(), "missing")
    with pytest.raises(ServiceError):
        LineOptionBuilder.build_option(
            _frame(), "sales", x_column="step", variant="bogus"
        )


def test_the_line_is_ported_echarts_first_with_plotly_as_its_fallback() -> None:
    fit = get_chart("line").fit
    assert fit is not None and fit.renderers == (Renderer.ECHARTS, Renderer.PLOTLY)
    assert option_builder_for("line") is LineOptionBuilder
