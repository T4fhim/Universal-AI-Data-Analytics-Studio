# File: apps/api/tests/test_stages_reduce.py
"""The ``reduce_chart`` job (chart intelligence CI.4b): parity with the core reference, the job, and the cache.

The core proves that the unchanged builder draws the same figure from ``apply_reduction``'s frame
(``tests/visualization/test_render_plan.py``); this file proves the pyarrow executor gives *that* frame from a
stored Parquet object, however the rows fall into row groups and batches (Hypothesis draws both), and then what only
the API can break: the job's fenced write under a never-reused key, the job row as the cache entry, the one retry,
the closed reasons a chart keeps its sample for, and storage reconciliation counting the reduced object as owned.
Values are multiples of 1/4, so every sum is exact and the comparison can be exact.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd  # type: ignore[import-untyped]
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from django.core.exceptions import ValidationError
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from web_support import World, make_world, parquet_bytes

from uadas_api import core_bridge
from uadas_api.jobs import services
from uadas_api.jobs.choices import JobKind, JobStatus
from uadas_api.jobs.errors import JobError, JobErrorCode
from uadas_api.jobs.execution import execute_job
from uadas_api.jobs.models import Job, validate_idempotency_key
from uadas_api.jobs.registry import JobHandler, override_handler
from uadas_api.quotas.choices import UsageKind
from uadas_api.quotas.errors import QuotaExceededError
from uadas_api.stages import reduce as stage
from uadas_api.storage import lifecycle
from uadas_api.storage.models import OrphanedObject
from uadas_api.storage.store import get_store
from uadas_api.workspaces.models import Project
from uadas_core.core.exceptions import ServiceError
from uadas_core.visualization.chart_registry import get_chart
from uadas_core.visualization.render_plan import (
    REDUCER_VERSION,
    GroupReduction,
    apply_reduction,
    reduction_for,
)

_SPECS: list[tuple[str, dict[str, object]]] = [
    ("bar", {"category_column": "k1", "value_column": "v"}),
    ("bar", {"category_column": "k1", "series_column": "k2", "value_column": "v"}),
    ("pie", {"category_column": "k2", "panel_column": "k3", "value_column": "v"}),
    ("treemap", {"path_columns": ["k2", "k1"], "value_column": "v"}),
    ("heatmap", {"row_column": "k1", "column_column": "k2", "value_column": "v"}),
]
_LABELS = [f"c{i:02d}" for i in range(20)]


def _write(
    tmp_path: Path, frame: pd.DataFrame, group: int | None = None
) -> pq.ParquetFile:
    """``frame`` stored the way ingest stores it (pandas metadata, no index)."""
    path = tmp_path / "frame.parquet"
    pq.write_table(
        pa.Table.from_pandas(frame, preserve_index=False), path, row_group_size=group
    )
    return pq.ParquetFile(path)


def _reference(pf: pq.ParquetFile, reduction: GroupReduction) -> pd.DataFrame:
    return apply_reduction(pf.read().to_pandas(), reduction)


@st.composite
def _frames(draw: st.DrawFn) -> pd.DataFrame:
    rows = draw(st.integers(min_value=0, max_value=120))
    k1 = draw(st.lists(st.sampled_from([*_LABELS, None]), min_size=rows, max_size=rows))
    k2 = draw(
        st.lists(st.sampled_from(["x", "y", "z", None]), min_size=rows, max_size=rows)
    )
    k3 = draw(st.lists(st.sampled_from(["base", "cmp"]), min_size=rows, max_size=rows))
    quarters = st.one_of(
        st.integers(min_value=-400, max_value=4000).map(lambda q: q / 4), st.none()
    )
    v = draw(st.lists(quarters, min_size=rows, max_size=rows))
    frame = pd.DataFrame(
        {
            "k1": pd.Series(k1, dtype="object"),
            "k2": pd.Series(k2, dtype="object"),
            "k3": pd.Series(k3, dtype="object"),
            "v": pd.Series(v, dtype="float64"),
        }
    )
    if draw(st.booleans()):
        frame["k2"] = frame["k2"].astype(pd.CategoricalDtype(["z", "y", "x", "w"]))
    if draw(st.booleans()):
        frame["k1"] = pd.to_datetime("2024-01-01") + pd.to_timedelta(
            frame["k1"].str[1:].astype("float64"), unit="D"
        )
    return frame


@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.function_scoped_fixture,
    ],
)
@given(
    frame=_frames(),
    shape=st.sampled_from(range(len(_SPECS))),
    group=st.integers(min_value=1, max_value=40),
    batch=st.integers(min_value=1, max_value=50),
)
def test_property_the_executor_matches_the_core_reference(
    tmp_path_factory: pytest.TempPathFactory,
    frame: pd.DataFrame,
    shape: int,
    group: int,
    batch: int,
) -> None:
    chart_type, spec = _SPECS[shape]
    reduction = reduction_for(chart_type, spec)
    assert reduction is not None
    pf = _write(tmp_path_factory.mktemp("p"), frame, group)
    reduced = stage.reduce_parquet(pf, reduction, batch_rows=batch)
    try:
        expected = _reference(pf, reduction)
    except ServiceError:
        assert reduced.outcome is stage.ReductionOutcome.NEGATIVE_VALUES
        return
    assert reduced.outcome is stage.ReductionOutcome.REDUCED
    assert reduced.frame is not None
    pd.testing.assert_frame_equal(reduced.frame, expected, check_exact=True)


def test_compacting_the_partials_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = np.random.default_rng(3)
    frame = pd.DataFrame(
        {
            "k1": rng.choice(_LABELS, 2_000),
            "k2": rng.choice(["x", "y", "z"], 2_000),
            "v": rng.integers(0, 400, 2_000) / 4,
        }
    )
    monkeypatch.setattr(stage, "_COMPACT_ROWS", 7)
    pf = _write(tmp_path, frame, 100)
    reduction = GroupReduction(("k1", "k2"), "v")
    reduced = stage.reduce_parquet(pf, reduction, batch_rows=37)
    assert reduced.frame is not None
    pd.testing.assert_frame_equal(reduced.frame, _reference(pf, reduction))


def test_a_nan_counts_as_missing_as_pandas_counts_it(tmp_path: Path) -> None:
    # Written by pyarrow, not pandas: the NaN stays a NaN in the file instead of becoming a null.
    path = tmp_path / "nan.parquet"
    table = pa.table(
        {
            "k": ["a", "a", "b", "c"],
            "v": pa.array([1.0, float("nan"), 2.0, float("nan")]),
        }
    )
    pq.write_table(table, path)
    pf = pq.ParquetFile(path)
    reduction = GroupReduction(("k",), "v")
    reduced = stage.reduce_parquet(pf, reduction)
    assert reduced.frame is not None
    pd.testing.assert_frame_equal(reduced.frame, _reference(pf, reduction))


def test_a_categorical_key_keeps_every_category(tmp_path: Path) -> None:
    frame = pd.DataFrame(
        {
            "k": pd.Categorical(["n", "s", "n", None], categories=["s", "n", "w"]),
            "v": [1.0, 2.0, 3.0, 4.0],
        }
    )
    reduced = stage.reduce_parquet(_write(tmp_path, frame), GroupReduction(("k",), "v"))
    assert reduced.frame is not None
    assert list(reduced.frame["k"].cat.categories) == ["s", "n", "w"]
    assert len(reduced.frame) == 3


@pytest.mark.parametrize(
    ("frame", "reduction"),
    [
        (pd.DataFrame({"k": ["a"], "v": ["1"]}), GroupReduction(("k",), "v")),
        (pd.DataFrame({"k": ["a"], "v": [True]}), GroupReduction(("k",), "v")),
        (pd.DataFrame({"k": ["a"], "v": [1.0]}), GroupReduction(("k",), "gone")),
        (pd.DataFrame({"k": ["a"], "v": [1.0]}), GroupReduction(("k", "k"), "v")),
        (pd.DataFrame({"k": [[1, 2]], "v": [1.0]}), GroupReduction(("k",), "v")),
    ],
    ids=["text-value", "bool-value", "missing-column", "repeated-key", "nested-key"],
)
def test_what_cannot_be_matched_exactly_is_not_reducible(
    tmp_path: Path, frame: pd.DataFrame, reduction: GroupReduction
) -> None:
    outcome = stage.reduce_parquet(_write(tmp_path, frame), reduction).outcome
    assert outcome is stage.ReductionOutcome.NOT_REDUCIBLE


def test_too_many_groups_is_not_stored(tmp_path: Path) -> None:
    frame = pd.DataFrame({"k": [f"g{i}" for i in range(10)], "v": [1.0] * 10})
    reduced = stage.reduce_parquet(
        _write(tmp_path, frame), GroupReduction(("k",), "v"), max_groups=5
    )
    assert reduced.outcome is stage.ReductionOutcome.TOO_MANY_GROUPS
    assert reduced.frame is None


def test_the_cache_key_is_a_valid_idempotency_key_shared_by_equal_reductions() -> None:
    dataset = "0b9a6a3e-6a37-4a0a-8f5e-2c8d7d3b9a01"
    bar = reduction_for("bar", {"category_column": "r", "value_column": "s"})
    pie = reduction_for("pie", {"category_column": "r", "value_column": "s"})
    other = reduction_for("bar", {"category_column": "r", "value_column": "t"})
    assert bar is not None and pie is not None and other is not None
    key, retry = stage.cache_key(dataset, bar), stage.cache_key(dataset, bar, 1)
    for value in (key, retry):
        validate_idempotency_key(value)
        assert len(value) <= 64
    assert key == stage.cache_key(dataset, pie)
    assert key != stage.cache_key(dataset, other)
    assert retry == f"{key}:r1" and key.endswith(f":v{REDUCER_VERSION}")


def _params(**change: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "dataset_id": "0b9a6a3e-6a37-4a0a-8f5e-2c8d7d3b9a01",
        "keys": ["a", "b"],
        "value": "v",
        "non_negative": False,
        "reducer_version": REDUCER_VERSION,
    }
    params.update(change)
    return params


@pytest.mark.parametrize(
    "params",
    [
        {**_params(), "extra": 1},
        _params(dataset_id="not-a-uuid"),
        _params(keys=[]),
        _params(keys=[f"k{i}" for i in range(stage.MAX_KEYS + 1)]),
        _params(keys="a"),
        _params(keys=["a", "v"]),
        _params(value="x" * (stage.MAX_NAME_CHARS + 1)),
        _params(non_negative=1),
        _params(reducer_version=REDUCER_VERSION + 1),
        _params(reducer_version=True),
    ],
)
def test_malformed_parameters_are_refused(params: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        stage._clean(params)


# ------------------------------------------------------------------ the job and the cache

FRAME = pd.DataFrame(
    {
        "region": ["n", "s", "e", "w", None] * 6,
        "product": ["a", "b", "c"] * 10,
        "sales": [float(i % 7) / 4 for i in range(30)],
        "delta": [float(i % 5) - 2 for i in range(30)],
    }
)
BAR = GroupReduction(("region", "product"), "sales")


@pytest.fixture
def world() -> World:
    return make_world(FRAME)


def _request(world: World, reduction: GroupReduction = BAR) -> stage.CachedReduction:
    return stage.request_reduction(
        project=world.project,
        actor=world.viewer.user,
        record=world.dataset,
        reduction=reduction,
    )


@pytest.mark.django_db
def test_a_viewer_starts_the_job_and_then_reads_the_stored_reduction(
    world: World,
) -> None:
    first = _request(world)
    assert first.state is stage.CacheState.PENDING and first.job is not None
    assert first.job.kind == JobKind.REDUCE_CHART
    assert first.job.created_by == world.viewer.user
    assert _request(world).job == first.job  # the row is the cache: no second job

    execute_job(first.job.pk)
    ready = _request(world)
    assert ready.state is stage.CacheState.READY and ready.job is not None
    result = ready.job.result
    # Against the frame as the store holds it: a missing text key reads back as None, not NaN.
    stored = pq.read_table(io.BytesIO(parquet_bytes(FRAME))).to_pandas()
    expected = apply_reduction(stored, BAR)
    assert result["outcome"] == "reduced" and result["rows"] == len(expected)
    assert result["storage_key"].startswith(
        f"{world.org.pk}/datasets/{world.dataset.pk}/reductions/j001-"
    )
    # The contract the render relies on: the unchanged builder draws the same figure from the stored reduction as
    # from the whole stored frame (a missing text key reads back from Parquet as None where pandas grouped a NaN).
    loaded = stage.load_reduced(ready.job)
    assert len(loaded) == len(expected)
    spec = {
        "category_column": "region",
        "series_column": "product",
        "value_column": "sales",
    }
    core_bridge.get_process_context()  # seeds the chart registry, as the render does
    bar = get_chart("bar").chart_class
    assert bar.build(loaded, **spec).to_json() == bar.build(stored, **spec).to_json()
    assert Job.objects.filter(kind=JobKind.REDUCE_CHART).count() == 1
    report = lifecycle.reconcile_tenant_storage(world.org)
    assert result["storage_key"] not in report.objects_without_rows


@pytest.mark.django_db
def test_a_failed_job_is_retried_once_then_the_chart_keeps_the_sample(
    world: World,
) -> None:
    def fail(ctx: Any) -> Any:
        raise JobError(JobErrorCode.OPERATION_FAILED)

    failing = JobHandler(
        validate_params=stage.validate_params,
        run=fail,
        capability=stage.HANDLER.capability,
    )
    with override_handler(JobKind.REDUCE_CHART.value, failing):
        first = _request(world)
        assert first.job is not None
        execute_job(first.job.pk)
        retry = _request(world)
        assert retry.state is stage.CacheState.PENDING and retry.job is not None
        assert retry.job.idempotency_key == f"{first.job.idempotency_key}:r1"
        execute_job(retry.job.pk)
        final = _request(world)
    assert final.state is stage.CacheState.UNAVAILABLE
    assert final.reason is stage.UnavailableReason.FAILED
    assert Job.objects.filter(kind=JobKind.REDUCE_CHART).count() == 2


@pytest.mark.django_db
def test_a_treemaps_negative_value_is_reported_and_nothing_is_stored(
    world: World,
) -> None:
    treemap = GroupReduction(("region", "product"), "delta", non_negative=True)
    pending = _request(world, treemap)
    assert pending.job is not None
    execute_job(pending.job.pk)
    done = _request(world, treemap)
    assert done.state is stage.CacheState.UNAVAILABLE
    assert done.reason is stage.UnavailableReason.NEGATIVE_VALUES
    assert done.job is not None and done.job.result["storage_key"] is None
    prefix = f"{world.org.pk}/datasets/{world.dataset.pk}/reductions/"
    assert not list(get_store(world.org).list_prefix(prefix))


@pytest.mark.django_db
def test_over_quota_the_chart_keeps_the_sample(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise QuotaExceededError(UsageKind.JOB_SECONDS.value)

    monkeypatch.setattr(services.quotas, "assert_available", refuse)
    answer = _request(world)
    assert answer.state is stage.CacheState.UNAVAILABLE
    assert answer.reason is stage.UnavailableReason.OVER_QUOTA
    assert not Job.objects.filter(kind=JobKind.REDUCE_CHART).exists()


@pytest.mark.django_db
def test_a_non_member_cannot_start_a_reduction(world: World) -> None:
    answer = stage.request_reduction(
        project=world.project,
        actor=world.outsider,
        record=world.dataset,
        reduction=BAR,
    )
    assert answer.state is stage.CacheState.UNAVAILABLE
    assert answer.reason is stage.UnavailableReason.FORBIDDEN


@pytest.mark.django_db
def test_an_abandoned_job_queues_every_key_its_attempts_could_have_written(
    world: World,
) -> None:
    pending = _request(world)
    assert pending.job is not None
    Job.objects.filter(pk=pending.job.pk).update(attempts=2)
    pending.job.refresh_from_db()
    stage.abandon_reduction(pending.job)
    queued = set(
        OrphanedObject.objects.for_organization(world.org).values_list(
            "storage_key", flat=True
        )
    )
    assert {
        f"{world.org.pk}/datasets/{world.dataset.pk}/reductions/"
        f"j{attempt:03d}-{pending.job.pk.hex}.parquet"
        for attempt in (1, 2)
    } <= queued


@pytest.mark.django_db
def test_the_worker_resolves_the_dataset_inside_the_jobs_own_project(
    world: World,
) -> None:
    pending = _request(world)
    assert pending.job is not None
    elsewhere = Project.objects.create(organization=world.org, name="Second")
    Job.objects.filter(pk=pending.job.pk).update(project=elsewhere)
    execute_job(pending.job.pk)
    pending.job.refresh_from_db()
    assert pending.job.status == JobStatus.FAILED
    assert pending.job.error_code == JobErrorCode.NOT_FOUND.value
