# File: tests/visualization/test_chart_candidates.py
"""Stage 3 of chart intelligence (CI.3): the hard constraints, the binding rules and the bounds.

The recommender's quality bar (``test_recommender_quality.py``) measures what the scorer does with the
candidates; these pin what a candidate *is*: no chart a hard constraint forbids can appear however the weights
are tuned, every candidate's ``params`` are exactly a builder's keyword arguments, and the work is bounded on a
very wide frame.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from uadas_core.analysis.fingerprint import SemanticRole, build_fingerprint
from uadas_core.visualization.advanced_charts import KpiChart
from uadas_core.visualization.chart_candidates import (
    MAX_BINDINGS_PER_VARIANT,
    Candidate,
    _by_rank,
    generate_candidates,
)
from uadas_core.visualization.chart_fit import ChartFit, ChartIntent, Renderer, Slot
from uadas_core.visualization.chart_registry import ChartRegistration, list_charts


def _candidates(frame: pd.DataFrame) -> list[Candidate]:
    return generate_candidates(build_fingerprint(frame))


def _charts(candidates: list[Candidate]) -> set[str]:
    return {c.chart for c in candidates}


def _bound_names(candidate: Candidate) -> list[str]:
    return [column.name for column in candidate.columns]


def test_a_pie_never_takes_a_measure_with_negative_values() -> None:
    frame = pd.DataFrame({"region": ["a", "b", "c"] * 10, "net": np.arange(30) - 10.0})
    pies = [c for c in _candidates(frame) if c.chart == "pie"]
    assert pies  # a count pie of the regions is still valid
    assert all("net" not in _bound_names(pie) for pie in pies)


def test_a_pie_of_more_than_six_slices_is_never_offered() -> None:
    frame = pd.DataFrame({"city": [f"c{i}" for i in range(8)] * 5, "sales": range(40)})
    assert "pie" not in _charts(_candidates(frame))


def test_a_funnel_needs_values_that_fall_in_file_order() -> None:
    stages = ["visit", "signup", "trial", "paid"]
    falling = pd.DataFrame({"stage": stages, "users": [900, 400, 150, 60]})
    rising = pd.DataFrame({"stage": stages, "users": [60, 150, 400, 900]})
    assert "funnel" in _charts(_candidates(falling))
    assert "funnel" not in _charts(_candidates(rising))


def test_a_candlestick_needs_columns_named_open_high_low_close() -> None:
    rng = np.random.default_rng(0)
    close = 50 + np.cumsum(rng.normal(0, 1, 40))
    prices = {
        "date": pd.bdate_range("2024-01-01", periods=40),
        "open": close + 0.1,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": rng.integers(100, 900, 40),
    }
    named = _candidates(pd.DataFrame(prices))
    sticks = [c for c in named if c.chart == "candlestick"]
    assert sticks
    assert sticks[0].params == {
        "x_column": "date",
        "open_column": "open",
        "high_column": "high",
        "low_column": "low",
        "close_column": "close",
        "volume_column": "volume",
    }
    anonymous = pd.DataFrame(prices).rename(
        columns={"open": "m1", "high": "m2", "low": "m3", "close": "m4"}
    )
    assert "candlestick" not in _charts(_candidates(anonymous))


def test_no_column_fills_two_slots_of_one_candidate() -> None:
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=60),
            "region": ["n", "s", "e"] * 20,
            "a": np.linspace(1, 9, 60),
            "b": np.linspace(5, 2, 60) ** 2,
            "c": np.arange(60) % 7 + 1.5,
        }
    )
    for candidate in _candidates(frame):
        positions = [column.position for column in candidate.columns]
        assert len(positions) == len(set(positions)), candidate.params


def test_a_column_with_a_blocking_issue_is_never_bound() -> None:
    rng = np.random.default_rng(1)
    frame = pd.DataFrame(
        {
            "empty": np.full(50, np.nan),
            "flat": np.full(50, 3.0),
            "code": rng.choice(["1", "2", "x", "N/A"], 50),
            "sales": rng.gamma(2.0, 10.0, 50),
            "region": rng.choice(["n", "s"], 50),
        }
    )
    candidates = _candidates(frame)
    assert candidates
    bound = {name for c in candidates for name in _bound_names(c)}
    assert bound.isdisjoint({"empty", "flat", "code"})


def test_a_look_offered_only_on_request_is_never_a_candidate() -> None:
    rng = np.random.default_rng(2)
    frame = pd.DataFrame({"x": rng.normal(size=50), "y": rng.normal(size=50)})
    variants = {c.variant_name for c in _candidates(frame)}
    assert not {v for v in variants if v and v.startswith("frontier_")}
    assert not variants & {"bars", "dashes", "lollipop"}


def test_the_rows_must_be_inside_the_chart_bounds() -> None:
    few = pd.DataFrame({"value": np.linspace(0, 1, 12)})
    assert "histogram" not in _charts(_candidates(few))  # needs 30 rows
    many = pd.DataFrame(
        {
            "team": [f"t{i}" for i in range(9)],
            **{m: np.arange(9) + k for k, m in enumerate("abcd")},
        }
    )
    assert "radar" not in _charts(_candidates(many))  # at most 8 entities


def test_a_treemap_path_is_bound_outermost_first() -> None:
    # Three regions: with two, the fingerprint reads the region as binary, and hierarchies are found among
    # dimensions only (CI.1).
    tree = {"emea": ["uk", "de"], "apac": ["jp", "au"], "amer": ["us", "ca"]}
    rows = [(r, c) for r, cs in tree.items() for c in cs] * 5
    frame = pd.DataFrame(
        {
            "region": [r for r, _ in rows],
            "country": [c for _, c in rows],
            "sales": np.arange(len(rows)) + 1.0,
        }
    )
    treemaps = [c for c in _candidates(frame) if c.chart == "treemap"]
    assert [t.params["path_columns"] for t in treemaps] == [["region", "country"]]


def test_params_are_the_builders_keyword_arguments_including_variant_literals() -> None:
    frame = pd.DataFrame({"segment": ["a", "b", "c"] * 4, "revenue": range(1, 13)})
    donuts = [
        c for c in _candidates(frame) if c.chart == "pie" and c.variant_name == "donut"
    ]
    assert donuts
    assert donuts[0].params["variant"] == "donut"
    for candidate in _candidates(frame):
        registration = list_charts()[candidate.chart]
        fields = {
            *registration.required_fields,
            *registration.optional_fields,
            *registration.literal_fields,
        }
        assert set(candidate.params) <= fields, candidate.params
        assert set(registration.required_fields) <= set(candidate.params)


def test_a_chart_without_a_fit_is_never_a_candidate() -> None:
    fitted = ChartRegistration(
        KpiChart,
        ("value_column",),
        fit=ChartFit(
            "probe_kpi",
            (ChartIntent.SUMMARY,),
            (Slot("value_column", (SemanticRole.MEASURE,)),),
            (Renderer.PLOTLY,),
        ),
    )
    charts = {
        "probe_kpi": fitted,
        "no_fit": ChartRegistration(KpiChart, ("value_column",)),
    }
    fingerprint = build_fingerprint(pd.DataFrame({"v": [1.0, 2.0, 3.0]}))
    assert _charts(generate_candidates(fingerprint, charts)) == {"probe_kpi"}


def test_a_name_the_frame_holds_twice_is_never_bound() -> None:
    frame = pd.DataFrame([[1.0, 2.0, "a"], [3.0, 1.0, "b"], [2.0, 5.0, "a"]] * 10)
    frame.columns = ["x", "x", "group"]
    for candidate in _candidates(frame):
        assert "x" not in _bound_names(candidate)


def test_a_very_wide_frame_is_bounded_per_chart_variant() -> None:
    frame = pd.DataFrame(
        np.random.default_rng(3).normal(size=(40, 200)),
        columns=[f"c{i:03d}" for i in range(200)],
    )
    per_variant: dict[tuple[str, str | None], int] = {}
    for candidate in _candidates(frame):
        key = (candidate.chart, candidate.variant_name)
        per_variant[key] = per_variant.get(key, 0) + 1
    assert max(per_variant.values()) <= MAX_BINDINGS_PER_VARIANT


def test_the_order_is_deterministic() -> None:
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=40),
            "region": ["n", "s"] * 20,
            "a": np.linspace(0, 1, 40),
            "b": np.linspace(3, 1, 40),
        }
    )
    first = [c.sort_key() for c in _candidates(frame)]
    assert first == [c.sort_key() for c in _candidates(frame)]


def test_a_sampled_fingerprint_offers_no_binding_whose_hard_need_it_cannot_prove() -> (
    None
):
    # A sample can miss the one negative row a treemap or a pie refuses (CI.3 review): only an exact
    # fingerprint proves a hard need, so on a sample those bindings are not offered.
    tree = {"emea": ["uk", "de"], "apac": ["jp", "au"], "amer": ["us", "ca"]}
    pairs = [(r, c) for r, cs in tree.items() for c in cs] * 40
    frame = pd.DataFrame(
        {
            "region": [r for r, _ in pairs],
            "country": [c for _, c in pairs],
            "sales": np.arange(len(pairs)) + 1.0,
        }
    )
    exact = generate_candidates(build_fingerprint(frame))
    sampled = generate_candidates(build_fingerprint(frame, sample_rows=60))
    assert "treemap" in _charts(exact)
    assert "treemap" not in _charts(sampled)
    pies = [c for c in sampled if c.chart == "pie"]
    assert pies and all("value_column" not in pie.params for pie in pies)


def test_a_label_with_nulls_is_not_unique() -> None:
    # Every null of a label is drawn as the same "(missing)" level, so two of them repeat a step.
    stages = ["visit", "signup", None, "trial", None, "paid"]
    frame = pd.DataFrame({"stage": stages, "users": [900, 500, 400, 150, 90, 60]})
    assert "funnel" not in _charts(_candidates(frame))
    assert "waterfall" not in _charts(_candidates(frame))


def test_a_hierarchy_ranked_past_the_per_slot_cap_is_still_found() -> None:
    # Nine unrelated dimensions come first in file order; the region/country pair must still be paired.
    rng = np.random.default_rng(4)
    tree = {"emea": ["uk", "de"], "apac": ["jp", "au"], "amer": ["us", "ca"]}
    pairs = [(r, c) for r, cs in tree.items() for c in cs] * 10
    frame = pd.DataFrame(
        {f"d{i}": rng.choice(["x", "y", "z"], len(pairs)) for i in range(9)}
    )
    frame["region"] = [r for r, _ in pairs]
    frame["country"] = [c for _, c in pairs]
    frame["sales"] = np.arange(len(pairs)) + 1.0
    paths = [
        c.params["path_columns"] for c in _candidates(frame) if c.chart == "treemap"
    ]
    assert ["region", "country"] in paths


def test_combinations_are_ranked_by_every_slot_not_the_first_one() -> None:
    # itertools.product varies the last slot fastest, so a cap kept only the first slot's best column.
    order = list(_by_rank([[("a",), ("b",), ("c",)], [("x",), ("y",), ("z",)]]))  # type: ignore[list-item]
    assert order[:3] == [(("a",), ("x",)), (("a",), ("y",)), (("b",), ("x",))]


def test_nothing_is_offered_for_a_frame_with_no_rows() -> None:
    frame = pd.DataFrame({"a": pd.Series(dtype=float), "b": pd.Series(dtype=object)})
    assert _candidates(frame) == []
