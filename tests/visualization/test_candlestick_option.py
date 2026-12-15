# File: tests/visualization/test_candlestick_option.py
"""The candlestick's ECharts option (chart intelligence, CI.8b), proved against its Plotly figure.

The trap these tests exist for: ECharts orders a candle open, close, low, high, and Plotly (and the spec) open,
high, low, close. A swapped pair still draws plausible candles, so the check is value by value against the
figure's own trace, not a look at a picture.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.advanced_charts import (
    CandlestickChart,
    CandlestickOptionBuilder,
)
from uadas_core.visualization.base_option_builder import validate_option
from uadas_core.visualization.chart_fit import Renderer
from uadas_core.visualization.chart_registry import get_chart, option_builder_for

_SPEC = {
    "x_column": "day",
    "open_column": "o",
    "high_column": "h",
    "low_column": "l",
    "close_column": "c",
}


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "day": pd.date_range("2026-03-02", periods=4, freq="D"),
            # Every column distinct, so a swapped pair cannot pass by accident.
            "o": [10.0, 11.0, np.nan, 12.5],
            "h": [13.0, 14.0, 15.0, 16.0],
            "l": [8.0, 9.0, 9.5, 10.0],
            "c": [11.0, 10.5, 12.0, 15.5],
            "v": [100, 250, 175, 300],
        }
    )


def _iso(x: object) -> str:
    return pd.Timestamp(x).isoformat()  # type: ignore[arg-type]


def _nullable(values: object) -> list[float | None]:
    return [None if pd.isna(v) else float(v) for v in values]  # type: ignore[attr-defined]


def test_each_candle_is_the_figures_candle_in_echarts_order() -> None:
    frame = _frame()
    option = CandlestickOptionBuilder.build_option(frame, **_SPEC)
    validate_option(option)
    trace = CandlestickChart.build(frame, **_SPEC).data[0]
    expected = [
        [_iso(x), o, c, low, h]
        for x, o, c, low, h in zip(
            trace.x,
            _nullable(trace.open),
            _nullable(trace.close),
            _nullable(trace.low),
            _nullable(trace.high),
            strict=True,
        )
    ]
    (candles,) = option["series"]
    assert candles["data"] == expected
    assert candles["encode"] == {"x": 0, "y": [1, 2, 3, 4]}
    assert option["xAxis"]["type"] == "time"
    assert option["yAxis"]["scale"] is True


def test_the_volume_is_a_second_grid_under_the_candles() -> None:
    frame = _frame()
    option = CandlestickOptionBuilder.build_option(frame, volume_column="v", **_SPEC)
    validate_option(option)
    figure = CandlestickChart.build(frame, volume_column="v", **_SPEC)
    assert len(option["grid"]) == 2
    candles, volume = option["series"]
    assert candles["type"] == "candlestick" and "xAxisIndex" not in candles
    assert (volume["xAxisIndex"], volume["yAxisIndex"]) == (1, 1)
    assert volume["data"] == [
        [_iso(x), int(y)]
        for x, y in zip(figure.data[1].x, figure.data[1].y, strict=True)
    ]
    assert [axis["gridIndex"] for axis in option["xAxis"]] == [0, 1]
    assert option["yAxis"][1]["name"] == "v"
    assert option["title"]["text"] == figure.layout.title.text


def test_the_builder_refuses_what_the_chart_refuses() -> None:
    with pytest.raises(ServiceError):
        CandlestickOptionBuilder.build_option(
            _frame(), **{**_SPEC, "open_column": "missing"}
        )
    with pytest.raises(ServiceError):
        CandlestickOptionBuilder.build_option(
            _frame().assign(v=["a", "b", "c", "d"]), volume_column="v", **_SPEC
        )


def test_the_candlestick_is_ported_echarts_first_with_plotly_as_its_fallback() -> None:
    fit = get_chart("candlestick").fit
    assert fit is not None and fit.renderers == (Renderer.ECHARTS, Renderer.PLOTLY)
    assert option_builder_for("candlestick") is CandlestickOptionBuilder
