from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.advanced_charts import (
    BubbleChart,
    BubbleOptionBuilder,
    HeatmapChart,
    HeatmapOptionBuilder,
)
from uadas_core.visualization.base_option_builder import (
    COLOR_AXIS,
    COLOR_BACKGROUND,
    COLOR_SERIES,
    COLOR_TEXT,
    DIVERGING,
    validate_option,
)
from uadas_core.visualization.chart_fit import Renderer
from uadas_core.visualization.chart_registry import fit_for, option_builder_for
from uadas_core.visualization.continuous_charts import (
    ScatterChart,
    ScatterOptionBuilder,
)
from uadas_core.visualization.distribution_charts import (
    BoxPlotChart,
    BoxPlotOptionBuilder,
    HistogramChart,
    HistogramOptionBuilder,
)

_TOKENS = Path(__file__).resolve().parents[2] / "assets" / "design-tokens"


def _frame() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    n = 60
    return pd.DataFrame(
        {
            "price": rng.normal(50, 10, n).round(2),
            "units": rng.integers(1, 100, n),
            "weight": rng.uniform(0, 5, n).round(3),
            "region": rng.choice(["East", "West", "North"], n),
            "name": [f"p{i}" for i in range(n)],
        }
    )


@pytest.mark.parametrize(
    "name",
    ["scatter", "histogram", "box_plot", "heatmap", "bubble"],
)
def test_each_ported_chart_is_echarts_first(name: str) -> None:
    fit = fit_for(name)
    assert fit is not None
    assert fit.renderers[0] is Renderer.ECHARTS
    assert option_builder_for(name) is not None


def test_a_histogram_option_has_the_figure_counts() -> None:
    frame = _frame()
    option = HistogramOptionBuilder.build_option(frame, "price", bins=8)
    validate_option(option)
    trace = HistogramChart.build(frame, "price", bins=8).data[0]
    assert option["series"][0]["data"] == [int(v) for v in trace.y]
    assert option["xAxis"]["data"] == list(trace.customdata)
    assert sum(option["series"][0]["data"]) == len(frame)


def test_a_histogram_refuses_bad_bins_and_empty_values() -> None:
    with pytest.raises(ServiceError):
        HistogramOptionBuilder.build_option(_frame(), "price", bins=0)
    with pytest.raises(ServiceError):
        HistogramOptionBuilder.build_option(
            pd.DataFrame({"price": [np.nan, np.nan]}), "price"
        )


def test_a_grouped_box_option_matches_the_figure_quartiles() -> None:
    frame = _frame()
    option = BoxPlotOptionBuilder.build_option(frame, "price", "region")
    validate_option(option)
    figure = BoxPlotChart.build(frame, "price", "region")
    box = figure.data[0]
    rows = option["series"][0]["data"]
    assert len(rows) == len(box.q1)
    for row, q1, median, q3 in zip(rows, box.q1, box.median, box.q3, strict=True):
        assert row[1:4] == pytest.approx([q1, median, q3])
    outliers = option["series"][1]
    assert outliers["large"] is True


def test_a_scatter_option_carries_every_point() -> None:
    frame = _frame()
    option = ScatterOptionBuilder.build_option(frame, "price", "units")
    validate_option(option)
    trace = ScatterChart.build(frame, "price", "units").data[0]
    points = option["series"][0]["data"]
    assert [p[0] for p in points] == pytest.approx(list(trace.x))
    assert [p[1] for p in points] == pytest.approx(list(trace.y))
    assert option["series"][0]["large"] is True


def test_a_scatter_coloured_by_a_category_has_one_series_each() -> None:
    frame = _frame()
    option = ScatterOptionBuilder.build_option(
        frame, "price", "units", color_column="region"
    )
    validate_option(option)
    assert sorted(s["name"] for s in option["series"]) == ["East", "North", "West"]
    assert sum(len(s["data"]) for s in option["series"]) == len(frame)


def test_a_scatter_pin_is_its_own_series_left_out_of_the_legend() -> None:
    frame = _frame()
    option = ScatterOptionBuilder.build_option(
        frame, "price", "units", label_column="name", pin="p3"
    )
    validate_option(option)
    pinned = option["series"][-1]
    assert pinned["name"] == "Pinned: p3"
    assert pinned["data"][0]["name"] == "p3"
    assert pinned["itemStyle"]["color"] == COLOR_TEXT
    legend = option.get("legend", {}).get("data", [])
    assert "Pinned: p3" not in legend


def test_a_scatter_coloured_by_a_number_gets_a_visual_map() -> None:
    option = ScatterOptionBuilder.build_option(
        _frame(), "price", "units", color_column="weight"
    )
    validate_option(option)
    assert "visualMap" in option


def test_a_pivot_heatmap_option_has_the_figure_cells() -> None:
    frame = _frame().head(12)
    kwargs = {"row_column": "region", "column_column": "name", "value_column": "units"}
    option = HeatmapOptionBuilder.build_option(frame, **kwargs)
    validate_option(option)
    trace = HeatmapChart.build(frame, **kwargs).data[0]
    z = np.array(trace.z, dtype=float)
    for column, row, value in option["series"][0]["data"]:
        assert value == pytest.approx(z[row, column])
    assert len(option["series"][0]["data"]) == int(np.isfinite(z).sum())
    assert option["yAxis"]["inverse"] is True


def test_a_grid_heatmap_parts_its_cells_with_the_background() -> None:
    option = HeatmapOptionBuilder.build_option(
        _frame(), row_column="region", column_column="name", variant="grid"
    )
    validate_option(option)
    assert option["series"][0]["itemStyle"]["borderColor"] == COLOR_BACKGROUND


def test_a_correlation_heatmap_uses_the_diverging_scale() -> None:
    option = HeatmapOptionBuilder.build_option(_frame())
    validate_option(option)
    assert option["visualMap"]["min"] == -1.0
    assert option["visualMap"]["max"] == 1.0
    assert option["visualMap"]["inRange"]["color"] == DIVERGING


def test_a_bubble_option_sizes_like_the_figure() -> None:
    frame = _frame()
    option = BubbleOptionBuilder.build_option(frame, "price", "units", "weight")
    validate_option(option)
    BubbleChart.build(frame, "price", "units", "weight")
    items = option["series"][0]["data"]
    assert len(items) == len(frame)
    biggest = max(items, key=lambda item: item["value"][2])
    assert biggest["symbolSize"] == pytest.approx(40.0)
    assert min(item["symbolSize"] for item in items) >= 4


def test_a_bubble_refuses_a_negative_size() -> None:
    frame = _frame().assign(weight=-1.0)
    with pytest.raises(ServiceError):
        BubbleOptionBuilder.build_option(frame, "price", "units", "weight")


def test_the_option_tokens_match_the_generated_themes() -> None:
    echarts = json.loads((_TOKENS / "echarts-theme.json").read_text(encoding="utf-8"))
    plotly = json.loads((_TOKENS / "plotly-template.json").read_text(encoding="utf-8"))
    layout = plotly.get("layout", plotly)
    assert echarts["backgroundColor"] == COLOR_BACKGROUND
    assert echarts["color"][0] == COLOR_SERIES
    assert [stop[1] for stop in layout["colorscale"]["diverging"]] == DIVERGING
    text = json.dumps(echarts).lower()
    assert COLOR_TEXT in text
    assert COLOR_AXIS in text
