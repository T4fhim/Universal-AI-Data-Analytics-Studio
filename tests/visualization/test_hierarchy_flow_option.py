from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.advanced_charts import (
    FunnelChart,
    FunnelOptionBuilder,
    RadarChart,
    RadarOptionBuilder,
    TreemapChart,
    TreemapOptionBuilder,
    WaterfallChart,
    WaterfallOptionBuilder,
    _waterfall_pieces,
)
from uadas_core.visualization.base_option_builder import (
    COLOR_DECREASE,
    COLOR_INCREASE,
    validate_option,
)
from uadas_core.visualization.chart_fit import Renderer
from uadas_core.visualization.chart_registry import fit_for, option_builder_for

_TOKENS = Path(__file__).resolve().parents[2] / "assets" / "design-tokens"


def _sales() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "region": ["East", "East", "West", "West", "West", "North"],
            "product": ["A", "B", "A", "B", "C", "A"],
            "revenue": [10.0, 5.0, 7.0, 3.0, 2.0, 8.0],
        }
    )


@pytest.mark.parametrize("name", ["treemap", "radar", "waterfall", "funnel"])
def test_each_ported_chart_is_echarts_first(name: str) -> None:
    fit = fit_for(name)
    assert fit is not None and fit.renderers[0] is Renderer.ECHARTS
    assert option_builder_for(name) is not None


def test_a_treemap_nests_the_figure_leaves_and_sums_its_parents() -> None:
    frame = _sales()
    option = TreemapOptionBuilder.build_option(frame, ["region", "product"], "revenue")
    validate_option(option)
    roots = option["series"][0]["data"]
    assert [(r["name"], r["value"]) for r in roots] == [
        ("East", 15.0),
        ("West", 12.0),
        ("North", 8.0),
    ]
    for root in roots:
        assert root["value"] == sum(child["value"] for child in root["children"])
    trace = TreemapChart.build(frame, ["region", "product"], "revenue").data[0]
    leaves = {
        i: v
        for i, v, p in zip(trace.ids, trace.values, trace.parents, strict=True)
        if p
    }
    west = next(r for r in roots if r["name"] == "West")
    assert {c["name"]: c["value"] for c in west["children"]} == {
        name: leaves[f"West/{name}"] for name in ("A", "B", "C")
    }


def test_a_one_level_treemap_has_no_children_or_parent_labels() -> None:
    option = TreemapOptionBuilder.build_option(_sales(), ["region"], "revenue")
    validate_option(option)
    assert all("children" not in r for r in option["series"][0]["data"])
    assert option["series"][0]["levels"][1]["upperLabel"]["show"] is False


def test_a_treemap_refuses_a_negative_value() -> None:
    with pytest.raises(ServiceError):
        TreemapOptionBuilder.build_option(
            _sales().assign(revenue=-1.0), ["region"], "revenue"
        )


def test_a_radar_shares_one_scale_and_draws_every_row() -> None:
    frame = pd.DataFrame(
        {
            "team": ["North", "South"],
            "reach": [3.0, 5.0],
            "retention": [4.0, 2.0],
            "growth": [-1.0, 6.0],
        }
    )
    columns = ["reach", "retention", "growth"]
    option = RadarOptionBuilder.build_option(frame, "team", columns)
    validate_option(option)
    indicators = option["radar"]["indicator"]
    assert [i["name"] for i in indicators] == columns
    assert {(i["min"], i["max"]) for i in indicators} == {(-1.0, 6.0)}
    figure = RadarChart.build(frame, "team", columns)
    for item, trace in zip(option["series"][0]["data"], figure.data, strict=True):
        assert item["name"] == trace.name
        assert item["value"] == list(trace.r[:-1])
    with pytest.raises(ServiceError):
        RadarOptionBuilder.build_option(frame, "team", columns[:2])


def test_waterfall_pieces_draw_each_step_also_across_zero() -> None:
    totals, pieces = _waterfall_pieces([5.0, -8.0, -2.0, 7.0, 1.0])
    assert totals == [5.0, -3.0, -5.0, 2.0, 3.0]
    start = 0.0
    for i, end in enumerate(totals):
        up = pieces["Increase+"][i] + pieces["Decrease+"][i]
        down = pieces["Increase-"][i] + pieces["Decrease-"][i]
        top = pieces["Base+"][i] + up if up else pieces["Base-"][i] if down else 0.0
        bottom = pieces["Base-"][i] + down if down else pieces["Base+"][i]
        if up and down:
            top, bottom = up, down
        assert (min(top, bottom), max(top, bottom)) == pytest.approx(
            (min(start, end), max(start, end))
        )
        start = end


def test_a_waterfall_option_colours_by_direction_and_tabulates_the_steps() -> None:
    frame = pd.DataFrame(
        {"step": ["Start", "New", "Churn", "End"], "delta": [100, 40, -30, 110]}
    )
    option = WaterfallOptionBuilder.build_option(frame, "step", "delta")
    validate_option(option)
    colours = {s["name"]: s["itemStyle"]["color"] for s in option["series"]}
    assert colours == {
        "Base": "transparent",
        "Increase": COLOR_INCREASE,
        "Decrease": COLOR_DECREASE,
    }
    assert all(s["silent"] for s in option["series"] if s["name"] == "Base")
    assert option["dataset"]["source"][-1] == ["End", 110, 220]
    trace = WaterfallChart.build(frame, "step", "delta").data[0]
    assert option["xAxis"]["data"] == list(trace.x)


def test_a_funnel_keeps_the_row_order() -> None:
    frame = pd.DataFrame(
        {"stage": ["Visits", "Trials", "Paid"], "count": [1000, 250, 40]}
    )
    option = FunnelOptionBuilder.build_option(frame, "stage", "count")
    validate_option(option)
    series = option["series"][0]
    assert series["sort"] == "none" and series["max"] == 1000
    trace = FunnelChart.build(frame, "stage", "count").data[0]
    assert [d["name"] for d in series["data"]] == list(trace.y)
    assert [d["value"] for d in series["data"]] == list(trace.x)
    with pytest.raises(ServiceError):
        FunnelOptionBuilder.build_option(frame.assign(count=-1), "stage", "count")


def test_the_waterfall_colours_match_the_plotly_template() -> None:
    plotly = json.loads((_TOKENS / "plotly-template.json").read_text(encoding="utf-8"))
    waterfall = plotly["data"]["waterfall"][0]
    assert waterfall["increasing"]["marker"]["color"] == COLOR_INCREASE
    assert waterfall["decreasing"]["marker"]["color"] == COLOR_DECREASE
