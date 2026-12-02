# File: apps/api/uadas_api/jobs/migrations/0004_job_kind_reduce_chart.py
# Chart intelligence CI.4b: the ``reduce_chart`` job kind. As in 0003, the kind set is a CHECK
# constraint as well as the field's choices, so the constraint is replaced with the wider one.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0003_job_kinds_run_operation_build_report"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="job",
            name="ck_job_kind",
        ),
        migrations.AlterField(
            model_name="job",
            name="kind",
            field=models.CharField(
                choices=[
                    ("ingest_dataset", "Ingest dataset"),
                    ("run_operation", "Run a stage operation"),
                    ("build_report", "Build a report"),
                    ("reduce_chart", "Reduce a dataset for a chart"),
                ],
                max_length=32,
            ),
        ),
        migrations.AddConstraint(
            model_name="job",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        [
                            "ingest_dataset",
                            "run_operation",
                            "build_report",
                            "reduce_chart",
                        ],
                    )
                ),
                name="ck_job_kind",
            ),
        ),
    ]
