# File: tests/visualization/test_spec_fit.py
"""Chart intelligence CI.5a: gate 3, the column selection, and the stored fingerprint read back.

Gate 3 (``check_spec_fit``) judges a spec someone chose against the dataset's fingerprint; the selection
(``focus``) narrows the suggestions to charts that show a chosen column; ``DataFingerprint.from_dict`` lets the
API rank a stored fingerprint again without reading the data. The load-bearing invariant: every candidate the
recommender can make passes gate 3 on its own dataset, over the whole gold set.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd
import pytest

from tests.visualization.gold_set import GOLD_CASES, GoldCase
from uadas_core.analysis.fingerprint import (
    FINGERPRINT_VERSION,
    DataFingerprint,
    build_fingerprint,
)
from uadas_core.visualization.chart_candidates import (
    SpecIssue,
    SpecProblem,
    check_spec_fit,
    generate_candidates,
)
from uadas_core.visualization.chart_recommender import recommend_from_fingerprint


def _sales() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    return pd.DataFrame(
        {
            "month": pd.date_range("2024-01-01", periods=36, freq="MS"),
            "region": ["north", "south", "east", "west"] * 9,
            "revenue": rng.uniform(100, 200, 36).round(2),
            "cost": rng.uniform(50, 90, 36).round(2),
            "change": rng.normal(0, 5, 36).round(2),
        }
    )


@pytest.mark.parametrize("case", GOLD_CASES, ids=[c.name for c in GOLD_CASES])
def test_every_candidate_passes_gate_3_on_its_own_dataset(case: GoldCase) -> None:
    fingerprint = build_fingerprint(case.build(case.rows))
    for candidate in generate_candidates(fingerprint):
        assert check_spec_fit(candidate.chart, candidate.params, fingerprint) is None, (
            candidate.chart,
            candidate.variant_name,
            candidate.params,
        )


@pytest.mark.parametrize(
    ("chart", "params", "expected"),
    [
        ("no_such_chart", {}, SpecIssue(SpecProblem.UNKNOWN_CHART)),
        (
            "pie",
            {"category_column": "region", "variant": "doughnut"},
            SpecIssue(SpecProblem.UNKNOWN_VARIANT),
        ),
        ("bar", {}, SpecIssue(SpecProblem.MISSING_FIELD, "category_column")),
        (
            "bar",
            {"category_column": "nowhere"},
            SpecIssue(SpecProblem.MISSING_COLUMN, "category_column"),
        ),
        (
            "line",
            {"x_column": "month", "y_column": "region"},
            SpecIssue(SpecProblem.ROLE_MISMATCH, "y_column"),
        ),
        (
            "treemap",
            {"path_columns": ["region"], "value_column": "revenue"},
            SpecIssue(SpecProblem.WRONG_COUNT, "path_columns"),
        ),
        ("bar", {"category_column": "region", "value_column": "revenue"}, None),
        ("line", {"x_column": "month", "y_column": "revenue", "variant": "area"}, None),
    ],
)
def test_gate_3_names_the_problem_and_the_field_never_a_value(
    chart: str, params: dict[str, Any], expected: SpecIssue | None
) -> None:
    assert check_spec_fit(chart, params, build_fingerprint(_sales())) == expected


def test_gate_3_refuses_a_proven_negative_but_not_a_positive_measure() -> None:
    frame = pd.DataFrame(
        {"region": ["a", "b", "c", "d"] * 5, "net": np.arange(20) - 3.0}
    )
    spec = {"category_column": "region", "value_column": "net"}
    assert check_spec_fit("pie", spec, build_fingerprint(frame)) == SpecIssue(
        SpecProblem.NEEDS_UNMET, "value_column"
    )
    positive = frame.assign(net=np.arange(20) + 1.0)
    assert check_spec_fit("pie", spec, build_fingerprint(positive)) is None


def test_gate_3_reads_the_row_bounds_and_the_variant_from_the_spec() -> None:
    one_row = build_fingerprint(_sales().head(1))
    assert check_spec_fit("histogram", {"column": "revenue"}, one_row) == SpecIssue(
        SpecProblem.TOO_FEW_ROWS
    )
    # A stacked bar is known by its series column alone, so its own slots are the ones checked: a series of
    # 36 months is over its level bound although the plain bar never looks at that field.
    stacked = {
        "category_column": "region",
        "series_column": "month",
        "value_column": "revenue",
    }
    assert check_spec_fit("bar", stacked, build_fingerprint(_sales())) is not None


def test_a_selection_keeps_only_charts_that_show_a_selected_column() -> None:
    fp = build_fingerprint(_sales())
    chosen = recommend_from_fingerprint(fp, max_suggestions=20, focus=["cost"])
    assert chosen
    assert all("cost" in s.columns for s in chosen)
    # The same selection gives the same list; no selection is the unchanged ranking.
    assert chosen == recommend_from_fingerprint(fp, max_suggestions=20, focus=["cost"])
    assert recommend_from_fingerprint(fp, 5) == recommend_from_fingerprint(
        fp, 5, focus=None
    )
    assert recommend_from_fingerprint(fp, 5, focus=[]) == []
    assert recommend_from_fingerprint(fp, 5, focus=["not a column"]) == []


def test_a_selected_column_survives_the_per_slot_cap() -> None:
    rng = np.random.default_rng(3)
    base = rng.normal(size=200)
    frame = pd.DataFrame(
        {f"m{i}": base + rng.normal(scale=0.01, size=200) for i in range(12)}
    )
    frame["quiet"] = rng.normal(size=200)  # uncorrelated, so last by salience
    fp = build_fingerprint(frame)

    def scatters(candidates: list[Any]) -> list[list[str]]:
        return [[c.name for c in k.columns] for k in candidates if k.chart == "scatter"]

    assert not any("quiet" in names for names in scatters(generate_candidates(fp)))
    focused = scatters(generate_candidates(fp, focus=["quiet"]))
    assert focused
    assert all("quiet" in names for names in focused)


def test_a_stored_fingerprint_reads_back_equal() -> None:
    fp = build_fingerprint(_sales())
    back = DataFingerprint.from_dict(fp.to_dict())
    assert back == fp
    assert back.fingerprint_hash() == fp.fingerprint_hash()
    assert recommend_from_fingerprint(back, 8) == recommend_from_fingerprint(fp, 8)


_DAMAGE: list[Callable[[dict[str, Any]], object]] = [
    lambda d: d.update(version=FINGERPRINT_VERSION - 1),
    lambda d: d.pop("columns"),
    lambda d: d["columns"][1].update(role="wizard"),
    lambda d: d["columns"][1].update(extra=1),
    lambda d: d.update(columns=None),
]


@pytest.mark.parametrize("damage", _DAMAGE)
def test_a_stored_fingerprint_of_another_version_or_shape_is_refused(
    damage: Callable[[dict[str, Any]], object],
) -> None:
    data = build_fingerprint(_sales()).to_dict()
    damage(data)
    with pytest.raises(ValueError) as caught:
        DataFingerprint.from_dict(data)
    assert "region" not in str(caught.value) and "wizard" not in str(caught.value)


def test_an_empty_value_is_an_absent_parameter() -> None:
    fp = build_fingerprint(_sales())
    plain = {"x_column": "month", "y_column": "revenue"}
    assert check_spec_fit("line", {**plain, "variant": None}, fp) is None
    assert check_spec_fit("line", {**plain, "y2_column": None}, fp) is None
    assert (
        check_spec_fit("bar", {"category_column": "region", "series_column": ""}, fp)
        is None
    )


def test_one_column_in_two_slots_is_refused() -> None:
    fp = build_fingerprint(_sales())
    assert check_spec_fit(
        "scatter", {"x_column": "revenue", "y_column": "revenue"}, fp
    ) == SpecIssue(SpecProblem.REPEATED_COLUMN, "y_column")
    assert check_spec_fit(
        "radar",
        {"category_column": "region", "value_columns": ("cost", "cost", "change")},
        build_fingerprint(_sales().head(4)),
    ) == SpecIssue(SpecProblem.REPEATED_COLUMN, "value_columns")


def test_one_null_label_is_not_a_repeat_but_two_are() -> None:
    steps = [f"s{i}" for i in range(9)]
    one = pd.DataFrame({"step": [*steps, None], "delta": np.arange(10.0) - 4})
    two = pd.DataFrame({"step": [*steps[:8], None, None], "delta": np.arange(10.0) - 4})
    spec = {"category_column": "step", "value_column": "delta"}
    assert check_spec_fit("waterfall", spec, build_fingerprint(one)) is None
    assert check_spec_fit("waterfall", spec, build_fingerprint(two)) == SpecIssue(
        SpecProblem.NOT_UNIQUE, "category_column"
    )


def test_a_selected_column_survives_the_cap_in_a_hierarchy() -> None:
    # 12 two-level hierarchies (66 possible pairs): the selected child is in one of the last.
    rng = np.random.default_rng(5)
    leaf = rng.integers(0, 8, 400)
    frame = pd.DataFrame({f"d{i}": [f"{i}-{v // 2}" for v in leaf] for i in range(11)})
    frame["chosen"] = [f"c{v}" for v in leaf]
    frame["value"] = rng.uniform(1, 10, 400)
    fp = build_fingerprint(frame)
    treemaps = [
        [c.name for c in k.columns]
        for k in generate_candidates(fp, focus=["chosen"])
        if k.chart == "treemap"
    ]
    assert treemaps and all("chosen" in names for names in treemaps)


@pytest.mark.parametrize(
    "damage",
    [
        lambda d: d.update(rows="36"),
        lambda d: d.update(notes="sampled"),
        lambda d: d.update(shape="tall"),
        lambda d: d["columns"][1].update(row_order="sideways"),
        lambda d: d["columns"][1].update(position=-1),
    ],
)
def test_a_stored_fingerprint_with_a_wrong_type_is_refused(
    damage: Callable[[dict[str, Any]], object],
) -> None:
    data = build_fingerprint(_sales()).to_dict()
    damage(data)
    with pytest.raises(ValueError):
        DataFingerprint.from_dict(data)
