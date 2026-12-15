# File: apps/api/uadas_api/workspaces/models.py
"""Workspace rows: ``Project``, ``DatasetRecord``, ``ChartSpec``, ``Dashboard``, ``RecommendationSet``.

Why: these are the database form of the core's session value types
(``uadas_core.models.workspace``: ``Dataset``, ``Visualization``, ``Dashboard``) and of
its ``Project``. They deliberately store *descriptions*, never data: a dataset's frame
lives in object storage under ``storage_key`` (3.4), a chart is its ``spec`` (the chart
name and parameters, so it can be rebuilt), a dashboard is a ``layout`` of tile
references.

The core's non-cascade rule is preserved, not "fixed": ``DatasetRecord.parent_dataset_id``
is a plain nullable UUID, **not** a foreign key, exactly as ``Dataset.parent_dataset_id``
is a plain string. Deleting a dataset never deletes or nulls its children, and an
orphaned ``parent_dataset_id`` (parent closed or never saved) is normal state that
lineage readers must tolerate. ``ChartSpec.dataset`` is ``SET_NULL`` for the same reason
(a visualization may outlive its dataset). Project containment cascades for rows that
own no stored object (``ChartSpec``, ``Dashboard``, the pipeline rows); ``RecommendationSet`` is a cache and
also cascades with its *dataset* (see the class); the rows that *do*
own one (``DatasetRecord``, ``Report``) hold their project with ``PROTECT``.

What that ``PROTECT`` does and does not do: it stops ``Project.delete()`` while such rows
exist. It does **not** by itself protect the stored object. Since Phase 3.4 a ``post_delete``
receiver (``uadas_api.storage.signals``) queues the row's objects for deletion in the delete's own
transaction and they are removed after commit (``uadas_api.storage.lifecycle``), so
``DatasetRecord.delete()`` -- by instance, queryset or cascade -- no longer orphans the bucket
object; ``QuerySet._raw_delete`` and raw SQL still bypass it.

``parent_dataset_id`` may dangle (the parent was closed, or never saved) but may not name
a dataset of *another organization*; that is checked on every write path.

``DatasetRecord.id`` is the core ``Dataset.dataset_id`` (a UUID string) so a record and
the in-memory dataset it persists share one identity.
"""

from __future__ import annotations

from typing import Any, ClassVar

from django.conf import settings
from django.db import models

from uadas_api.tenancy import TenantOwnedModel
from uadas_api.workspaces.choices import ChartType, SourceFormat


class Project(TenantOwnedModel):
    """A named workspace inside an organization; the unit datasets and charts belong to."""

    name = models.CharField(max_length=200)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantOwnedModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uq_project_org_name"
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "created_at"], name="ix_project_org_ts"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class DatasetRecord(TenantOwnedModel):
    """The persisted description of one dataset (the data itself is in object storage)."""

    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name="datasets"
    )
    name = models.CharField(max_length=255)
    source_format = models.CharField(max_length=32, choices=SourceFormat.choices)
    # Plain UUID, NOT a ForeignKey: mirrors the core's non-cascade lineage rule.
    parent_dataset_id = models.UUIDField(null=True, blank=True)
    storage_key = models.CharField(max_length=512)
    # SHA-256 (lower-case hex) of the stored Parquet frame, as verified when it was written
    # (3.5 ingest). Blank only for rows that predate it; lets a reader check the object
    # against the row without a ``HEAD`` and survives a bucket-side metadata edit.
    sha256 = models.CharField(max_length=64, blank=True)
    row_count = models.PositiveBigIntegerField()
    column_count = models.PositiveBigIntegerField()
    derivation_description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantOwnedModel.Meta):
        constraints = [
            models.CheckConstraint(
                condition=models.Q(sha256="")
                | models.Q(sha256__regex=r"^[0-9a-f]{64}$"),
                name="ck_dataset_sha256_shape",
            ),
            models.CheckConstraint(
                condition=models.Q(row_count__gte=0), name="ck_dataset_rows_nonneg"
            ),
            models.CheckConstraint(
                condition=models.Q(column_count__gte=0), name="ck_dataset_cols_nonneg"
            ),
            models.CheckConstraint(
                condition=~models.Q(parent_dataset_id=models.F("id")),
                name="ck_dataset_not_own_parent",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "project", "created_at"],
                name="ix_dataset_org_proj_ts",
            ),
            models.Index(
                fields=["organization", "parent_dataset_id"],
                name="ix_dataset_org_parent",
            ),
        ]

    # Enforced by TenantOwnedModel on every write path: starts with "<organization_id>/".
    storage_key_field = "storage_key"
    # Lineage may dangle (core non-cascade rule) but must not point into another tenant.
    soft_tenant_refs: ClassVar[dict[str, str]] = {
        "parent_dataset_id": "workspaces.DatasetRecord"
    }

    def __str__(self) -> str:
        return self.name


class ChartSpec(TenantOwnedModel):
    """A saved chart: which chart, with what parameters, optionally over which dataset."""

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="chart_specs"
    )
    dataset = models.ForeignKey(
        DatasetRecord,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="chart_specs",
    )
    chart_type = models.CharField(max_length=32, choices=ChartType.choices)
    spec: models.JSONField[Any] = models.JSONField(default=dict, blank=True)
    title = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantOwnedModel.Meta):
        indexes = [
            models.Index(
                fields=["organization", "project", "created_at"],
                name="ix_chart_org_proj_ts",
            ),
        ]

    def __str__(self) -> str:
        return self.title or self.chart_type


class RecommendationSet(TenantOwnedModel):
    """The charts suggested for one dataset, and the fingerprint they were ranked from (chart intelligence CI.5).

    Written by the ``recommend_charts`` job (``uadas_api.stages.recommend``) inside the transaction that marks the
    job succeeded, so a superseded worker's write rolls back with its lost fence. One row per dataset and pair of
    versions: a dataset is immutable (cleaning makes a new one), so a set goes stale only when the fingerprint's or
    the recommender's rules change, and a new version gets a new row rather than overwriting the old one's meaning.

    It is a cache, not user work: it **cascades** with its dataset (a suggestion for a deleted dataset names
    columns that no longer exist), which the non-cascade rule for datasets and charts does not cover. It holds
    column names (tenant text) and statistics, never a cell value. ``fingerprint`` is kept so a column selection
    is ranked again synchronously without reading the data; ``suggestions`` are the stored ranking, each one a
    ``ChartSuggestion`` as plain JSON that passed gate 3 when it was written. ``job_id`` is the job that wrote it,
    a plain UUID (the jobs app already depends on this one).
    """

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="recommendation_sets"
    )
    dataset = models.ForeignKey(
        DatasetRecord, on_delete=models.CASCADE, related_name="recommendation_sets"
    )
    fingerprint_version = models.PositiveSmallIntegerField()
    recommender_version = models.PositiveSmallIntegerField()
    fingerprint_hash = models.CharField(max_length=64)
    fingerprint: models.JSONField[Any] = models.JSONField()
    suggestions: models.JSONField[Any] = models.JSONField(default=list)
    job_id = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantOwnedModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "dataset",
                    "fingerprint_version",
                    "recommender_version",
                ],
                name="uq_recset_org_dataset_versions",
            ),
        ]

    def __str__(self) -> str:
        return f"recommendations v{self.fingerprint_version}.{self.recommender_version}"


class Dashboard(TenantOwnedModel):
    """An arrangement of saved charts; ``layout`` holds the tile grid."""

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="dashboards"
    )
    name = models.CharField(max_length=200)
    layout: models.JSONField[Any] = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantOwnedModel.Meta):
        indexes = [
            models.Index(
                fields=["organization", "project", "created_at"],
                name="ix_dash_org_proj_ts",
            ),
        ]

    def __str__(self) -> str:
        return self.name
