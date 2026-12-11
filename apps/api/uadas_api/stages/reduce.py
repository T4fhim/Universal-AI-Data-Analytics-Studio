# File: apps/api/uadas_api/stages/reduce.py
"""The ``reduce_chart`` job: an exact reduction of a whole stored dataset for one chart (chart intelligence CI.4b).

``uadas_core.visualization.render_plan`` decides *whether* a chart reduces (``reduction_for``) and holds the pandas
reference of *how* (``apply_reduction``); this module runs it over a Parquet object of any size in a worker, stores
the small result, and keeps the job row as the cache entry. ``plans/phase-4-chart-intelligence.md`` section 6,
decisions 5 to 8.

Why pyarrow and not DuckDB (decision 5): every reduction CI.4 runs is a *sum* per group, and a sum decomposes per
batch: the sum of the per-batch sums is the sum. So the frame is streamed in record batches, each batch is grouped
with pyarrow's ``group_by`` (columns renamed ``c0 .. cN`` first, so no tenant column name is ever a key of an
aggregation's output), the partial results are merged by grouping them again, and the final, already small frame is
handed to the core's own ``apply_reduction``, which only sorts it and restores its dtypes. That last step is what
makes the parity test (``tests/test_stages_reduce.py``) hold by construction for ordering and dtypes; the sums are
equal up to the last bits of floating-point addition order. No SQL is written, and the
``duckdb-only-in-the-fingerprint-module`` contract is untouched.

The rules this module keeps:

* **Memory is a batch plus the partial groups**, not the frame: the partials are compacted whenever they pass
  :data:`_COMPACT_ROWS`, and a reduction with more than :data:`MAX_GROUPS` groups is abandoned as
  ``too_many_groups`` (the chart keeps the sample) rather than stored.
* **Exactly the reference's semantics**: missing keys are a group of their own, a group whose values are all missing
  sums to missing (``min_count=1``), a float NaN counts as missing (pandas skips it; pyarrow's sum would not, so it is
  turned into a null first), and a treemap's negative value is reported as ``negative_values`` -- the core refuses
  it with the builder's own message -- instead of being hidden inside a sum.
* **A value pandas would sum but pyarrow types differently** (a boolean, a decimal) and anything else the executor
  cannot match exactly is ``not_reducible``: the chart keeps today's labelled sample, never an approximation.
* **Writes are fenced and never reuse a key**: each attempt writes ``<org>/datasets/<id>/reductions/j<attempt>-<job>.parquet``
  (:func:`~uadas_api.storage.keys.dataset_reduction_key`); the job's ``succeeded`` state is committed by the
  attempt-fenced :func:`~uadas_api.jobs.services.finish_succeeded`, and an attempt that loses the fence, is cancelled
  or fails retires its own object. The object lives under the dataset's directory, so deleting the dataset deletes it.

The cache: :func:`request_reduction` looks the job up by its idempotency key
``rd:<dataset hex>:<reduction sha16>:v<REDUCER_VERSION>`` -- the dataset id is immutable (a cleaning derives a new
dataset), so the key never goes stale, and bumping ``REDUCER_VERSION`` starts a new cache. A failed or cancelled job
is retried once under the same key plus ``:r1`` (decision 7); after that the chart keeps the sample until the
reducer version changes. The job counts against the job time of the organization that owns the dataset (decision 6:
the project's organization, through :func:`~uadas_api.jobs.services.create_job`), and needs only ``read``, so a
viewer opening a chart starts it and is never charged; over quota, the chart keeps the sample.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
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
from uadas_api.sandbox.limits import SandboxLimits
from uadas_api.stages import frames
from uadas_api.storage import keys, lifecycle
from uadas_api.storage.errors import InvalidKeyError
from uadas_api.storage.store import StoredObject, TenantObjectStore, get_store
from uadas_api.web.config import ApiConfig, api_config
from uadas_api.workspaces.models import DatasetRecord, Project
from uadas_core.visualization.render_plan import (
    REDUCER_VERSION,
    GroupReduction,
    apply_reduction,
)

_logger = logging.getLogger(__name__)

FRAME_CONTENT_TYPE = "application/vnd.apache.parquet"
# A reduction with more groups than this is not stored: no chart draws that many, and the sample is honest. The
# default of ``reduce_parquet``; the job reads the operator's ``ApiConfig.reduce_max_groups``. (``_COMPACT_ROWS``
# stays fixed: a larger cap only compacts more often.)
MAX_GROUPS = ApiConfig.reduce_max_groups
MAX_KEYS = 8  # a treemap's path is the longest key list a builder takes
MAX_NAME_CHARS = 1_024
# Retries after a failed or cancelled job (decision 7): one.
RETRIES = 1
_BATCH_ROWS = 65_536
_COMPACT_ROWS = 4 * MAX_GROUPS
_SUM = pc.ScalarAggregateOptions(skip_nulls=True, min_count=1)
_PARAM_FIELDS = frozenset(
    {"dataset_id", "keys", "value", "non_negative", "reducer_version"}
)


class ReductionOutcome(StrEnum):
    """What a reduce job found. A closed set: it is stored on the job and never carries tenant text."""

    REDUCED = "reduced"  # the reduced frame is stored; the chart draws it
    NOT_REDUCIBLE = "not_reducible"  # a column is missing or repeated, or the value's type is not summed exactly
    NEGATIVE_VALUES = (
        "negative_values"  # a treemap's value has a negative: the builder refuses it
    )
    TOO_MANY_GROUPS = "too_many_groups"  # more than MAX_GROUPS groups


@dataclass(frozen=True)
class Reduced:
    """The executor's answer: the outcome and, when ``REDUCED``, the frame (keys and the summed value)."""

    outcome: ReductionOutcome
    frame: pd.DataFrame | None = None


# ------------------------------------------------------------------- the executor


def _group(table: pa.Table, width: int) -> pa.Table:
    """One row per combination of ``c0 .. c<width-1>``, ``c<width>`` summed (nulls kept as a group)."""
    names = [f"c{i}" for i in range(width)]
    value = f"c{width}"
    out = table.group_by(names, use_threads=False).aggregate([(value, "sum", _SUM)])
    return out.select([*names, f"{value}_sum"]).rename_columns([*names, value])


def _merge(partials: list[pa.Table], width: int) -> pa.Table:
    # Each batch may carry its own dictionary for a categorical key: unify before grouping across batches.
    return _group(pa.concat_tables(partials).unify_dictionaries(), width)


def _pandas_metadata(
    schema: pa.Schema, names: Sequence[str]
) -> dict[bytes, bytes] | None:
    """The file's pandas metadata cut to ``names`` and without an index, so dtypes come back as in the full read.

    A stored frame was written by pandas, whose metadata restores dtypes pyarrow alone would not (a nullable
    ``Int64``, a ``string`` column). Its index entry (a range index of the full length) must not apply to the
    reduced rows, and its columns must be only the ones kept.
    """
    raw = (schema.metadata or {}).get(b"pandas")
    if raw is None:
        return None
    try:
        meta = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(meta, dict) or not isinstance(meta.get("columns"), list):
        return None
    wanted = set(names)
    columns = [
        column
        for column in meta["columns"]
        if isinstance(column, dict) and column.get("field_name") in wanted
    ]
    trimmed = {**meta, "columns": columns, "index_columns": []}
    return {b"pandas": json.dumps(trimmed).encode()}


def _without_nan(table: pa.Table, position: int) -> pa.Table:
    """A float value column with NaN made null: pandas' sum skips NaN, pyarrow's would return NaN."""
    column = table.column(position)
    if not pa.types.is_floating(column.type):
        return table
    # pyarrow's stubs differ between environments (as in ``frames.py``), so the ignore may be unused.
    nan = pc.is_nan(column)  # type: ignore[attr-defined, unused-ignore]
    cleaned = pc.if_else(  # type: ignore[attr-defined, unused-ignore]
        nan, pa.scalar(None, column.type), column
    )
    return table.set_column(position, table.field(position).name, cleaned)


def reduce_parquet(
    pf: pq.ParquetFile,
    reduction: GroupReduction,
    *,
    max_groups: int = MAX_GROUPS,
    batch_rows: int = _BATCH_ROWS,
    checkpoint: Callable[[], None] | None = None,
) -> Reduced:
    """Reduce the dataset behind ``pf`` exactly as :func:`apply_reduction` reduces its pandas frame.

    Args:
        pf: A Parquet reader over the stored frame (``frames.parquet_file``). Not closed here.
        reduction: The keys and the summed value (``reduction_for``).
        max_groups: More groups than this is ``TOO_MANY_GROUPS``.
        batch_rows: Rows per streamed batch.
        checkpoint: Called once per batch (the job's cancellation check).
    """
    names = [str(name) for name in pf.schema_arrow.names]
    named = [*reduction.keys, reduction.value]
    if len(set(named)) != len(named) or any(names.count(c) != 1 for c in named):
        return Reduced(ReductionOutcome.NOT_REDUCIBLE)
    schema = pf.schema_arrow
    value_type = schema.field(reduction.value).type
    if not (pa.types.is_integer(value_type) or pa.types.is_floating(value_type)):
        return Reduced(ReductionOutcome.NOT_REDUCIBLE)
    if any(pa.types.is_nested(schema.field(key).type) for key in reduction.keys):
        return Reduced(ReductionOutcome.NOT_REDUCIBLE)

    width = len(reduction.keys)
    renamed = [f"c{i}" for i in range(len(named))]
    partials: list[pa.Table] = []
    held = 0
    try:
        for batch in pf.iter_batches(
            batch_size=batch_rows, columns=named, use_threads=False
        ):
            if checkpoint is not None:
                checkpoint()
            table = _without_nan(
                pa.Table.from_batches([batch]).rename_columns(renamed), width
            )
            if reduction.non_negative:
                low = pc.min(  # type: ignore[attr-defined, unused-ignore]
                    table.column(width)
                ).as_py()
                if low is not None and low < 0:
                    return Reduced(ReductionOutcome.NEGATIVE_VALUES)
            partial = _group(table, width)
            partials.append(partial)
            held += partial.num_rows
            if held > _COMPACT_ROWS:
                merged = _merge(partials, width)
                if merged.num_rows > max_groups:
                    return Reduced(ReductionOutcome.TOO_MANY_GROUPS)
                partials, held = [merged], merged.num_rows
        if partials:
            result = _merge(partials, width)
        else:  # no rows: an empty frame of the right columns
            result = pa.schema(
                [pa.field(r, schema.field(n).type) for r, n in zip(renamed, named)]
            ).empty_table()
    except pa.ArrowNotImplementedError:
        # A key type pyarrow cannot group (a null-typed column, an exotic extension): keep the sample.
        return Reduced(ReductionOutcome.NOT_REDUCIBLE)
    if result.num_rows > max_groups:
        return Reduced(ReductionOutcome.TOO_MANY_GROUPS)

    table = result.rename_columns(named)
    metadata = _pandas_metadata(schema, named)
    frame: pd.DataFrame
    try:
        frame = table.replace_schema_metadata(metadata).to_pandas()
    except (ValueError, TypeError, KeyError, pa.ArrowException):
        frame = table.replace_schema_metadata(None).to_pandas()
    # The groups are already unique: this sorts them and restores categorical dtypes exactly as the reference does.
    return Reduced(ReductionOutcome.REDUCED, apply_reduction(frame, reduction))


# ----------------------------------------------------------------------- the job


def _invalid(what: str) -> ValidationError:
    # Never echoes the value: a column name is tenant text.
    return ValidationError(
        f"invalid reduction parameter: {what}", code="invalid_reduction"
    )


def _name(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NAME_CHARS:
        raise _invalid("column name")
    return value


def _clean(params: Mapping[str, Any]) -> dict[str, Any]:
    """Shape and meaning of ``params`` (no database): raises ``ValidationError`` for anything off."""
    if set(params) != _PARAM_FIELDS:
        raise _invalid("fields")
    try:
        dataset_id = keys.uuid_text(params["dataset_id"], "dataset id")
    except InvalidKeyError:
        raise _invalid("dataset id") from None
    raw_keys = params["keys"]
    if not isinstance(raw_keys, list) or not 0 < len(raw_keys) <= MAX_KEYS:
        raise _invalid("keys")
    group_keys = [_name(key) for key in raw_keys]
    value = _name(params["value"])
    if len({*group_keys, value}) != len(group_keys) + 1:
        raise _invalid("repeated column")
    if not isinstance(params["non_negative"], bool):
        raise _invalid("non_negative")
    version = params["reducer_version"]
    if type(version) is not int or version != REDUCER_VERSION:
        raise _invalid("reducer version")
    return {
        "dataset_id": dataset_id,
        "keys": group_keys,
        "value": value,
        "non_negative": params["non_negative"],
        "reducer_version": version,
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


def params_for(record: DatasetRecord, reduction: GroupReduction) -> dict[str, Any]:
    """The job parameters of ``reduction`` over ``record`` (ids and column names only, never data)."""
    return {
        "dataset_id": str(record.pk),
        "keys": list(reduction.keys),
        "value": reduction.value,
        "non_negative": reduction.non_negative,
        "reducer_version": REDUCER_VERSION,
    }


def _reduction_of(params: Mapping[str, Any]) -> GroupReduction:
    return GroupReduction(
        tuple(params["keys"]), params["value"], non_negative=params["non_negative"]
    )


def _attempt_token(job_id: uuid.UUID, attempt: int) -> str:
    """The object-key token of one attempt: new per attempt, derivable for cleanup."""
    return f"j{attempt:03d}-{job_id.hex}"


def _retire(organization_id: str, store: TenantObjectStore, key: str) -> None:
    from uadas_api.ingest.service import retire_frame

    retire_frame(organization_id, store, key)


def _write(
    store: TenantObjectStore, key: str, frame: pd.DataFrame, limits: SandboxLimits
) -> StoredObject:
    with tempfile.TemporaryDirectory(prefix="uadas-reduce-") as scratch:
        path = Path(scratch) / "reduced.parquet"
        frame.to_parquet(path, index=False)
        with path.open("rb") as handle:
            return store.put(
                key,
                handle,
                content_type=FRAME_CONTENT_TYPE,
                allowed_content_types=(FRAME_CONTENT_TYPE,),
                max_bytes=limits.max_output_bytes,
            )


def run_reduction(ctx: JobContext) -> Completion:
    """The worker body of a ``reduce_chart`` job. See the module docstring."""
    org = keys.organization_id(ctx.organization.pk)
    try:
        params = _clean(ctx.params)
    except ValidationError:
        # Also a job queued before a deploy that bumped REDUCER_VERSION: its key belongs to the old cache.
        raise JobError(JobErrorCode.INVALID_REQUEST) from None
    record = (
        DatasetRecord.objects.for_organization(org)
        .filter(pk=params["dataset_id"], project=ctx.project)
        .first()
    )
    if record is None:
        raise JobError(JobErrorCode.NOT_FOUND)
    store = get_store(org)
    attempt = ctx.job.attempts
    for earlier in range(1, attempt):
        # A previous attempt that died between its upload and its cleanup left an object nobody will read.
        _retire(
            org,
            store,
            keys.dataset_reduction_key(
                org, record.pk, _attempt_token(ctx.job.pk, earlier)
            ),
        )
    ctx.report(10, "Reducing the dataset", force=True)
    try:
        with frames.open_frame(store, record) as handle:
            reduced = reduce_parquet(
                frames.parquet_file(handle),
                _reduction_of(params),
                max_groups=api_config().reduce_max_groups,
                checkpoint=ctx.check_cancelled,
            )
    except (pa.ArrowException, OSError) as error:
        # The class only: a pyarrow message can quote a column name or a value.
        _logger.warning("a reduction failed (%s)", type(error).__name__)
        raise JobError(JobErrorCode.OPERATION_FAILED) from None
    ctx.report(80, "Saving the reduction", force=True)

    result: dict[str, Any] = {
        "outcome": reduced.outcome.value,
        "reducer_version": REDUCER_VERSION,
        "dataset_id": str(record.pk),
        "storage_key": None,
        "sha256": None,
        "rows": None,
    }
    if reduced.frame is None:
        return Completion(result=result)

    key = keys.dataset_reduction_key(
        org, record.pk, _attempt_token(ctx.job.pk, attempt)
    )
    stored = _write(store, key, reduced.frame, SandboxLimits.from_settings())
    try:
        ctx.check_cancelled()
    except BaseException:
        _retire(org, store, key)
        raise
    result.update(storage_key=key, sha256=stored.sha256, rows=len(reduced.frame))
    return Completion(result=result, cleanup=lambda: _retire(org, store, key))


def abandon_reduction(job: Job) -> None:
    """A job ended failed or cancelled for good: queue every key one of its attempts may have written."""
    org = str(job.organization_id)
    try:
        params = _clean(job.params)
    except ValidationError:
        return
    staged = [
        (
            keys.dataset_reduction_key(
                org, params["dataset_id"], _attempt_token(job.pk, attempt)
            ),
            False,
        )
        for attempt in range(1, job.attempts + 1)
    ]
    if staged:
        with transaction.atomic():
            lifecycle.queue_deletions(org, staged, reason="reduce_failed")


HANDLER = JobHandler(
    validate_params=validate_params,
    run=run_reduction,
    capability=Capability.READ,
    on_abandon=abandon_reduction,
)


# ---------------------------------------------------------------------- the cache


class CacheState(StrEnum):
    """Where the reduction of one chart stands, for the render."""

    READY = "ready"  # the reduced frame is stored: draw it
    PENDING = "pending"  # the job is queued or running: draw the labelled sample meanwhile (decision 8)
    UNAVAILABLE = "unavailable"  # draw the labelled sample, for the closed ``reason``


class UnavailableReason(StrEnum):
    """Why a chart keeps the sample. Closed, so a render can state it without tenant text."""

    OVER_QUOTA = "over_quota"
    FORBIDDEN = "forbidden"
    FAILED = "failed"  # the job and its one retry failed or were cancelled
    NOT_REDUCIBLE = "not_reducible"
    NEGATIVE_VALUES = "negative_values"
    TOO_MANY_GROUPS = "too_many_groups"


@dataclass(frozen=True)
class CachedReduction:
    """The cache's answer: the state, the job behind it (if any) and, when unavailable, why."""

    state: CacheState
    job: Job | None = None
    reason: UnavailableReason | None = None


def cache_key(dataset_id: Any, reduction: GroupReduction, retry: int = 0) -> str:
    """The idempotency key of a reduction: ``rd:<dataset hex>:<sha16>:v<version>`` (``:r<n>`` for a retry).

    The digest covers the reduction, not the chart: a bar and a pie over the same keys and value share one
    reduced frame. At most 58 characters, inside the key column's 64.
    """
    canonical = json.dumps(
        {
            "keys": list(reduction.keys),
            "value": reduction.value,
            "non_negative": reduction.non_negative,
        },
        sort_keys=True,
        ensure_ascii=True,
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
    dataset = uuid.UUID(keys.uuid_text(dataset_id, "dataset id")).hex
    key = f"rd:{dataset}:{digest}:v{REDUCER_VERSION}"
    return f"{key}:r{retry}" if retry else key


def _state_of(job: Job) -> CachedReduction:
    if job.status != JobStatus.SUCCEEDED:
        return CachedReduction(CacheState.PENDING, job)
    outcome = job.result.get("outcome") if isinstance(job.result, dict) else None
    if outcome == ReductionOutcome.REDUCED.value:
        return CachedReduction(CacheState.READY, job)
    try:
        reason = UnavailableReason(str(outcome))
    except ValueError:  # a result this version did not write: say only that it failed
        reason = UnavailableReason.FAILED
    return CachedReduction(CacheState.UNAVAILABLE, job, reason)


def request_reduction(
    *,
    project: Project,
    actor: User,
    record: DatasetRecord,
    reduction: GroupReduction,
) -> CachedReduction:
    """The cached reduction of ``record`` for ``reduction``, starting its job (or the one retry) if needed.

    Never raises for an expected refusal: over quota, a member who may not start jobs, a failed job and its
    failed retry all come back as ``UNAVAILABLE`` with the reason, and the render keeps the labelled sample.
    """
    scope = Job.objects.for_organization(project.organization_id).filter(
        kind=JobKind.REDUCE_CHART
    )
    job: Job | None = None
    for retry in range(RETRIES + 1):
        key = cache_key(record.pk, reduction, retry)
        job = scope.filter(idempotency_key=key).first()
        if job is None:
            try:
                job = services.create_job(
                    project=project,
                    actor=actor,
                    kind=JobKind.REDUCE_CHART.value,
                    params=params_for(record, reduction),
                    idempotency_key=key,
                ).job
            except QuotaExceededError:
                return CachedReduction(
                    CacheState.UNAVAILABLE, None, UnavailableReason.OVER_QUOTA
                )
            except JobPermissionError:
                return CachedReduction(
                    CacheState.UNAVAILABLE, None, UnavailableReason.FORBIDDEN
                )
            except (IdempotencyConflictError, ValidationError):
                # A digest collision or a column name past the limits: no cache for this chart.
                return CachedReduction(
                    CacheState.UNAVAILABLE, None, UnavailableReason.FAILED
                )
        if job.status in (JobStatus.FAILED, JobStatus.CANCELLED):
            continue
        return _state_of(job)
    return CachedReduction(CacheState.UNAVAILABLE, job, UnavailableReason.FAILED)


def load_reduced(job: Job) -> pd.DataFrame:
    """The reduced frame a ``READY`` job stored (key re-validated, SHA-256 verified).

    Raises ``ValueError`` for a job that is not a succeeded reduction with a frame, and the store's
    ``StorageError`` subclasses (a missing object included) for the caller to fall back to the sample.
    """
    result = job.result if isinstance(job.result, dict) else {}
    key, sha = result.get("storage_key"), result.get("sha256")
    if (
        job.kind != JobKind.REDUCE_CHART
        or job.status != JobStatus.SUCCEEDED
        or not isinstance(key, str)
    ):
        raise ValueError("not a stored reduction")
    store = get_store(job.organization_id)
    with store.open(
        key, expected_sha256=sha if isinstance(sha, str) else None
    ) as handle:
        return pq.read_table(handle).to_pandas()
