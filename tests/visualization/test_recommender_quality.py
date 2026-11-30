# File: tests/visualization/test_recommender_quality.py
"""The CI.3 gate: the recommender clears the gold-set quality bar, explains itself, and never breaks.

``plans/phase-4-chart-intelligence.md`` section 4 states the bar and CI.0 sharpened it
(``plans/phase-4-ci0-findings.md`` section 2): a top-3 hit on at least 90 % of the gold set is not
discriminating (the old seven rules scored 96 %), so the gate is **zero** violations -- no crash, no suggestion
that cannot be built, no forbidden chart, no avoided column bound, no wrong answer for an empty frame -- plus the
*preferred* chart of every specialist case in the top three, at least three distinct chart types in the top
five whenever three exist, the same answer twice, and the recommendation budget from a cached fingerprint.
"""

from __future__ import annotations

import datetime as dt
import math
import time

import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.extra.pandas import column, data_frames, range_indexes

from tests.visualization.gold_set import GOLD_CASES, GoldCase, evaluate, summarise
from uadas_core.analysis.fingerprint import build_fingerprint
from uadas_core.visualization.chart_recommender import (
    DIVERSITY_PENALTY,
    WEIGHTS,
    recommend_charts,
    recommend_from_fingerprint,
)
from uadas_core.visualization.chart_registry import get_chart

_IDS = [case.name for case in GOLD_CASES]
# Plan section 4: recommend from a cached fingerprint within 200 ms. Twice that here, as CI.1 did for the
# fingerprint, because CI machines are noisy; the measured worst case is about 110 ms (the 200-column case).
_BUDGET_SECONDS = 0.4


def _recommend(frame: pd.DataFrame, k: int) -> list:
    return recommend_charts(frame, max_suggestions=k)


def test_the_gold_set_quality_bar_is_cleared() -> None:
    summary = summarise(evaluate(_recommend))
    assert summary["top3_hit_rate"] >= 0.9, summary
    assert summary["crashes"] == 0, summary
    assert summary["unbuildable_suggestions"] == 0, summary
    assert summary["forbidden_shown"] == 0, summary
    assert summary["avoided_columns_bound"] == 0, summary
    assert summary["empty_cases_wrong"] == 0, summary
    assert summary["preferred_missed"] == 0, summary


@pytest.mark.parametrize("case", GOLD_CASES, ids=_IDS)
def test_three_distinct_types_lead_whenever_three_can_be_drawn(case: GoldCase) -> None:
    frame = case.build(case.rows)
    available = {s.chart_type for s in recommend_charts(frame, max_suggestions=500)}
    top_five = {s.chart_type for s in recommend_charts(frame, max_suggestions=5)}
    assert len(top_five) >= min(3, len(available)), (case.name, top_five, available)


@pytest.mark.parametrize("case", GOLD_CASES, ids=_IDS)
def test_the_same_dataset_always_gives_the_same_suggestions(case: GoldCase) -> None:
    first = recommend_charts(case.build(case.rows))
    assert first == recommend_charts(case.build(case.rows))


@pytest.mark.parametrize("case", GOLD_CASES, ids=_IDS)
def test_every_suggestion_is_explained_by_the_terms_that_ranked_it(
    case: GoldCase,
) -> None:
    suggestions = recommend_charts(case.build(case.rows))
    scores = [s.score for s in suggestions]
    assert scores == sorted(scores, reverse=True)
    for s in suggestions:
        assert set(s.terms) == {*WEIGHTS, "diversity"}
        assert all(0.0 <= value <= 1.0 for value in s.terms.values()), s.terms
        base = sum(WEIGHTS[name] * s.terms[name] for name in WEIGHTS)
        expected = 10 * base * (1 - DIVERSITY_PENALTY * (1 - s.terms["diversity"]))
        assert math.isclose(s.score, expected, abs_tol=1e-3), (s.score, expected)
        assert s.intent is not None and s.reason
        assert all(f"'{name}'" in s.reason for name in s.columns)


def test_a_reason_names_columns_but_never_quotes_a_cell_value() -> None:
    # Tenant data shares one server log: a reason is shown, cached and may be logged (plan section 0.5).
    frame = pd.DataFrame(
        {
            "client": ["ACME-SECRET-7", "globex-private", "initech"] * 20,
            "spend": [float(i % 17) * 3.5 + 1 for i in range(60)],
        }
    )
    for s in recommend_charts(frame, max_suggestions=50):
        for value in ("ACME-SECRET-7", "globex-private", "initech"):
            assert value not in s.reason


def test_a_cached_fingerprint_gives_the_same_answer_as_the_frame() -> None:
    case = next(c for c in GOLD_CASES if c.name == "seasonal_sales_region_product")
    frame = case.build(case.rows)
    assert recommend_from_fingerprint(build_fingerprint(frame)) == recommend_charts(
        frame
    )


def test_recommending_from_a_cached_fingerprint_is_within_budget() -> None:
    case = next(c for c in GOLD_CASES if c.name == "wide_200_columns")
    fingerprint = build_fingerprint(case.build(case.rows))
    timings = []
    for _ in range(3):
        start = time.perf_counter()
        recommend_from_fingerprint(fingerprint)
        timings.append(time.perf_counter() - start)
    assert min(timings) <= _BUDGET_SECONDS, timings


def test_no_suggestion_answers_a_question_the_data_cannot_ask() -> None:
    # Two measures and no time column: a line of one measure against the other is buildable, but its reason
    # would say "shows how it changes over time" (CI.3 review).
    case = next(c for c in GOLD_CASES if c.name == "correlated_pair")
    suggestions = recommend_charts(case.build(case.rows), max_suggestions=500)
    assert suggestions
    assert "line" not in {s.chart_type for s in suggestions}
    assert all(s.terms["intent_match"] > 0 for s in suggestions)


def test_asking_for_none_returns_none() -> None:
    case = GOLD_CASES[0]
    assert recommend_charts(case.build(case.rows), max_suggestions=0) == []


# ------------------------------------------------------------------------------ adversarial data


@st.composite
def _frames(draw: st.DrawFn) -> pd.DataFrame:
    """Small frames of every column kind, NaN and infinities included (the fingerprint's own strategy)."""
    kinds = draw(
        st.lists(
            st.sampled_from(["float", "int", "str", "category", "datetime"]),
            min_size=1,
            max_size=5,
        )
    )
    rows = draw(st.integers(min_value=0, max_value=60))
    columns = []
    for index, kind in enumerate(kinds):
        if kind == "float":
            elements = st.floats(width=64)
            columns.append(column(f"c{index}", elements=elements, dtype=float))
        elif kind == "int":
            elements = st.integers(min_value=-(2**31), max_value=2**31)
            columns.append(column(f"c{index}", elements=elements, dtype="int64"))
        elif kind == "str":
            columns.append(
                column(f"c{index}", elements=st.text(max_size=8), dtype=object)
            )
        elif kind == "category":
            elements = st.sampled_from(["a", "b", "c", "d"])
            columns.append(column(f"c{index}", elements=elements, dtype=object))
        else:
            elements = st.datetimes(
                min_value=dt.datetime(1990, 1, 1), max_value=dt.datetime(2030, 1, 1)
            )
            columns.append(
                column(f"c{index}", elements=elements, dtype="datetime64[ns]")
            )
    return draw(data_frames(columns, index=range_indexes(min_size=rows, max_size=rows)))


@settings(
    max_examples=80,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(frame=_frames())
def test_property_any_frame_gets_only_suggestions_that_build(
    frame: pd.DataFrame,
) -> None:
    suggestions = recommend_charts(frame, max_suggestions=8)
    for s in suggestions:
        get_chart(s.chart_type).chart_class.build(frame, **s.params)
