# File: apps/api/uadas_api/stages/recommend.py
"""The ``recommend_charts`` job: fingerprint a stored dataset and keep the charts suggested for it (CI.5b).

The plan's automatic trigger (``plans/phase-4-chart-intelligence.md`` section 3.10, as corrected by the architect
review in section 9.5): when a dataset comes into being -- an ingest, or a stage that derives one -- one job is
queued **in the same transaction** that creates the dataset row (:func:`request_recommendations`), so the set exists
for every dataset without anyone asking. A dedicated job handler, not a core tool: a VISUALIZE tool is forced to
return a figure and a tool handler loads the whole frame, where this needs one streamed pass
(:func:`~uadas_api.stages.fingerprint.fingerprint_frame`) and no figure.

The worker body (:func:`run_recommendation`) re-resolves the dataset inside the job's own project, fingerprints the
stored frame, ranks it with the unchanged core recommender, keeps only suggestions that pass gate 3
(:func:`~uadas_core.visualization.chart_candidates.check_spec_fit`, a backstop: the recommender cannot make one that
fails), and writes the :class:`~uadas_api.workspaces.models.RecommendationSet` in its ``commit``. That commit runs in
the transaction that marks the job succeeded under the attempt fence, so a superseded worker's set rolls back with it.

Why a failure to *queue* never fails the ingest: suggestions are a convenience. Over the job-time quota, a member who
may not start jobs, or a key collision all mean "no automatic set", and the route of CI.5c can start one later.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

import pyarrow as pa
from django.core.exceptions import ValidationError
from django.db import transaction

from uadas_api.accounts.models import User
from uadas_api.accounts.permissions import Capability
from uadas_api.jobs import services
from uadas_api.jobs.choices import JobKind, JobStatus
from uadas_api.jobs.errors import (
    IdempotencyConflictError,
    JobError,
    JobErrorCode,
    JobPermissionError,
)
from uadas_api.jobs.models import Job
from uadas_api.jobs.registry import Completion, JobContext, JobHandler
from uadas_api.quotas.errors import QuotaExceededError
from uadas_api.stages import frames
from uadas_api.stages.fingerprint import fingerprint_frame
from uadas_api.storage import keys
from uadas_api.storage.errors import InvalidKeyError
from uadas_api.storage.store import get_store
from uadas_api.web.config import api_config
from uadas_api.workspaces.models import DatasetRecord, Project, RecommendationSet
from uadas_core.analysis.fingerprint import FINGERPRINT_VERSION
from uadas_core.visualization.chart_candidates import check_spec_fit
from uadas_core.visualization.chart_recommender import (
    RECOMMENDER_VERSION,
    ChartSuggestion,
    recommend_from_fingerprint,
)

_logger = logging.getLogger(__name__)

# Suggestions kept per dataset: more than the shelf shows (CI.6), so a dismissed one has a successor.
MAX_SUGGESTIONS = 12
# Seconds after which the core's fingerprint stages stop and give a partial fingerprint (never an error).
TIME_BUDGET_SECONDS = 30.0
# Retries after a failed or cancelled job: one, as for a reduction (decision 7).
RETRIES = 1
_PARAM_FIELDS = frozenset({"dataset_id", "fingerprint_version", "recommender_version"})


def _invalid(what: str) -> ValidationError:
    return ValidationError(
        f"invalid recommendation parameter: {what}", code="invalid_recommendation"
    )


def _clean(params: Mapping[str, Any]) -> dict[str, Any]:
    """Shape and meaning of ``params`` (no database). A job of another version is refused: its set is stale."""
    if set(params) != _PARAM_FIELDS:
        raise _invalid("fields")
    try:
        dataset_id = keys.uuid_text(params["dataset_id"], "dataset id")
    except InvalidKeyError:
        raise _invalid("dataset id") from None
    for name, current in (
        ("fingerprint_version", FINGERPRINT_VERSION),
        ("recommender_version", RECOMMENDER_VERSION),
    ):
        if type(params[name]) is not int or params[name] != current:
            raise _invalid(name)
    return {
        "dataset_id": dataset_id,
        "fingerprint_version": FINGERPRINT_VERSION,
        "recommender_version": RECOMMENDER_VERSION,
    }


def validate_params(organization_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
    """The registry's creation-time check: :func:`_clean` plus 'the dataset belongs to the organization'."""
    cleaned = _clean(params)
    if (
        not DatasetRecord.objects.for_organization(organization_id)
        .filter(pk=cleaned["dataset_id"])
        .exists()
    ):
        raise _invalid("dataset")
    return cleaned


def cache_key(dataset_id: Any, retry: int = 0) -> str:
    """The idempotency key: ``rc:<dataset hex>:f<fingerprint version>:r<recommender version>`` (``:x<n>`` a retry).

    The versions are in the key, so a deploy that changes either rule set queues a new job instead of finding the
    old one. At most 50 characters, inside the key column's 64.
    """
    dataset = uuid.UUID(keys.uuid_text(dataset_id, "dataset id")).hex
    key = f"rc:{dataset}:f{FINGERPRINT_VERSION}:r{RECOMMENDER_VERSION}"
    return f"{key}:x{retry}" if retry else key


def suggestion_json(suggestion: ChartSuggestion) -> dict[str, Any]:
    """A suggestion as the plain JSON a set stores (column names and scores; never a value)."""
    data = asdict(suggestion)
    data["intent"] = None if suggestion.intent is None else str(suggestion.intent)
    return data


def current_set(record: DatasetRecord) -> RecommendationSet | None:
    """The stored set of ``record`` for the running rule versions, or ``None`` (none yet, or only a stale one)."""
    return (
        RecommendationSet.objects.for_organization(record.organization_id)
        .filter(
            dataset=record,
            fingerprint_version=FINGERPRINT_VERSION,
            recommender_version=RECOMMENDER_VERSION,
        )
        .first()
    )


def find_job(record: DatasetRecord) -> Job | None:
    """The latest ``recommend_charts`` job of ``record`` for these versions (the retry if there is one); never starts one."""
    scope = Job.objects.for_organization(record.organization_id).filter(
        kind=JobKind.RECOMMEND_CHARTS
    )
    found: Job | None = None
    for retry in range(RETRIES + 1):
        job = scope.filter(idempotency_key=cache_key(record.pk, retry)).first()
        if job is None:
            break
        found = job
    return found


def request_recommendations(
    *, project: Project, actor: User | None, record: DatasetRecord
) -> Job | None:
    """The ``recommend_charts`` job of ``record`` (the existing one, the one retry, or a new one), or ``None``.

    Never raises for an expected refusal (see the module docstring): the caller is creating a dataset, and a
    missing suggestion set must not undo that. Called inside the caller's transaction; the broker is told after it
    commits (``services.create_job`` sends from ``on_commit``).
    """
    if actor is None:  # the job's user was deleted: nobody to bill or to check
        return None
    if not api_config().chart_suggestions:
        return None
    scope = Job.objects.for_organization(project.organization_id).filter(
        kind=JobKind.RECOMMEND_CHARTS
    )
    job: Job | None = None
    for retry in range(RETRIES + 1):
        key = cache_key(record.pk, retry)
        job = scope.filter(idempotency_key=key).first()
        if job is None:
            try:
                # A savepoint: a refused creation leaves the caller's transaction usable.
                with transaction.atomic():
                    job = services.create_job(
                        project=project,
                        actor=actor,
                        kind=JobKind.RECOMMEND_CHARTS.value,
                        params={
                            "dataset_id": str(record.pk),
                            "fingerprint_version": FINGERPRINT_VERSION,
                            "recommender_version": RECOMMENDER_VERSION,
                        },
                        idempotency_key=key,
                    ).job
            except (
                QuotaExceededError,
                JobPermissionError,
                IdempotencyConflictError,
                ValidationError,
            ) as error:
                _logger.info("no chart suggestions queued (%s)", type(error).__name__)
                return None
        if job.status in (JobStatus.FAILED, JobStatus.CANCELLED):
            continue
        return job
    return None


def run_recommendation(ctx: JobContext) -> Completion:
    """The worker body of a ``recommend_charts`` job. See the module docstring."""
    if not api_config().chart_suggestions:
        raise JobError(JobErrorCode.CONFLICT)
    org = keys.organization_id(ctx.organization.pk)
    try:
        params = _clean(ctx.params)
    except ValidationError:
        raise JobError(JobErrorCode.INVALID_REQUEST) from None
    record = (
        DatasetRecord.objects.for_organization(org)
        .filter(pk=params["dataset_id"], project=ctx.project)
        .first()
    )
    if record is None:
        raise JobError(JobErrorCode.NOT_FOUND)
    ctx.report(10, "Describing the dataset", force=True)
    try:
        with frames.open_frame(get_store(org), record) as handle:
            fingerprint = fingerprint_frame(
                frames.parquet_file(handle), time_budget=TIME_BUDGET_SECONDS
            )
    except (pa.ArrowException, OSError) as error:
        # The class only: a pyarrow message can quote a column name or a value.
        _logger.warning("a fingerprint failed (%s)", type(error).__name__)
        raise JobError(JobErrorCode.OPERATION_FAILED) from None
    ctx.check_cancelled()
    ctx.report(70, "Choosing charts", force=True)
    suggestions = [
        suggestion_json(s)
        for s in recommend_from_fingerprint(fingerprint, MAX_SUGGESTIONS)
        if check_spec_fit(s.chart_type, s.params, fingerprint) is None
    ]
    fingerprint_json = fingerprint.to_dict()
    digest = fingerprint.fingerprint_hash()
    project, job_id = ctx.project, ctx.job.pk

    def commit() -> (
        None
    ):  # inside the transaction that marks the job succeeded (the fence)
        if not DatasetRecord.objects.filter(pk=record.pk).exists():
            raise JobError(JobErrorCode.NOT_FOUND)  # deleted while it was described
        RecommendationSet.objects.update_or_create(
            organization_id=org,
            dataset=record,
            fingerprint_version=FINGERPRINT_VERSION,
            recommender_version=RECOMMENDER_VERSION,
            defaults={
                "project": project,
                "fingerprint": fingerprint_json,
                "fingerprint_hash": digest,
                "suggestions": suggestions,
                "job_id": job_id,
            },
        )

    return Completion(
        result={
            "dataset_id": str(record.pk),
            "fingerprint_hash": digest,
            "suggestions": len(suggestions),
            "partial": fingerprint.partial,
        },
        commit=commit,
    )


HANDLER = JobHandler(
    validate_params=validate_params,
    run=run_recommendation,
    capability=Capability.READ,
)
