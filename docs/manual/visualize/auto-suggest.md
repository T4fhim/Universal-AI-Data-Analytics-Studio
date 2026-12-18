---
title: "Suggested Charts"
anchors:
  - visualize/auto-suggest
---

# Suggested Charts

Open the **Visualize** area and its **Chart** tab. With a dataset open, the **Suggested charts** shelf
lists the charts that fit it, best first, each with the reason it was chosen.

## Where the suggestions come from

When a dataset is created -- an upload, or a cleaning or analysis step that makes a new dataset -- the
server describes it once in the background: each column's kind (number, date, category, text), how
many distinct values it has, how much is missing, and the trends, correlations and skews in it. It
then ranks every chart type against that description (`uadas_core.visualization.chart_recommender`)
and keeps up to twelve suggestions. The ranking is a set of rules, not a trained model and not an AI
service: the same dataset always gets the same suggestions, and only column names and scores are
stored with them, never the values.

While that runs the shelf says *Looking at the columns to suggest charts...* and fills in by itself
when the work is done. A very large file is described from as much of it as can be read in 30
seconds; the shelf then says *Suggested from part of the data*, and the suggestions are fewer and
less certain.

## Reading a suggestion

Each card names the chart and the columns it uses, then gives the reason in a sentence. **Score ...
out of 10, how it was reached** opens the arithmetic: the terms the score weighs, each from 0 to 1.

| Term | What it measures |
|---|---|
| Fits the columns | How well the columns suit the chart's slots: their kinds, how many distinct values, whether values add up, are ordered or can be negative. |
| Reads accurately | How precisely people read values off this kind of chart. |
| Matches the question | How strongly the dataset supports the question this chart answers (a trend over time, a comparison, a share of a whole). |
| Shows a pattern | How much there is to see in the chosen columns: a trend, a correlation, a skew. |
| Stays readable | Lower for too few rows, overplotting and missing values. |
| Covers the data | The share of the dataset's chartable columns the chart shows. |
| Differs from the ones above | Higher for a chart unlike those ranked above it, so the list is not five variants of one. |

## Narrowing to a column

Select a cell in the data grid, then **Suggest for *column***: the shelf shows only the suggestions
that use that column. **Show all suggestions** returns to the full list.

## Adding a chart

**Add chart** saves the suggestion as a chart of the project and draws it above the shelf. The
server checks the suggestion against the dataset again before saving it; a suggestion that no
longer fits is refused with a sentence naming the problem, and nothing is saved. Adding needs the
editor role: a viewer sees the suggestions without the button.

A chart over more than 5,000 rows is drawn in one of two ways. A chart that adds values up per group
(a bar, pie or treemap of sums, or a heatmap of one column against another) is drawn from an exact
summary of every row, computed in the background; until it is ready the chart shows the first rows
and says so. Any other chart is drawn from the first 5,000 rows and says *Drawn from the first ...
rows*.

Charts are drawn with ECharts. If ECharts cannot draw one in your browser, the same data is drawn
with Plotly instead and the chart says *Drawn with the fallback chart renderer*; the data table under
the chart is there either way.

## When there are no suggestions

- *Charts could not be suggested for this dataset* -- the background work failed.
- *No chart suits this dataset yet* -- no chart type fits the dataset's columns.
- *Chart suggestions are turned off* -- the deployment has switched the feature off
  (`UADAS_CHART_SUGGESTIONS=false`). Charts already saved still open and draw.

See also: [Create a Chart](create-chart.md) for every chart type and the columns it needs.
