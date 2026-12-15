# File: apps/api/uadas_api/workspaces/migrations/0005_recommendationset.py
# Chart intelligence CI.5b: the stored chart suggestions of a dataset (``RecommendationSet``).

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0001_initial"),
        ("workspaces", "0004_chart_type_kpi"),
    ]

    operations = [
        migrations.CreateModel(
            name="RecommendationSet",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("fingerprint_version", models.PositiveSmallIntegerField()),
                ("recommender_version", models.PositiveSmallIntegerField()),
                ("fingerprint_hash", models.CharField(max_length=64)),
                ("fingerprint", models.JSONField()),
                ("suggestions", models.JSONField(default=list)),
                ("job_id", models.UUIDField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "dataset",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recommendation_sets",
                        to="workspaces.datasetrecord",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="accounts.organization",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recommendation_sets",
                        to="workspaces.project",
                    ),
                ),
            ],
            options={
                "abstract": False,
                "base_manager_name": "objects",
                "constraints": [
                    models.UniqueConstraint(
                        fields=(
                            "organization",
                            "dataset",
                            "fingerprint_version",
                            "recommender_version",
                        ),
                        name="uq_recset_org_dataset_versions",
                    )
                ],
            },
        ),
    ]
