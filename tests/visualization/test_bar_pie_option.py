from __future__ import annotations

import pandas as pd
import pytest

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.base_option_builder import OptionError, validate_option
from uadas_core.visualization.categorical_charts import (
    BarChart,
    BarOptionBuilder,
    PieChart,
    PieOptionBuilder,
)
from uadas_core.visualization.chart_fit import Renderer
from uadas_core.visualization.chart_registry import fit_for, option_builder_for


def _sales() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "region": ["East", "West", "East", "North", "West", "North", "East"],
            "channel": ["Web", "Retail", "Retail", "Web", "Web", "Partner", "Web"],
            "year": ["2024", "2025", "2025", "2024", "2024", "2025", "2024"],
            "revenue": [10.5, 20.0, 5.25, 7.0, 3.0, 8.0, 1.0],
        }
    )


def _numbers(values: object) -> list[float]:
    return [float(v) for v in values]  # type: ignore[attr-defined]


def test_a_plain_bar_draws_the_figure_bars() -> None:
    frame = _sales()
    option = BarOptionBuilder.build_option(frame, "region", value_column="revenue")
    validate_option(option)
    figure = BarChart.build(frame, "region", value_column="revenue")
    trace = figure.data[0]
    assert option["xAxis"]["data"] == list(trace.x)
    assert _numbers(option["series"][0]["data"]) == _numbers(trace.y)
    assert option["title"]["text"] == figure.layout.title.text
    assert "legend" not in option and "aria" not in option


def test_a_count_bar_counts_rows() -> None:
    option = BarOptionBuilder.build_option(_sales(), "channel")
    assert option["series"][0]["data"] == [4, 2, 1]
    assert option["yAxis"]["name"] == "Count"


def test_stacked_bars_with_an_incomplete_bucket_match_the_figure() -> None:
    frame = _sales()
    spec = {
        "series_column": "channel",
        "value_column": "revenue",
        "incomplete_from": "West",
    }
    option = BarOptionBuilder.build_option(frame, "region", **spec)
    validate_option(option)
    figure = BarChart.build(frame, "region", **spec)
    assert [s["name"] for s in option["series"]] == [t.name for t in figure.data]
    for series, trace in zip(option["series"], figure.data, strict=True):
        assert _numbers(series["data"]) == _numbers(trace.y)
        assert series["stack"] == "total"
    incomplete = option["series"][-1]
    assert incomplete["itemStyle"]["decal"]["color"]
    assert all(
        s["itemStyle"]["decal"] == {"symbol": "none"} for s in option["series"][:-1]
    )
    assert option["aria"] == {"decal": {"show": True}}


def test_grouped_bars_sit_side_by_side_with_one_pattern_each() -> None:
    frame = _sales()
    spec = {"series_column": "channel", "value_column": "revenue", "variant": "grouped"}
    option = BarOptionBuilder.build_option(frame, "region", **spec)
    validate_option(option)
    figure = BarChart.build(frame, "region", **spec)
    assert [s["name"] for s in option["series"]] == [t.name for t in figure.data]
    assert all("stack" not in s for s in option["series"])
    decals = [s["itemStyle"]["decal"] for s in option["series"]]
    assert decals[0] == {"symbol": "none"} and all("color" in d for d in decals[1:])
    assert len({str(d) for d in decals}) == len(decals)
    assert option["legend"] == {"top": 28}


def test_paired_bars_are_horizontal_with_their_values_written() -> None:
    frame = _sales()
    spec = {"series_column": "year", "value_column": "revenue", "variant": "paired"}
    option = BarOptionBuilder.build_option(frame, "region", **spec)
    validate_option(option)
    figure = BarChart.build(frame, "region", **spec)
    assert option["yAxis"]["type"] == "category" and option["yAxis"]["inverse"] is True
    assert option["yAxis"]["data"] == list(figure.data[0].y)
    assert option["xAxis"]["type"] == "value"
    for series, trace in zip(option["series"], figure.data, strict=True):
        assert _numbers(series["data"]) == _numbers(trace.x)
        assert series["label"]["formatter"] == {"$fmt": "fixed2"}


def test_the_bar_builder_refuses_what_the_chart_refuses() -> None:
    spec = {"series_column": "channel", "value_column": "revenue", "variant": "paired"}
    with pytest.raises(ServiceError):
        BarOptionBuilder.build_option(_sales(), "region", **spec)
    with pytest.raises(ServiceError):
        BarChart.build(_sales(), "region", **spec)


def test_a_pie_draws_the_figure_slices() -> None:
    frame = _sales()
    option = PieOptionBuilder.build_option(frame, "channel", value_column="revenue")
    validate_option(option)
    trace = PieChart.build(frame, "channel", value_column="revenue").data[0]
    items = option["series"][0]["data"]
    assert [i["name"] for i in items] == list(trace.labels)
    assert _numbers(i["value"] for i in items) == _numbers(trace.values)


def test_a_donut_writes_the_figure_total_in_its_hole() -> None:
    frame = _sales()
    spec = {"value_column": "revenue", "variant": "donut"}
    option = PieOptionBuilder.build_option(frame, "channel", **spec, title="Mix")
    validate_option(option)
    figure = PieChart.build(frame, "channel", **spec)
    chart_title, total = option["title"]
    assert chart_title["text"] == "Mix"
    assert (
        total["text"] == "54.75" and total["text"] in figure.layout.annotations[0].text
    )
    assert total["subtext"] == "revenue"
    assert option["series"][0]["radius"] == ["36%", "60%"]


def test_a_pie_grid_draws_one_pie_per_panel_with_the_same_slices() -> None:
    frame = _sales()
    spec = {"value_column": "revenue", "panel_column": "region"}
    option = PieOptionBuilder.build_option(frame, "channel", **spec)
    validate_option(option)
    figure = PieChart.build(frame, "channel", **spec)
    assert [s["name"] for s in option["series"]] == [t.name for t in figure.data]
    for series, trace in zip(option["series"], figure.data, strict=True):
        assert [i["name"] for i in series["data"]] == list(trace.labels)
        assert _numbers(i["value"] for i in series["data"]) == _numbers(trace.values)
        for place in [*series["center"], series["radius"]]:
            assert 0 < float(place.rstrip("%")) < 100
    assert [t["text"] for t in option["title"][1:]] == [t.name for t in figure.data]


@pytest.mark.parametrize("chart_type", ["bar", "pie"])
def test_bar_and_pie_are_drawn_by_echarts_first(chart_type: str) -> None:
    fit = fit_for(chart_type)
    assert fit is not None and fit.renderers == (Renderer.ECHARTS, Renderer.PLOTLY)
    assert option_builder_for(chart_type) in (BarOptionBuilder, PieOptionBuilder)


def test_decals_are_allowed_only_when_every_series_sets_its_own() -> None:
    explicit = {
        "aria": {"decal": {"show": True}},
        "series": [
            {"type": "bar", "itemStyle": {"decal": {"symbol": "none"}}},
            {"type": "bar", "itemStyle": {"decal": {"symbol": "rect"}}},
        ],
    }
    validate_option(explicit)
    explicit["series"].append({"type": "bar"})
    with pytest.raises(OptionError, match="default decal"):
        validate_option(explicit)
