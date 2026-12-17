# File: uadas_core/visualization/categorical_charts.py
"""Bar and pie charts, both guarding against high-cardinality columns.

A categorical column with dozens or hundreds of distinct values
produces an unreadable bar chart (illegible x-axis labels) or pie
chart (indistinguishable slivers) if charted directly. Both chart
types in this module cap the number of categories shown and group the
remainder into an "Other" bucket — the same category of decision as
:class:`~uadas_core.readers.image_reader.ImageReader`'s honest handling of
OCR uncertainty: rather than silently produce a technically-valid but
practically useless chart, this is a documented, visible
transformation of the data being shown.
"""

from __future__ import annotations

import html
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
import plotly.graph_objects as go

from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.base_chart import BaseChart, validate_columns
from uadas_core.visualization.base_option_builder import (
    COLOR_AXIS,
    BaseOptionBuilder,
    fmt,
    number_values,
)

# Maximum distinct categories shown individually before the remainder
# is grouped into "Other". Chosen as a readability limit, not a
# statistical one — a bar chart with 15 bars is still legible; one
# with 50 is not, regardless of what the data actually contains.
_MAX_CATEGORIES = 15


def _prepare_category_counts(series: pd.Series) -> pd.Series:
    """Return value counts, with anything past _MAX_CATEGORIES grouped into 'Other'.

    Shared by both :class:`BarChart` and :class:`PieChart` since both
    need identical grouping logic — duplicating it per chart type
    would risk the two silently diverging on where the cutoff falls.
    """
    counts = series.value_counts(dropna=False)
    if len(counts) <= _MAX_CATEGORIES:
        return counts

    top = counts.iloc[: _MAX_CATEGORIES - 1]
    other_total = counts.iloc[_MAX_CATEGORIES - 1 :].sum()
    return pd.concat([top, pd.Series({"Other": other_total})])


_MISSING = "(missing)"

# The looks a bar chart with series can take besides stacked columns. "grouped" puts the series
# side by side (the Tier-1 V14 idiom); "paired" is grouped for exactly two series, drawn as
# horizontal bars with their values written at the ends (V15, a comparison against a base).
_BAR_VARIANTS = ("grouped", "paired")

# Fill patterns of a grouped chart's series, in series order: solid first, then the named patterns
# (hatch, stipple, ...). The pattern is a second channel beside colour, so two series stay apart in
# greyscale or for a reader who cannot tell the colours apart. Plotly's own names; none needs a
# colour (a pattern is drawn in its bar's colour), so the core needs no palette.
_GROUP_PATTERNS = ("", "/", ".", "x", "\\", "-", "|", "+")
_STRIPES = {
    "symbol": "rect",
    "symbolSize": 1,
    "dashArrayX": [1, 0],
    "dashArrayY": [2, 4],
}
_NO_DECAL = {"symbol": "none"}
_GROUP_DECALS: tuple[dict[str, Any], ...] = (
    _NO_DECAL,
    {**_STRIPES, "rotation": -math.pi / 4},
    {
        "symbol": "circle",
        "symbolSize": 0.6,
        "dashArrayX": [[4, 4], [0, 4, 4, 0]],
        "dashArrayY": [4, 0],
    },
    {
        "symbol": "diamond",
        "symbolSize": 0.8,
        "dashArrayX": [[6, 6], [0, 6, 6, 0]],
        "dashArrayY": [6, 0],
    },
    {**_STRIPES, "rotation": math.pi / 4},
    dict(_STRIPES),
    {**_STRIPES, "rotation": math.pi / 2},
    {
        "symbol": "rect",
        "symbolSize": 0.5,
        "dashArrayX": [[5, 5], [0, 5, 5, 0]],
        "dashArrayY": [5, 0],
    },
)
_DECAL_COLOR = "rgba(17, 17, 17, 0.85)"
_HATCH_DECAL = {**_STRIPES, "rotation": -math.pi / 4, "color": COLOR_AXIS}

# The looks a pie chart can take. "donut" is a ring with the total written in the middle (the
# Tier-1 V25 idiom); the hole is a share of the radius, wide enough for the total to sit inside.
_PIE_VARIANTS = ("donut",)
_DONUT_HOLE = 0.6
_PIE_RADIUS = "60%"
_DONUT_INNER = "36%"

# A pie grid (the Tier-1 V26 idiom, small multiples): at most this many pies, four to a row, so
# twelve panels are four columns by three rows. More panels fold into one "Other" pie, the same
# documented cutoff the categories get.
_MAX_PANELS = 12
_GRID_COLUMNS = 4
# Gaps between cells and the strip above each pie that holds its title, as fractions of the plot.
_GRID_GAP_X = 0.04
_GRID_GAP_Y = 0.03
_GRID_TITLE_STRIP = 0.07
_GRID_TOP = 0.16
_GRID_BOTTOM = 0.02
_GRID_SIDE = 0.02
_GRID_LABEL = 0.06


def _bucket_labels(column: pd.Series) -> pd.Series:
    """Text labels for a category column; dates as dates, a missing value as its own label."""
    if pd.api.types.is_datetime64_any_dtype(column):
        known = column.dropna()
        has_time = bool((known != known.dt.normalize()).any())
        text = column.dt.strftime("%Y-%m-%d %H:%M" if has_time else "%Y-%m-%d")
    else:
        text = column.astype("object")
    return text.where(column.notna(), _MISSING).astype(str)


def ordered_buckets(column: pd.Series) -> tuple[pd.Series, list[str]]:
    """Text labels for a category column, and its distinct labels in the column's own order.

    Dates come out in date order, numbers in numeric order (not the order of their text), and a
    missing value last; a column with no natural order (mixed types) falls back to its text.
    Shared by the stacked bars and the pivot heatmap, whose axes are usually time buckets.
    """
    labels = _bucket_labels(column)
    ordered = pd.DataFrame({"label": labels, "key": column}).drop_duplicates("label")
    try:
        ordered = ordered.sort_values("key", na_position="last", kind="stable")
    except TypeError:  # mixed types have no natural order; fall back to the text
        ordered = ordered.sort_values("label", kind="stable")
    return labels, list(ordered["label"])


def _fold_into_other(table: pd.DataFrame, limit: int) -> tuple[pd.DataFrame, list[str]]:
    """``table`` with at most ``limit`` columns: the ``limit - 1`` largest (by column total) stay
    and the rest are summed into one "Other" column.

    Also returns the column names in display order: by label, not by size, so the same data always
    gets the same colours, with "Other" last. Shared by the stacked bars (their series) and the
    pie grid (its slices, and its panels through the transposed table).
    """
    if table.shape[1] > limit:
        biggest = table.sum().sort_values(ascending=False)
        keep = list(biggest.index[: limit - 1])
        rest = table.drop(columns=keep).sum(axis=1)
        table = table[keep]
        table["Other"] = table["Other"] + rest if "Other" in table else rest
    names = sorted(name for name in table.columns if name != "Other")
    if "Other" in table.columns:
        names.append("Other")
    return table, names


@dataclass(frozen=True)
class _BarShape:
    categories: list[str]
    series: list[tuple[str | None, np.ndarray]]
    incomplete: np.ndarray | None
    category_title: str
    value_title: str
    title: str
    plain: bool
    grouped: bool
    paired: bool
    whole: bool


def _stacked_shape(
    dataframe: pd.DataFrame,
    category_column: str,
    series_column: str,
    value_column: str | None,
    title: str | None,
    incomplete_from: str | None = None,
    variant: str | None = None,
) -> _BarShape:
    """Stacked columns: one bar per category value, one segment (trace) per series value.

    With ``variant="grouped"`` the same traces sit side by side instead (the name stayed because
    everything else -- the series ordering and cap, the totals -- is shared), each series with its
    own fill pattern from :data:`_GROUP_PATTERNS`. ``"paired"`` is that for exactly two series
    (the first, by label, is the base), drawn as horizontal bars: the categories run down the y
    axis from the top, and each bar carries its value at the end, since a comparison is read off
    the numbers.

    Why the categories are *not* capped at ``_MAX_CATEGORIES`` here: the axis is usually time
    buckets (two years of months is 24), and folding the oldest months into "Other" would destroy
    the very thing the chart shows. They keep the column's own order (dates in date order). The
    **series** are the high-cardinality side, so they get the shared cutoff: the largest
    ``_MAX_CATEGORIES - 1`` stay and the rest are summed into "Other". Series are ordered by label
    (not by size) so the same data always gets the same colours; "Other" goes last.

    ``incomplete_from`` marks buckets that are still filling (an export taken mid-month). From
    that bucket onward each bar is one total in a trace named "Incomplete" -- the web skin draws
    that name hatched -- with no series split, since a partial bucket's split would read as final.
    It is opt-in and never inferred: nothing in the data says which bucket is partial, and
    labelling a finished last bucket as incomplete would be a false statement about the data.
    """
    if dataframe.empty:
        raise ServiceError("There are no rows to chart.")
    values = (
        dataframe[value_column] if value_column else pd.Series(1, index=dataframe.index)
    )
    labels, categories = ordered_buckets(dataframe[category_column])

    table = pd.DataFrame(
        {
            "category": labels,
            "series": _bucket_labels(dataframe[series_column]),
            "value": values,
        }
    ).pivot_table(
        index="category",
        columns="series",
        values="value",
        aggfunc="sum",
        fill_value=0,
    )
    table = table.reindex(categories, fill_value=0)

    table, names = _fold_into_other(table, _MAX_CATEGORIES)
    grouped = variant in ("grouped", "paired")
    paired = variant == "paired"
    if paired and len(names) != 2:
        raise ServiceError(
            f"variant 'paired' compares exactly two series; '{series_column}' has "
            f"{len(names)}."
        )

    incomplete: pd.Series | None = None
    if incomplete_from is not None:
        if incomplete_from not in categories:
            raise ServiceError(
                f"incomplete_from '{incomplete_from}' is not one of the values of "
                f"'{category_column}'."
            )
        start = categories.index(incomplete_from)
        incomplete = pd.Series(0.0, index=table.index)
        incomplete.iloc[start:] = table.iloc[start:].sum(axis=1).to_numpy()
        table.iloc[start:] = 0

    y_title = value_column or "Count"
    # One format for every label of the chart, so a pair reads off in the same units: whole numbers
    # when every value is whole, else two decimals.
    whole = bool((table.to_numpy() == table.to_numpy().round()).all())
    return _BarShape(
        categories=categories,
        series=[(name, table[name].to_numpy()) for name in names],
        incomplete=None if incomplete is None else incomplete.to_numpy(),
        category_title=category_column,
        value_title=y_title,
        title=title or f"{y_title} by {category_column} and {series_column}",
        plain=False,
        grouped=grouped,
        paired=paired,
        whole=whole,
    )


def _shape_bar(
    dataframe: pd.DataFrame,
    category_column: str,
    value_column: str | None = None,
    title: str | None = None,
    series_column: str | None = None,
    incomplete_from: str | None = None,
    variant: str | None = None,
) -> _BarShape:
    if variant is not None and variant not in _BAR_VARIANTS:
        raise ServiceError(f"variant {variant!r} is not one of {list(_BAR_VARIANTS)}.")
    if variant is not None and not series_column:
        raise ServiceError(
            f"variant {variant!r} applies to bars with series; give series_column too."
        )
    if incomplete_from is not None and not series_column:
        raise ServiceError(
            "incomplete_from applies to stacked bars only; give series_column too."
        )
    if incomplete_from is not None and variant is not None:
        raise ServiceError(
            f"incomplete_from applies to stacked bars only; it cannot be combined "
            f"with variant {variant!r}."
        )
    if series_column:
        validate_columns(
            dataframe,
            category_column,
            series_column,
            *([value_column] if value_column else []),
        )
        if value_column and not pd.api.types.is_numeric_dtype(dataframe[value_column]):
            raise ServiceError(
                f"value_column '{value_column}' must be numeric; "
                f"has dtype {dataframe[value_column].dtype}."
            )
        return _stacked_shape(
            dataframe,
            category_column,
            series_column,
            value_column,
            title,
            incomplete_from,
            variant=variant,
        )
    grouped = _category_totals(dataframe, category_column, value_column)
    y_title = value_column or "Count"
    return _BarShape(
        categories=[str(i) for i in grouped.index],
        series=[(None, grouped.to_numpy())],
        incomplete=None,
        category_title=category_column,
        value_title=y_title,
        title=title or f"{y_title} by {category_column}",
        plain=True,
        grouped=False,
        paired=False,
        whole=False,
    )


def _category_totals(
    dataframe: pd.DataFrame, category_column: str, value_column: str | None
) -> pd.Series:
    if value_column:
        validate_columns(dataframe, category_column, value_column)
        if not pd.api.types.is_numeric_dtype(dataframe[value_column]):
            raise ServiceError(
                f"value_column '{value_column}' must be numeric; "
                f"has dtype {dataframe[value_column].dtype}."
            )
        grouped = dataframe.groupby(category_column, dropna=False)[value_column].sum()
        grouped = grouped.sort_values(ascending=False)
        if len(grouped) > _MAX_CATEGORIES:
            top = grouped.iloc[: _MAX_CATEGORIES - 1]
            other_total = grouped.iloc[_MAX_CATEGORIES - 1 :].sum()
            grouped = pd.concat([top, pd.Series({"Other": other_total})])
        return grouped
    validate_columns(dataframe, category_column)
    return _prepare_category_counts(dataframe[category_column])


def _bar_figure(shape: _BarShape) -> go.Figure:
    if shape.plain:
        fig = go.Figure(data=[go.Bar(x=shape.categories, y=shape.series[0][1])])
        fig.update_layout(
            title=shape.title,
            xaxis_title=shape.category_title,
            yaxis_title=shape.value_title,
        )
        return fig
    traces = []
    for index, (name, heights) in enumerate(shape.series):
        if shape.paired:
            bar = go.Bar(
                name=name,
                x=heights,
                y=shape.categories,
                orientation="h",
                text=[f"{v:,.0f}" if shape.whole else f"{v:,.2f}" for v in heights],
                textposition="outside",
                # The longest bar ends at the edge of the axis range, so its label would be cut
                # off at the plot edge.
                cliponaxis=False,
            )
        else:
            bar = go.Bar(name=name, x=shape.categories, y=heights)
        if shape.grouped:
            pattern = _GROUP_PATTERNS[index % len(_GROUP_PATTERNS)]
            bar.update(marker={"pattern": {"shape": pattern}})
        traces.append(bar)
    if shape.incomplete is not None:
        traces.append(go.Bar(name="Incomplete", x=shape.categories, y=shape.incomplete))
    fig = go.Figure(data=traces)
    fig.update_layout(barmode="group" if shape.grouped else "stack", title=shape.title)
    if shape.paired:
        # Horizontal bars start at the bottom of the axis; reading order is from the top.
        fig.update_layout(
            xaxis_title=shape.value_title,
            yaxis_title=shape.category_title,
            yaxis_autorange="reversed",
        )
    else:
        fig.update_layout(
            xaxis_title=shape.category_title, yaxis_title=shape.value_title
        )
    return fig


class BarChart(BaseChart):
    """A bar chart of value counts for a categorical column, or of a numeric column by category."""

    @classmethod
    def build(
        cls,
        dataframe: pd.DataFrame,
        category_column: str,
        value_column: str | None = None,
        title: str | None = None,
        series_column: str | None = None,
        incomplete_from: str | None = None,
        variant: str | None = None,
    ) -> go.Figure:
        """Build a bar chart.

        Args:
            dataframe: The data to chart.
            category_column: Column whose distinct values become bars.
            value_column: If given, bar heights are the sum of this
                numeric column per category. If omitted, bar heights
                are the count of rows per category.
            title: Chart title. Defaults to a description derived from
                the column(s) used.
            series_column: If given, each bar is stacked from one segment
                per distinct value of this column (see :func:`_stacked_shape`
                for how categories and series are ordered and capped).
            incomplete_from: A value of ``category_column`` (as it is shown on
                the axis, e.g. ``"2025-12-01"``): that bucket and every later
                one is drawn as a single "Incomplete" total. Needs
                ``series_column``; off by default.
            variant: ``"grouped"`` puts the series side by side instead of
                stacked, each with its own fill pattern (solid, hatch, stipple,
                ...) so the series differ by more than colour. Needs
                ``series_column``; ``None`` (the default) is stacked.
                ``"paired"`` is for exactly two series: horizontal bars, the
                first series (by label) the base in solid and the second the
                comparison hatched, each bar labelled with its value. A value,
                not a column, so the registry lists it under ``literal_fields``.

        Raises:
            ServiceError: If a named column does not exist, or
                ``value_column`` is given but is not numeric, or
                ``series_column`` is given and there are no rows, or
                ``incomplete_from`` is not a bucket value or is given without
                ``series_column``, or ``variant`` is not one of
                :data:`_BAR_VARIANTS`, is given without ``series_column`` or
                together with ``incomplete_from``, or is ``"paired"`` and
                ``series_column`` does not have exactly two values.
        """
        return _bar_figure(
            _shape_bar(
                dataframe,
                category_column,
                value_column,
                title,
                series_column,
                incomplete_from,
                variant,
            )
        )


def _decal(index: int) -> dict[str, Any]:
    pattern = _GROUP_DECALS[index % len(_GROUP_DECALS)]
    return dict(pattern) if pattern is _NO_DECAL else {**pattern, "color": _DECAL_COLOR}


class BarOptionBuilder(BaseOptionBuilder):
    @classmethod
    def build_option(
        cls,
        dataframe: pd.DataFrame,
        category_column: str,
        value_column: str | None = None,
        title: str | None = None,
        series_column: str | None = None,
        incomplete_from: str | None = None,
        variant: str | None = None,
    ) -> dict[str, Any]:
        shape = _shape_bar(
            dataframe,
            category_column,
            value_column,
            title,
            series_column,
            incomplete_from,
            variant,
        )
        category_axis: dict[str, Any] = {
            "type": "category",
            "name": shape.category_title,
            "nameLocation": "middle",
            "nameGap": 30,
            "data": shape.categories,
        }
        value_axis: dict[str, Any] = {
            "type": "value",
            "name": shape.value_title,
            "nameLocation": "middle",
            "nameGap": 45,
        }
        decals = shape.grouped or shape.incomplete is not None
        series: list[dict[str, Any]] = []
        for index, (name, heights) in enumerate(shape.series):
            item: dict[str, Any] = {
                "type": "bar",
                "data": number_values(pd.Series(heights)),
            }
            if name is not None:
                item["name"] = name
            if not shape.plain and not shape.grouped:
                item["stack"] = "total"
            if decals:
                item["itemStyle"] = {
                    "decal": _decal(index) if shape.grouped else dict(_NO_DECAL)
                }
            if shape.paired:
                item["label"] = {
                    "show": True,
                    "position": "right",
                    "formatter": fmt("thousands" if shape.whole else "fixed2"),
                }
            series.append(item)
        if shape.incomplete is not None:
            series.append(
                {
                    "type": "bar",
                    "name": "Incomplete",
                    "stack": "total",
                    "data": number_values(pd.Series(shape.incomplete)),
                    "itemStyle": {
                        "color": "rgba(0, 0, 0, 0)",
                        "decal": dict(_HATCH_DECAL),
                    },
                }
            )
        option: dict[str, Any] = {
            "title": {"text": shape.title},
            "tooltip": {"trigger": "axis"},
            "xAxis": category_axis,
            "yAxis": value_axis,
            "series": series,
        }
        if shape.paired:
            category_axis.update(inverse=True, nameGap=50)
            value_axis["nameGap"] = 30
            option.update(xAxis=value_axis, yAxis=category_axis)
        if not shape.plain:
            option["legend"] = {"top": 28}
        if decals:
            option["aria"] = {"decal": {"show": True}}
        return option


@dataclass(frozen=True)
class _PieShape:
    labels: list[str]
    panels: list[tuple[str | None, np.ndarray]]
    title: str
    donut: bool
    total: str | None
    total_size: int
    total_label: str


def _grid_cells(count: int) -> list[tuple[float, float, float, float]]:
    columns = min(count, _GRID_COLUMNS)
    rows = -(-count // columns)
    cell_width = (1 - (columns - 1) * _GRID_GAP_X) / columns
    pie_height = (1 - (rows - 1) * _GRID_GAP_Y) / rows - _GRID_TITLE_STRIP
    cells = []
    for index in range(count):
        row, column = divmod(index, columns)
        left = column * (cell_width + _GRID_GAP_X)
        top = (
            1 - _GRID_TITLE_STRIP - row * (_GRID_TITLE_STRIP + pie_height + _GRID_GAP_Y)
        )
        cells.append((left, top, cell_width, pie_height))
    return cells


def _pie_grid_shape(
    dataframe: pd.DataFrame,
    category_column: str,
    panel_column: str,
    value_column: str | None,
    title: str | None,
) -> _PieShape:
    """One pie per value of ``panel_column`` (small multiples), at most ``_GRID_COLUMNS`` to a row.

    Every pie lists the same slices in the same order, a category a panel has no rows for being a
    zero-size slice: Plotly then gives one category one colour across the grid, and (with each
    pie's own ``sort`` off, which would otherwise reorder its slices by size) the same position.
    Only the first pie lists the slices in the legend, so the grid has one legend, not one per pie.
    The slices are capped like a single pie's (``_MAX_CATEGORIES``, the rest into "Other", by the
    whole data's totals so every pie folds the same categories) and so are the panels
    (``_MAX_PANELS``); panels are ordered by label, "Other" last.
    """
    if dataframe.empty:
        raise ServiceError("There are no rows to chart.")
    values = (
        dataframe[value_column] if value_column else pd.Series(1, index=dataframe.index)
    )
    table = pd.DataFrame(
        {
            "panel": _bucket_labels(dataframe[panel_column]),
            "slice": _bucket_labels(dataframe[category_column]),
            "value": values,
        }
    ).pivot_table(
        index="panel",
        columns="slice",
        values="value",
        aggfunc="sum",
        fill_value=0,
    )
    table, slices = _fold_into_other(table, _MAX_CATEGORIES)
    # The transposed table has the panels as columns, so the same fold caps them.
    by_slice, panels = _fold_into_other(table.T, _MAX_PANELS)
    return _PieShape(
        labels=slices,
        panels=[(panel, by_slice.loc[slices, panel].to_numpy()) for panel in panels],
        title=title or f"Distribution of {category_column} by {panel_column}",
        donut=False,
        total=None,
        total_size=0,
        total_label="",
    )


def _shape_pie(
    dataframe: pd.DataFrame,
    category_column: str,
    value_column: str | None = None,
    title: str | None = None,
    variant: str | None = None,
    panel_column: str | None = None,
) -> _PieShape:
    if variant is not None and variant not in _PIE_VARIANTS:
        raise ServiceError(f"variant {variant!r} is not one of {list(_PIE_VARIANTS)}.")
    if panel_column:
        if variant is not None:
            raise ServiceError(
                f"variant {variant!r} is one pie with its total in the middle; it "
                f"cannot be combined with panel_column."
            )
        if panel_column == category_column:
            raise ServiceError(
                f"panel_column must differ from category_column; both are "
                f"'{category_column}'."
            )
        validate_columns(
            dataframe,
            category_column,
            panel_column,
            *([value_column] if value_column else []),
        )
        if value_column and not pd.api.types.is_numeric_dtype(dataframe[value_column]):
            raise ServiceError(
                f"value_column '{value_column}' must be numeric; "
                f"has dtype {dataframe[value_column].dtype}."
            )
        return _pie_grid_shape(
            dataframe, category_column, panel_column, value_column, title
        )
    grouped = _category_totals(dataframe, category_column, value_column)
    total: str | None = None
    size = 0
    if variant == "donut":
        if (grouped < 0).any():
            # A ring has no segment for a negative value, so the total in the middle would
            # disagree with it.
            raise ServiceError(
                "variant 'donut' cannot show negative values; the ring has no segment "
                "for one."
            )
        amount = float(grouped.sum())
        # float.is_integer, not round(): round() raises on an infinite total.
        total = f"{amount:,.0f}" if amount.is_integer() else f"{amount:,.2f}"
        # A long total would spill out of the hole at full size: step the size down by length.
        size = 16 if len(total) <= 10 else 12
    return _PieShape(
        labels=[str(i) for i in grouped.index],
        panels=[(None, grouped.to_numpy())],
        title=title or f"Distribution of {category_column}",
        donut=variant == "donut",
        total=total,
        total_size=size,
        total_label=value_column or "Count",
    )


def _pie_figure(shape: _PieShape) -> go.Figure:
    if shape.panels[0][0] is not None:
        # The cells are placed by hand (in paper fractions) and not with make_subplots: that sets each
        # panel title at its own 16 px, over the template's type, and puts the first row's titles in
        # the strip above the plot where the legend sits. Each cell is a strip for the title over the
        # pie's own domain.
        fig = go.Figure()
        cells = _grid_cells(len(shape.panels))
        for index, ((panel, values), (left, top, width, height)) in enumerate(
            zip(shape.panels, cells, strict=True)
        ):
            fig.add_trace(
                go.Pie(
                    name=panel,
                    labels=shape.labels,
                    values=values,
                    sort=False,
                    textinfo="none",
                    showlegend=index == 0,
                    # Clamped into [0, 1]: the bottom row's lower edge is 0 in exact arithmetic but comes out as
                    # -5.6e-17 for some panel counts (4 and 5 do it), and Plotly rejects a domain outside [0, 1]
                    # with a ValueError, so the whole chart failed to build (found by CI.3's gold-set build probe).
                    domain={
                        "x": [max(0.0, left), min(1.0, left + width)],
                        "y": [max(0.0, top - height), min(1.0, top)],
                    },
                )
            )
            fig.add_annotation(
                x=left + width / 2,
                y=top,
                xref="paper",
                yref="paper",
                xanchor="center",
                yanchor="bottom",
                yshift=2,
                showarrow=False,
                text=html.escape(str(panel), quote=False),
            )
        fig.update_layout(title=shape.title)
        return fig
    pie = go.Pie(labels=shape.labels, values=shape.panels[0][1])
    fig = go.Figure(data=[pie])
    fig.update_layout(title=shape.title)
    if shape.donut:
        fig.update_traces(hole=_DONUT_HOLE)
        fig.update_layout(
            annotations=[
                {
                    "x": 0.5,
                    "y": 0.5,
                    "xref": "paper",
                    "yref": "paper",
                    "showarrow": False,
                    "text": (
                        f'<span style="font-size:{shape.total_size}px"><b>{shape.total}</b></span><br>'
                        f"{html.escape(shape.total_label, quote=False)}"
                    ),
                }
            ]
        )
    return fig


class PieChart(BaseChart):
    """A pie chart of value counts (or a numeric total) for a categorical column."""

    @classmethod
    def build(
        cls,
        dataframe: pd.DataFrame,
        category_column: str,
        value_column: str | None = None,
        title: str | None = None,
        variant: str | None = None,
        panel_column: str | None = None,
    ) -> go.Figure:
        """Build a pie chart. See :meth:`BarChart.build` for parameter semantics — identical.

        ``panel_column`` draws one pie per value of that column, in a grid of at most four pies
        to a row (see :func:`_pie_grid_shape`): small multiples, to compare how the slices divide in each
        group. Every pie has the same slices, so one category is one colour in all of them and one
        legend serves the grid.

        ``variant="donut"`` cuts a hole in the pie and writes the total (the sum of every slice,
        "Other" included) in it, with what it totals underneath: the value column's name, or
        "Count". A donut refuses negative values (a ring has no segment for one, so the total
        would disagree with it). A value, not a column, so the registry lists it under
        ``literal_fields``.

        Raises:
            ServiceError: As for :meth:`BarChart.build`, or if ``variant`` is not one of
                :data:`_PIE_VARIANTS`, or ``panel_column`` is ``category_column`` or is
                combined with ``variant`` (a donut is one pie with its total in the middle).
        """
        return _pie_figure(
            _shape_pie(
                dataframe, category_column, value_column, title, variant, panel_column
            )
        )


def _percent(fraction: float) -> str:
    return f"{fraction * 100:.2f}%"


def _pie_items(labels: list[str], values: np.ndarray) -> list[dict[str, Any]]:
    return [
        {"name": label, "value": value}
        for label, value in zip(labels, number_values(pd.Series(values)), strict=True)
    ]


class PieOptionBuilder(BaseOptionBuilder):
    @classmethod
    def build_option(
        cls,
        dataframe: pd.DataFrame,
        category_column: str,
        value_column: str | None = None,
        title: str | None = None,
        variant: str | None = None,
        panel_column: str | None = None,
    ) -> dict[str, Any]:
        shape = _shape_pie(
            dataframe, category_column, value_column, title, variant, panel_column
        )
        titles: list[dict[str, Any]] = [{"text": shape.title}]
        series: list[dict[str, Any]] = []
        if shape.panels[0][0] is not None:
            span = 1 - _GRID_TOP - _GRID_BOTTOM
            for (panel, values), (left, top, width, height) in zip(
                shape.panels, _grid_cells(len(shape.panels)), strict=True
            ):
                x = _GRID_SIDE + (left + width / 2) * (1 - 2 * _GRID_SIDE)
                centre = _GRID_TOP + (1 - (top - height / 2)) * span
                titles.append(
                    {
                        "text": panel,
                        "left": _percent(x),
                        "top": _percent(_GRID_TOP + (1 - top) * span - _GRID_LABEL),
                        "textAlign": "center",
                    }
                )
                series.append(
                    {
                        "type": "pie",
                        "name": panel,
                        "center": [_percent(x), _percent(centre)],
                        "radius": _percent(height * span * 0.85),
                        "label": {"show": False},
                        "data": _pie_items(shape.labels, values),
                    }
                )
        else:
            item: dict[str, Any] = {
                "type": "pie",
                "radius": _PIE_RADIUS,
                "percentPrecision": 1,
                "label": {"formatter": "{d}%"},
                "data": _pie_items(shape.labels, shape.panels[0][1]),
            }
            if shape.donut:
                item["radius"] = [_DONUT_INNER, _PIE_RADIUS]
                titles.append(
                    {
                        "text": shape.total,
                        "subtext": shape.total_label,
                        "left": "center",
                        "top": "middle",
                        "itemGap": 2,
                        "textStyle": {
                            "fontSize": shape.total_size,
                            "fontWeight": "bold",
                        },
                    }
                )
            series.append(item)
        return {
            "title": titles[0] if len(titles) == 1 else titles,
            "tooltip": {"trigger": "item"},
            "legend": {"top": 28},
            "series": series,
        }
