from __future__ import annotations

import pandas as pd
import pytest

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.advanced_charts import KpiCardBuilder, KpiChart
from uadas_core.visualization.base_option_builder import validate_option
from uadas_core.visualization.chart_fit import Renderer
from uadas_core.visualization.chart_registry import fit_for


def _monthly() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "month": ["2024-03", "2024-01", "2024-02", None],
            "revenue": [130.0, 100.0, 120.5, 999.0],
        }
    )


def test_the_kpi_is_drawn_by_the_component_renderer_first() -> None:
    fit = fit_for("kpi")
    assert fit is not None
    assert fit.renderers == (Renderer.COMPONENT, Renderer.PLOTLY)


def test_the_card_has_the_figure_number_and_delta_in_period_order() -> None:
    frame = _monthly()
    props = KpiCardBuilder.build_option(frame, "revenue", x_column="month")
    validate_option(props)
    figure = KpiChart.build(frame, "revenue", x_column="month")
    indicator = figure.data[-1]
    assert props["value"] == indicator.value == 130.0
    assert props["previous"] == indicator.delta.reference == 120.5
    assert props["decimals"] == 2
    assert props["points"] == [
        ["2024-01", 100.0],
        ["2024-02", 120.5],
        ["2024-03", 130.0],
    ]
    assert props["kind"] == "kpi" and props["variant"] == "line"
    assert props["label"] == "revenue" and props["period"] == "month"


def test_without_a_period_the_rows_are_the_order_and_one_value_has_no_delta() -> None:
    props = KpiCardBuilder.build_option(pd.DataFrame({"n": [4]}), "n", variant="bars")
    assert props["points"] == [["1", 4]]
    assert props["previous"] is None and props["decimals"] == 0
    assert props["variant"] == "bars"


def test_a_missing_value_is_a_gap_and_the_latest_is_the_last_known() -> None:
    props = KpiCardBuilder.build_option(pd.DataFrame({"n": [1.0, 3.0, None]}), "n")
    assert props["points"][-1] == ["3", None]
    assert props["value"] == 3.0 and props["previous"] == 1.0


def test_the_card_refuses_what_the_figure_refuses() -> None:
    with pytest.raises(ServiceError):
        KpiCardBuilder.build_option(_monthly(), "revenue", variant="spark")
    with pytest.raises(ServiceError):
        KpiCardBuilder.build_option(pd.DataFrame({"n": [None]}), "n")
