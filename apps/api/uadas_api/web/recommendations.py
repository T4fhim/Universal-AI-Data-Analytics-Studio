# File: apps/api/uadas_api/web/recommendations.py
"""A dataset's suggested charts (chart intelligence CI.5c): read them, start them, narrow them, accept one.

The set itself is made by the ``recommend_charts`` job (:mod:`uadas_api.stages.recommend`), queued when the dataset
was created. These routes only read it, ask for it, rank it again for a column selection, and turn one suggestion
into a saved chart:

* ``GET .../recommendations`` (viewer) is **read-only**: the stored set (``ready``), the job making it (``pending``,
  with ``job_id`` for the existing job-event stream, ``GET .../jobs/{job_id}/events``, so the shelf updates without
  polling), a set that could not be made (``unavailable``) or nothing at all yet (``missing``, a dataset from before
  CI.5). A GET never starts work: a cross-site link must not spend the organization's job time.
* ``POST .../recommendations`` (viewer, as a reduction: the job only reads) starts the job if there is none.
* ``POST .../recommendations/select`` (viewer) ranks the stored fingerprint again for the chosen columns -- a
  synchronous call over a cached description (plan section 3.10, at most ~110 ms measured), never the data.
* ``POST .../recommendations/accept`` (editor) saves a suggested chart through all three gates of section 3.8: the
  shape (the schema), the registry (``charts._check_spec``) and the dataset (``check_spec_fit`` over the stored
  fingerprint), so a spec the dataset cannot draw is a ``422`` with a fixed sentence naming the problem, never the
  generic "could not be built". The chart's ``spec`` stays exactly the builder's parameters.

Nothing here reads a row: every answer is column names, scores and the reason sentences the core built from them.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Annotated, Any

from django.db import transaction
from django.http import HttpRequest
from ninja import Router, Schema, Status
from pydantic import Field

from uadas_api import core_bridge
from uadas_api.accounts.models import Membership, Role
from uadas_api.jobs.choices import JobStatus
from uadas_api.jobs.models import Job
from uadas_api.stages import recommend
from uadas_api.web import throttle
from uadas_api.web.charts import (
    ChartOut,
    ChartTypeName,
    ColumnName,
    SpecValue,
    Title,
    _check_spec,
    _one,
)
from uadas_api.web.config import api_config
from uadas_api.web.errors import ApiError, responses
from uadas_api.web.scope import in_project, member, project_of, user_of
from uadas_api.workspaces.models import (
    ChartSpec,
    DatasetRecord,
    Project,
    RecommendationSet,
)
from uadas_core.analysis.fingerprint import DataFingerprint
from uadas_core.visualization.chart_candidates import SpecProblem, check_spec_fit
from uadas_core.visualization.chart_recommender import recommend_from_fingerprint

router = Router(tags=["recommendations"])
_BASE = "/organizations/{org_id}/projects/{project_id}/datasets/{dataset_id}/recommendations"

# Gate 3's refusals, one fixed sentence each (never a column name or a value).
_PROBLEM_SENTENCE: dict[SpecProblem, str] = {
    SpecProblem.UNKNOWN_CHART: "This chart cannot be suggested for a dataset.",
    SpecProblem.UNKNOWN_VARIANT: "This chart has no such variant.",
    SpecProblem.TOO_FEW_ROWS: "The dataset has too few rows for this chart.",
    SpecProblem.TOO_MANY_ROWS: "The dataset has too many rows for this chart.",
    SpecProblem.MISSING_FIELD: "The chart is missing a column it needs.",
    SpecProblem.WRONG_COUNT: "The chart was given the wrong number of columns.",
    SpecProblem.MISSING_COLUMN: "The chart names a column this dataset does not have.",
    SpecProblem.UNUSABLE_COLUMN: "The chart names a column that cannot be charted.",
    SpecProblem.ROLE_MISMATCH: "A column is the wrong kind for its place in this chart.",
    SpecProblem.CARDINALITY: "A column has too many or too few distinct values for this chart.",
    SpecProblem.NEEDS_UNMET: "A column's values do not suit this chart.",
    SpecProblem.NOT_UNIQUE: "A column repeats values this chart needs to be unique.",
    SpecProblem.REPEATED_COLUMN: "The chart names the same column twice.",
}


class SetState(StrEnum):
    """Where a dataset's suggestions stand."""

    READY = "ready"
    PENDING = "pending"
    UNAVAILABLE = (
        "unavailable"  # the job and its one retry failed, or it could not be queued
    )
    MISSING = "missing"  # never asked for (a dataset from before CI.5): POST starts it
    DISABLED = "disabled"


class SuggestionOut(Schema):
    chart_type: str
    params: dict[str, str | list[str]]
    columns: list[str]
    reason: str
    score: float
    variant: str | None = None
    intent: str | None = None
    terms: dict[str, float] = Field(default_factory=dict)


class RecommendationsOut(Schema):
    """A dataset's suggestions. ``suggestions`` is empty unless ``state`` is ``ready``; ``job_id`` names the job
    to follow while ``pending``. ``partial`` is true when the fingerprint ran out of time (fewer, less certain
    suggestions, never an error)."""

    state: SetState
    suggestions: list[SuggestionOut] = Field(default_factory=list)
    job_id: uuid.UUID | None = None
    fingerprint_hash: str | None = None
    partial: bool = False


class SelectIn(Schema):
    columns: Annotated[list[ColumnName], Field(min_length=1, max_length=50)]
    limit: Annotated[int, Field(ge=1, le=20)] = 8


class AcceptIn(Schema):
    chart_type: ChartTypeName
    title: Title = ""
    spec: dict[str, SpecValue] = Field(default_factory=dict)


def _dataset(
    request: HttpRequest,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
    role: Role,
) -> tuple[Membership, Project, DatasetRecord]:
    membership = member(request, org_id, role)
    project = project_of(membership, project_id)
    return membership, project, in_project(DatasetRecord, project, dataset_id)


def _suggestions(raw: Any) -> list[SuggestionOut]:
    """The stored suggestions, read defensively: a row is data, so an entry this version cannot read is skipped."""
    out: list[SuggestionOut] = []
    for entry in raw if isinstance(raw, list) else []:
        try:
            out.append(SuggestionOut.model_validate(entry))
        except ValueError:
            continue
    return out


def _ready(stored: RecommendationSet) -> RecommendationsOut:
    fingerprint = stored.fingerprint if isinstance(stored.fingerprint, dict) else {}
    notes = fingerprint.get("notes")
    return RecommendationsOut(
        state=SetState.READY,
        suggestions=_suggestions(stored.suggestions),
        job_id=stored.job_id,
        fingerprint_hash=stored.fingerprint_hash,
        partial=isinstance(notes, list) and "deadline" in notes,
    )


def _state(record: DatasetRecord, job: Job | None) -> RecommendationsOut:
    stored = recommend.current_set(record)
    if stored is not None:
        return _ready(stored)
    if job is None:
        return RecommendationsOut(state=SetState.MISSING)
    if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
        return RecommendationsOut(state=SetState.PENDING, job_id=job.pk)
    # Failed or cancelled with the retry spent, or succeeded without a set (the dataset changed under it).
    return RecommendationsOut(state=SetState.UNAVAILABLE, job_id=job.pk)


def _require_enabled() -> None:
    if not api_config().chart_suggestions:
        raise ApiError(409, "Chart suggestions are turned off.")


def _fingerprint(record: DatasetRecord) -> DataFingerprint:
    stored = recommend.current_set(record)
    if stored is None:
        raise ApiError(409, "This dataset has no chart suggestions yet.")
    try:
        return DataFingerprint.from_dict(stored.fingerprint)
    except ValueError:
        raise ApiError(409, "This dataset has no chart suggestions yet.") from None


@router.get(
    _BASE,
    response=responses({200: RecommendationsOut}),
    summary="A dataset's suggested charts (viewer and above)",
    operation_id="recommendations_get",
)
def recommendations_get(
    request: HttpRequest,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
) -> RecommendationsOut:
    _, _, record = _dataset(request, org_id, project_id, dataset_id, Role.VIEWER)
    if not api_config().chart_suggestions:
        return RecommendationsOut(state=SetState.DISABLED)
    return _state(record, recommend.find_job(record))


@router.post(
    _BASE,
    response=responses({200: RecommendationsOut}),
    summary="Start suggesting charts for a dataset (viewer and above)",
    operation_id="recommendations_start",
)
def recommendations_start(
    request: HttpRequest,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
) -> RecommendationsOut:
    membership, project, record = _dataset(
        request, org_id, project_id, dataset_id, Role.VIEWER
    )
    if not api_config().chart_suggestions:
        return RecommendationsOut(state=SetState.DISABLED)
    if recommend.current_set(record) is not None:
        return _state(record, None)
    with transaction.atomic():
        job = recommend.request_recommendations(
            project=project, actor=user_of(membership), record=record
        )
    if job is None:
        # A refusal, or a concurrent request that created the job first (its key clash is a refusal here):
        # answer with whatever job exists, so the client still has one to follow.
        job = recommend.find_job(record)
        if job is None:
            return RecommendationsOut(state=SetState.UNAVAILABLE)
    return _state(record, job)


@router.post(
    f"{_BASE}/select",
    response=responses({200: list[SuggestionOut]}),
    summary="Suggested charts that show the chosen columns (viewer and above)",
    operation_id="recommendations_select",
)
def recommendations_select(
    request: HttpRequest,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
    payload: SelectIn,
) -> list[SuggestionOut]:
    membership, _, record = _dataset(
        request, org_id, project_id, dataset_id, Role.VIEWER
    )
    _require_enabled()
    throttle.enforce("render", user_of(membership).pk, membership.organization_id)
    fingerprint = _fingerprint(record)
    core_bridge.get_process_context()  # seeds the chart registry
    ranked = recommend_from_fingerprint(
        fingerprint, payload.limit, focus=payload.columns
    )
    return [
        SuggestionOut.model_validate(recommend.suggestion_json(s))
        for s in ranked
        if check_spec_fit(s.chart_type, s.params, fingerprint) is None
    ]


@router.post(
    f"{_BASE}/accept",
    response=responses({201: ChartOut}),
    summary="Save a suggested chart for this dataset, checked against it (editor and above)",
    operation_id="recommendations_accept",
)
def recommendations_accept(
    request: HttpRequest,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
    payload: AcceptIn,
) -> Status[ChartOut]:
    _, project, record = _dataset(request, org_id, project_id, dataset_id, Role.EDITOR)
    _require_enabled()
    _check_spec(payload.chart_type, payload.spec)  # gate 2 (gate 1 is the schema)
    issue = check_spec_fit(
        payload.chart_type, payload.spec, _fingerprint(record)
    )  # gate 3
    if issue is not None:
        raise ApiError(422, _PROBLEM_SENTENCE[issue.problem])
    with transaction.atomic():
        chart = ChartSpec.objects.create(
            organization_id=project.organization_id,
            project=project,
            dataset=record,
            chart_type=payload.chart_type,
            title=payload.title,
            spec=payload.spec,
        )
    return Status(201, _one(project, chart))
