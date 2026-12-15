# File: apps/api/tests/test_stages_recommend.py
"""The ``recommend_charts`` job (chart intelligence CI.5b): the stored set, its fence, and the trigger's refusals.

The core proves the ranking and gate 3 (``tests/visualization/test_spec_fit.py``); this file proves what only the
API can break: the set is written from the stored frame inside the job's fenced commit (a superseded worker writes
nothing), every stored suggestion passes gate 3 against the stored fingerprint, the fingerprint reads back for a
later synchronous re-rank, the job row is the idempotency cache with one retry, and a refusal to queue (quota,
membership, a deleted user) returns ``None`` instead of failing the dataset's creation. That ingest and a cleaning
stage queue it is asserted in ``test_ingest.py`` and ``test_web_stages.py``.
"""

from __future__ import annotations

from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from web_support import World, make_world

from uadas_api import core_bridge
from uadas_api.jobs import services
from uadas_api.jobs.choices import JobKind, JobStatus
from uadas_api.jobs.errors import JobError, JobErrorCode
from uadas_api.jobs.execution import execute_job
from uadas_api.jobs.models import Job, validate_idempotency_key
from uadas_api.jobs.registry import Completion, JobContext, JobHandler, override_handler
from uadas_api.quotas.choices import UsageKind
from uadas_api.quotas.errors import QuotaExceededError
from uadas_api.stages import recommend as stage
from uadas_api.workspaces.models import Project, RecommendationSet
from uadas_core.analysis.fingerprint import FINGERPRINT_VERSION, DataFingerprint
from uadas_core.visualization.chart_candidates import check_spec_fit
from uadas_core.visualization.chart_recommender import RECOMMENDER_VERSION

FRAME = pd.DataFrame(
    {
        "month": pd.date_range("2024-01-01", periods=24, freq="MS"),
        "region": ["north", "south", "east"] * 8,
        "revenue": [100.0 + 3 * i for i in range(24)],
        "cost": [60.0 + (i % 5) for i in range(24)],
    }
)


@pytest.fixture
def world() -> World:
    core_bridge.get_process_context()  # seeds the chart registry, as a worker's start does
    return make_world(FRAME)


def _request(world: World, actor: Any = None) -> Job | None:
    return stage.request_recommendations(
        project=world.project,
        actor=world.editor.user if actor is None else actor,
        record=world.dataset,
    )


@pytest.mark.django_db
def test_the_job_stores_suggestions_that_pass_gate_3_and_a_fingerprint_that_reads_back(
    world: World,
) -> None:
    job = _request(world)
    assert job is not None and job.kind == JobKind.RECOMMEND_CHARTS
    assert _request(world) == job  # the row is the cache: no second job
    execute_job(job.pk)
    job.refresh_from_db()
    assert job.status == JobStatus.SUCCEEDED

    (stored,) = RecommendationSet.objects.for_organization(world.org)
    assert (stored.dataset_id, stored.project_id) == (
        world.dataset.pk,
        world.project.pk,
    )
    assert (stored.fingerprint_version, stored.recommender_version) == (
        FINGERPRINT_VERSION,
        RECOMMENDER_VERSION,
    )
    assert stored.job_id == job.pk
    fingerprint = DataFingerprint.from_dict(stored.fingerprint)
    assert fingerprint.fingerprint_hash() == stored.fingerprint_hash
    assert fingerprint.rows == len(FRAME)
    assert 0 < len(stored.suggestions) <= stage.MAX_SUGGESTIONS
    for suggestion in stored.suggestions:
        assert (
            check_spec_fit(suggestion["chart_type"], suggestion["params"], fingerprint)
            is None
        )
    assert any(s["chart_type"] == "line" for s in stored.suggestions)

    # The job row holds ids, a hash and counts: no column name, no value.
    assert job.result == {
        "dataset_id": str(world.dataset.pk),
        "fingerprint_hash": stored.fingerprint_hash,
        "suggestions": len(stored.suggestions),
        "partial": False,
    }
    assert (
        _request(world) == job
    )  # a succeeded job is the answer, not a reason to start another


@pytest.mark.django_db
def test_a_worker_that_lost_its_fence_writes_no_set(world: World) -> None:
    def superseded(ctx: JobContext) -> Completion:
        completion = stage.run_recommendation(ctx)
        # Another worker claimed the job while this one worked: its attempt number moved on.
        Job.objects.filter(pk=ctx.job.pk).update(attempts=F("attempts") + 1)
        return completion

    handler = JobHandler(
        validate_params=stage.validate_params,
        run=superseded,
        capability=stage.HANDLER.capability,
    )
    with override_handler(JobKind.RECOMMEND_CHARTS.value, handler):
        job = _request(world)
        assert job is not None
        execute_job(job.pk)
    assert not RecommendationSet.objects.exists()


@pytest.mark.django_db
def test_a_failed_job_is_retried_once_then_nothing_is_queued(world: World) -> None:
    def fail(ctx: Any) -> Any:
        raise JobError(JobErrorCode.OPERATION_FAILED)

    failing = JobHandler(
        validate_params=stage.validate_params,
        run=fail,
        capability=stage.HANDLER.capability,
    )
    with override_handler(JobKind.RECOMMEND_CHARTS.value, failing):
        first = _request(world)
        assert first is not None
        execute_job(first.pk)
        retry = _request(world)
        assert (
            retry is not None and retry.idempotency_key == f"{first.idempotency_key}:x1"
        )
        execute_job(retry.pk)
        assert _request(world) is None
    assert Job.objects.filter(kind=JobKind.RECOMMEND_CHARTS).count() == 2
    assert not RecommendationSet.objects.exists()


@pytest.mark.django_db
def test_a_refusal_to_queue_returns_none_and_never_raises(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _request(world, actor=world.outsider) is None  # not a member
    assert (
        stage.request_recommendations(
            project=world.project, actor=None, record=world.dataset
        )
        is None
    )

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise QuotaExceededError(UsageKind.JOB_SECONDS.value)

    monkeypatch.setattr(services.quotas, "assert_available", refuse)
    assert _request(world) is None
    assert not Job.objects.filter(kind=JobKind.RECOMMEND_CHARTS).exists()


@pytest.mark.django_db
def test_a_viewer_may_start_it_and_the_worker_stays_inside_the_jobs_project(
    world: World,
) -> None:
    job = _request(
        world, actor=world.viewer.user
    )  # capability ``read``, as a reduction
    assert job is not None
    elsewhere = Project.objects.create(organization=world.org, name="Second")
    Job.objects.filter(pk=job.pk).update(project=elsewhere)
    execute_job(job.pk)
    job.refresh_from_db()
    assert (job.status, job.error_code) == (
        JobStatus.FAILED,
        JobErrorCode.NOT_FOUND.value,
    )
    assert not RecommendationSet.objects.exists()


def test_the_key_is_valid_and_names_both_versions() -> None:
    key = stage.cache_key("12345678-1234-5678-1234-567812345678")
    assert key == (
        f"rc:12345678123456781234567812345678:f{FINGERPRINT_VERSION}:r{RECOMMENDER_VERSION}"
    )
    validate_idempotency_key(key)
    validate_idempotency_key(stage.cache_key("12345678-1234-5678-1234-567812345678", 1))


def _params(**change: Any) -> dict[str, Any]:
    return {
        "dataset_id": "12345678-1234-5678-1234-567812345678",
        "fingerprint_version": FINGERPRINT_VERSION,
        "recommender_version": RECOMMENDER_VERSION,
        **change,
    }


@pytest.mark.parametrize(
    "params",
    [
        _params(dataset_id="not-a-uuid"),
        _params(
            fingerprint_version=FINGERPRINT_VERSION - 1
        ),  # queued before a deploy: stale
        _params(recommender_version=str(RECOMMENDER_VERSION)),
        _params(extra=1),
        {k: v for k, v in _params().items() if k != "dataset_id"},
    ],
)
def test_malformed_or_stale_parameters_are_refused(params: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        stage._clean(params)


@pytest.mark.django_db(transaction=True)
def test_a_refusal_inside_the_callers_transaction_leaves_it_usable(
    world: World,
) -> None:
    # As in ingest's commit: the refusal happens inside an open transaction that must still commit its rows.
    with transaction.atomic():
        assert _request(world, actor=world.outsider) is None
        Project.objects.create(organization=world.org, name="Written after the refusal")
    assert Project.objects.filter(name="Written after the refusal").exists()
