# File: uadas_core/visualization/distribution_charts.py
"""Histogram and box plot charts for a numeric column's distribution."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
import plotly.graph_objects as go

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.base_chart import BaseChart, validate_columns
from uadas_core.visualization.base_option_builder import (
    COLOR_SERIES,
    BaseOptionBuilder,
    number_values,
)

_WHISKER = 1.5
_MAX_AUTO_BINS = 200


def _finite(values: pd.Series) -> np.ndarray:
    numbers = pd.to_numeric(values, errors="coerce").to_numpy(dtype=float)
    return numbers[np.isfinite(numbers)]


def _edge(value: float, decimals: int) -> str:
    return f"{value:,.{decimals}f}"


@dataclass(frozen=True)
class _Bins:
    edges: np.ndarray
    counts: np.ndarray
    title: str
    column: str

    @property
    def labels(self) -> list[str]:
        width = float(np.min(np.diff(self.edges))) if self.edges.size > 1 else 0.0
        decimals = max(0, 1 - math.floor(math.log10(width))) if width > 0 else 2
        return [
            f"{_edge(lo, decimals)} to {_edge(hi, decimals)}"
            for lo, hi in zip(self.edges[:-1], self.edges[1:], strict=True)
        ]


def _shape_histogram(
    dataframe: pd.DataFrame, column: str, bins: int | None, title: str | None
) -> _Bins:
    validate_columns(dataframe, column)
    if not pd.api.types.is_numeric_dtype(dataframe[column]):
        raise ServiceError(
            f"Column '{column}' must be numeric for a histogram; "
            f"has dtype {dataframe[column].dtype}."
        )
    if bins is not None and bins < 1:
        raise ServiceError("bins must be at least 1.")
    values = _finite(dataframe[column])
    if values.size == 0:
        raise ServiceError(f"Column '{column}' has no finite values to chart.")
    low, high = float(values.min()), float(values.max())
    if not math.isfinite(high - low):
        edges = np.linspace(low / 2, high / 2, (bins or _MAX_AUTO_BINS // 10) + 1) * 2
    elif bins is not None:
        edges = np.histogram_bin_edges(values, bins=bins)
    else:
        edges = np.histogram_bin_edges(values, bins="auto")
        if edges.size - 1 > _MAX_AUTO_BINS:
            edges = np.histogram_bin_edges(values, bins=_MAX_AUTO_BINS)
    counts, _ = np.histogram(values, bins=edges)
    return _Bins(edges, counts, title or f"Distribution of {column}", column)


class HistogramChart(BaseChart):
    """A histogram of a numeric column's value distribution."""

    @classmethod
    def build(
        cls,
        dataframe: pd.DataFrame,
        column: str,
        bins: int | None = None,
        title: str | None = None,
    ) -> go.Figure:
        """Build a histogram.

        Args:
            dataframe: The data to chart.
            column: The numeric column to bin.
            bins: Number of bins. If omitted, numpy's ``auto`` rule chooses.
            title: Chart title.

        Raises:
            ServiceError: If ``column`` does not exist, is not numeric or has no
                finite value, or ``bins`` is below 1.
        """
        shape = _shape_histogram(dataframe, column, bins, title)
        edges = shape.edges
        fig = go.Figure(
            data=[
                go.Bar(
                    x=edges[:-1] / 2 + edges[1:] / 2,
                    y=shape.counts,
                    width=np.diff(edges),
                    customdata=shape.labels,
                    name=column,
                )
            ]
        )
        fig.update_layout(
            title=shape.title, xaxis_title=column, yaxis_title="Count", bargap=0
        )
        return fig


class HistogramOptionBuilder(BaseOptionBuilder):
    @classmethod
    def build_option(
        cls,
        dataframe: pd.DataFrame,
        column: str,
        bins: int | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        shape = _shape_histogram(dataframe, column, bins, title)
        return {
            "title": {"text": shape.title},
            "tooltip": {"trigger": "axis"},
            "xAxis": {
                "type": "category",
                "name": column,
                "nameLocation": "middle",
                "nameGap": 30,
                "data": shape.labels,
            },
            "yAxis": {
                "type": "value",
                "name": "Count",
                "nameLocation": "middle",
                "nameGap": 45,
            },
            "series": [
                {
                    "type": "bar",
                    "name": column,
                    "barCategoryGap": "0%",
                    "data": [int(c) for c in shape.counts],
                }
            ],
        }


@dataclass(frozen=True)
class _Box:
    name: str
    low: float
    q1: float
    median: float
    q3: float
    high: float
    outliers: list[float]


@dataclass(frozen=True)
class _Boxes:
    boxes: list[_Box]
    value_column: str
    group_column: str | None
    title: str


def _box_of(name: str, values: np.ndarray) -> _Box:
    q1, median, q3 = (float(v) for v in np.percentile(values, [25, 50, 75]))
    reach = _WHISKER * (q3 - q1)
    inside = values[(values >= q1 - reach) & (values <= q3 + reach)]
    outside = values[(values < q1 - reach) | (values > q3 + reach)]
    return _Box(
        name=name,
        low=float(inside.min()),
        q1=q1,
        median=median,
        q3=q3,
        high=float(inside.max()),
        outliers=[float(v) for v in np.sort(outside)],
    )


def _shape_box(
    dataframe: pd.DataFrame,
    value_column: str,
    group_column: str | None,
    title: str | None,
) -> _Boxes:
    columns_to_check = [value_column] + ([group_column] if group_column else [])
    validate_columns(dataframe, *columns_to_check)
    if not pd.api.types.is_numeric_dtype(dataframe[value_column]):
        raise ServiceError(
            f"value_column '{value_column}' must be numeric; "
            f"has dtype {dataframe[value_column].dtype}."
        )
    if group_column:
        labels = dataframe[group_column].astype(str)
        groups = [
            (name, _finite(dataframe.loc[labels == name, value_column]))
            for name in pd.unique(labels)
        ]
    else:
        groups = [(value_column, _finite(dataframe[value_column]))]
    boxes = [_box_of(name, values) for name, values in groups if values.size]
    if not boxes:
        raise ServiceError(f"Column '{value_column}' has no finite values to chart.")
    return _Boxes(
        boxes=boxes,
        value_column=value_column,
        group_column=group_column,
        title=title
        or (
            f"{value_column} by {group_column}"
            if group_column
            else f"Distribution of {value_column}"
        ),
    )


class BoxPlotChart(BaseChart):
    """A box plot of a numeric column, optionally grouped by a categorical column."""

    @classmethod
    def build(
        cls,
        dataframe: pd.DataFrame,
        value_column: str,
        group_column: str | None = None,
        title: str | None = None,
    ) -> go.Figure:
        """Build a box plot.

        Args:
            dataframe: The data to chart.
            value_column: The numeric column to summarize.
            group_column: If given, produces one box per distinct
                value in this column, side by side. If omitted,
                produces a single box for the whole column.
            title: Chart title.

        Raises:
            ServiceError: If a named column does not exist, or
                ``value_column`` is not numeric or has no finite value.
        """
        shape = _shape_box(dataframe, value_column, group_column, title)
        boxes = shape.boxes
        fig = go.Figure(
            data=[
                go.Box(
                    x=[b.name for b in boxes],
                    q1=[b.q1 for b in boxes],
                    median=[b.median for b in boxes],
                    q3=[b.q3 for b in boxes],
                    lowerfence=[b.low for b in boxes],
                    upperfence=[b.high for b in boxes],
                    name=value_column,
                    showlegend=False,
                )
            ]
        )
        outliers = [(b.name, v) for b in boxes for v in b.outliers]
        if outliers:
            fig.add_trace(
                go.Scatter(
                    x=[name for name, _ in outliers],
                    y=[v for _, v in outliers],
                    mode="markers",
                    name="Outliers",
                    showlegend=False,
                )
            )
        fig.update_layout(title=shape.title, yaxis_title=value_column)
        return fig


class BoxPlotOptionBuilder(BaseOptionBuilder):
    @classmethod
    def build_option(
        cls,
        dataframe: pd.DataFrame,
        value_column: str,
        group_column: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        shape = _shape_box(dataframe, value_column, group_column, title)
        boxes = shape.boxes
        series: list[dict[str, Any]] = [
            {
                "type": "boxplot",
                "name": value_column,
                "itemStyle": {
                    "color": f"{COLOR_SERIES}80",
                    "borderColor": COLOR_SERIES,
                },
                "dimensions": ["Low", "Q1", "Median", "Q3", "High"],
                "data": [
                    number_values(pd.Series([b.low, b.q1, b.median, b.q3, b.high]))
                    for b in boxes
                ],
            }
        ]
        outliers = [[b.name, v] for b in boxes for v in b.outliers]
        if outliers:
            series.append(
                {
                    "type": "scatter",
                    "name": "Outliers",
                    "large": True,
                    "data": outliers,
                }
            )
        x_axis: dict[str, Any] = {"type": "category", "data": [b.name for b in boxes]}
        if group_column:
            x_axis.update(name=group_column, nameLocation="middle", nameGap=30)
        return {
            "title": {"text": shape.title},
            "tooltip": {"trigger": "item"},
            "xAxis": x_axis,
            "yAxis": {
                "type": "value",
                "name": value_column,
                "nameLocation": "middle",
                "nameGap": 45,
                "scale": True,
            },
            "series": series,
        }
