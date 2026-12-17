# File: apps/api/tests/test_web_recommendations.py
"""The suggestion routes (chart intelligence CI.5c): read, start, select, accept -- and the shelf's live update.

Each refusal has its positive twin on the same fixtures. The cross-tenant walk over these routes is
``test_web_idor.py`` (it discovers them from the schema); this file proves the states a client sees (``missing``,
``pending`` with a job to follow, ``ready``, ``unavailable``), that a GET never starts work, that a selection is
answered from the stored fingerprint, that accepting goes through gate 3 with a fixed sentence, and -- over real
ASGI -- that the job id a ``pending`` answer names streams to ``succeeded`` on the existing job-event route.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import pytest
from asgi_support import Conn, sse_events
from django.db import connections
from web_support import World, error_code, make_world

from uadas_api import core_bridge
from uadas_api.jobs import services
from uadas_api.jobs.choices import JobKind
from uadas_api.jobs.errors import JobError, JobErrorCode
from uadas_api.jobs.execution import execute_job
from uadas_api.jobs.models import Job
from uadas_api.jobs.registry import JobHandler, override_handler
from uadas_api.stages import recommend
from uadas_api.workspaces.models import ChartSpec, RecommendationSet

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
    core_bridge.get_process_context()
    return make_world(FRAME)


def _url(world: World, tail: str = "") -> str:
    return f"{world.base()}/datasets/{world.dataset.pk}/recommendations{tail}"


def _ready(world: World) -> dict[str, Any]:
    started = world.api("viewer").post(_url(world))
    execute_job(started.json()["job_id"])
    answer: dict[str, Any] = world.api("viewer").get(_url(world)).json()
    assert answer["state"] == "ready"
    return answer


@pytest.mark.django_db
def test_a_get_reports_missing_and_starts_nothing_then_a_viewer_starts_it(
    world: World,
) -> None:
    missing = world.api("viewer").get(_url(world))
    assert missing.status_code == 200
    assert missing.json() == {
        "state": "missing",
        "suggestions": [],
        "job_id": None,
        "fingerprint_hash": None,
        "partial": False,
    }
    assert not Job.objects.filter(kind=JobKind.RECOMMEND_CHARTS).exists()

    started = world.api("viewer").post(_url(world)).json()
    assert started["state"] == "pending" and started["job_id"]
    assert world.api("viewer").get(_url(world)).json()["job_id"] == started["job_id"]
    assert world.api("viewer").post(_url(world)).json()["job_id"] == started["job_id"]

    execute_job(started["job_id"])
    ready = world.api("viewer").get(_url(world)).json()
    assert ready["state"] == "ready" and ready["suggestions"]
    assert {"chart_type", "params", "reason", "score", "terms"} <= set(
        ready["suggestions"][0]
    )
    assert ready["fingerprint_hash"] and ready["partial"] is False


@pytest.mark.django_db
def test_turned_off_nothing_is_queued_or_served(world: World, settings: Any) -> None:
    _ready(world)
    settings.UADAS_API = {"chart_suggestions": False}
    queued = Job.objects.filter(kind=JobKind.RECOMMEND_CHARTS).count()
    for answer in (
        world.api("viewer").get(_url(world)),
        world.api("viewer").post(_url(world)),
    ):
        assert answer.status_code == 200
        assert (
            answer.json()["state"] == "disabled" and answer.json()["suggestions"] == []
        )
    selected = world.api("viewer").post(_url(world, "/select"), {"columns": ["cost"]})
    assert selected.status_code == 409
    accepted = world.api("editor").post(
        _url(world, "/accept"), {"chart_type": "line", "spec": {}}
    )
    assert accepted.status_code == 409
    assert not ChartSpec.objects.exists()
    assert (
        recommend.request_recommendations(
            project=world.project, actor=world.editor.user, record=world.dataset
        )
        is None
    )
    assert Job.objects.filter(kind=JobKind.RECOMMEND_CHARTS).count() == queued


@pytest.mark.django_db
def test_a_job_queued_before_turning_off_writes_no_set(
    world: World, settings: Any
) -> None:
    job_id = world.api("viewer").post(_url(world)).json()["job_id"]
    settings.UADAS_API = {"chart_suggestions": False}
    execute_job(job_id)
    assert Job.objects.get(pk=job_id).status == "failed"
    assert not RecommendationSet.objects.exists()


@pytest.mark.django_db
def test_a_set_that_cannot_be_made_is_unavailable(world: World) -> None:
    def fail(ctx: Any) -> Any:
        raise JobError(JobErrorCode.OPERATION_FAILED)

    failing = JobHandler(
        validate_params=recommend.validate_params,
        run=fail,
        capability=recommend.HANDLER.capability,
    )
    with override_handler(JobKind.RECOMMEND_CHARTS.value, failing):
        execute_job(world.api("viewer").post(_url(world)).json()["job_id"])
        retry = world.api("viewer").post(_url(world)).json()  # the one retry
        assert retry["state"] == "pending"
        execute_job(retry["job_id"])
        assert world.api("viewer").post(_url(world)).json()["state"] == "unavailable"
    assert world.api("viewer").get(_url(world)).json()["state"] == "unavailable"


@pytest.mark.django_db
def test_a_selection_is_ranked_from_the_stored_fingerprint(world: World) -> None:
    early = world.api("viewer").post(_url(world, "/select"), {"columns": ["cost"]})
    assert early.status_code == 409 and error_code(early) == "conflict"
    _ready(world)
    chosen = world.api("viewer").post(
        _url(world, "/select"), {"columns": ["cost"], "limit": 5}
    )
    assert chosen.status_code == 200
    body = chosen.json()
    assert 0 < len(body) <= 5 and all("cost" in s["columns"] for s in body)
    nothing = world.api("viewer").post(_url(world, "/select"), {"columns": ["nope"]})
    assert nothing.status_code == 200 and nothing.json() == []
    too_many = world.api("viewer").post(
        _url(world, "/select"), {"columns": ["cost"], "limit": 21}
    )
    assert too_many.status_code == 422


@pytest.mark.django_db
def test_accepting_goes_through_gate_3_and_saves_the_builders_parameters(
    world: World,
) -> None:
    suggestion = _ready(world)["suggestions"][0]
    body = {"chart_type": suggestion["chart_type"], "spec": suggestion["params"]}
    assert world.api("viewer").post(_url(world, "/accept"), body).status_code == 403
    saved = world.api("editor").post(_url(world, "/accept"), {**body, "title": "Top"})
    assert saved.status_code == 201
    chart = ChartSpec.objects.get(pk=saved.json()["id"])
    assert (chart.dataset_id, chart.spec, chart.title) == (
        world.dataset.pk,
        suggestion["params"],
        "Top",
    )

    wrong = world.api("editor").post(
        _url(world, "/accept"),
        {"chart_type": "line", "spec": {"x_column": "month", "y_column": "region"}},
    )
    assert wrong.status_code == 422
    assert (
        wrong.json()["error"]["message"]
        == "A column is the wrong kind for its place in this chart."
    )
    unknown = world.api("editor").post(
        _url(world, "/accept"), {"chart_type": "bar", "spec": {"nope": "region"}}
    )
    assert unknown.status_code == 422  # gate 2, before the dataset is consulted
    assert ChartSpec.objects.count() == 1


@pytest.mark.django_db
def test_a_stored_fingerprint_this_version_cannot_read_is_a_conflict_not_an_error(
    world: World,
) -> None:
    _ready(world)
    RecommendationSet.objects.update(fingerprint={"version": "tampered"})
    for tail, body in (
        ("/select", {"columns": ["cost"]}),
        ("/accept", {"chart_type": "histogram", "spec": {"column": "cost"}}),
    ):
        who = "editor" if tail == "/accept" else "viewer"
        answer = world.api(who).post(_url(world, tail), body)
        assert answer.status_code == 409 and error_code(answer) == "conflict", tail


@pytest.mark.django_db
def test_a_start_that_lost_a_race_still_names_the_job(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.api("viewer").post(_url(world)).json()
    # The second request's creation is refused (as a concurrent key clash is): it still gets the job.
    monkeypatch.setattr(recommend, "request_recommendations", lambda **kw: None)
    second = world.api("viewer").post(_url(world)).json()
    assert second["state"] == "pending" and second["job_id"] == first["job_id"]


# ------------------------------------------------------------------------ the shelf's live update


@pytest.mark.django_db(transaction=True)
def test_the_pending_job_streams_to_succeeded_and_the_set_is_then_ready(
    settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.UADAS_API = {
        "sse_poll_seconds": 0.03,
        "sse_poll_max_seconds": 0.05,
        "sse_heartbeat_seconds": 5.0,
        "sse_max_seconds": 20.0,
    }
    core_bridge.get_process_context()
    world = make_world(FRAME)
    viewer = world.api("viewer")  # signing in writes: before the loop starts
    # Tests run Celery eagerly, so the commit would run the job before the stream opens: hold it, as a busy
    # worker would, and run it while the stream watches.
    monkeypatch.setattr(services, "_send_after_commit", lambda job_id: None)
    job_id = viewer.post(_url(world)).json()["job_id"]

    def work() -> None:
        try:
            execute_job(job_id)
        finally:
            connections.close_all()

    async def scenario() -> None:
        conn = await Conn.open(
            "GET", f"{world.base()}/jobs/{job_id}/events", api=viewer
        )
        assert conn.status == 200
        first = sse_events(await conn.until(b"event: job"))[0]
        assert first["data"]["status"] == "queued"
        await asyncio.to_thread(work)
        done = sse_events(await conn.until(b"succeeded"))[-1]
        assert done["data"]["status"] == "succeeded"
        assert set(done["data"]) <= {
            "job_id",
            "status",
            "progress",
            "message",
            "error_code",
        }  # closed fields: no suggestion, no column name
        await conn.wait_done()

    asyncio.run(asyncio.wait_for(scenario(), 60))
    assert viewer.get(_url(world)).json()["state"] == "ready"
