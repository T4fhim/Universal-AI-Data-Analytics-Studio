from __future__ import annotations

import io
import logging
import random
import secrets
import time
from datetime import date, timedelta
from typing import Any

import requests
from locust import HttpUser, between, events, task
from locust.env import Environment

LARGE_ROWS = 1_000_000
SMALL_ROWS = 2_000
REGIONS = ("north", "south", "east", "west", "central")
PRODUCTS = tuple(f"p{i:02d}" for i in range(12))
BUDGETS_MS = {
    ("POST", "select [1M]"): 200.0,
    ("POST", "render reduced bar [1M]"): 1000.0,
}
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
WAIT_SECONDS = 900.0
STATE: dict[str, Any] = {}


def frame_csv(rows: int) -> bytes:
    rng = random.Random(7)
    days = [(date(2024, 1, 1) + timedelta(days=d)).isoformat() for d in range(730)]
    out = io.StringIO()
    out.write("day,region,product,units,revenue\n")
    for i in range(rows):
        out.write(
            f"{days[i % 730]},{REGIONS[i % 5]},{PRODUCTS[rng.randrange(12)]},"
            f"{rng.randrange(1, 50)},{rng.uniform(5, 500):.2f}\n"
        )
    return out.getvalue().encode()


class SetupError(RuntimeError):
    pass


class Setup:
    def __init__(self, host: str) -> None:
        self.host = host.rstrip("/")
        self.session = requests.Session()

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Accept": "application/json"}
        if method != "GET":
            headers["X-CSRFToken"] = self.session.cookies.get("csrftoken", "")
        response = self.session.request(
            method, self.host + path, headers=headers, timeout=300, **kwargs
        )
        if response.status_code >= 400:
            raise SetupError(f"{method} {path}: {response.status_code}")
        return response.json() if response.content else None

    def until(self, what: str, probe: Any) -> Any:
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            found = probe()
            if found is not None:
                return found
            time.sleep(0.5)
        raise SetupError(f"{what}: not done after {WAIT_SECONDS:.0f}s")

    def job(self, base: str, job_id: str) -> dict[str, Any]:
        def probe() -> dict[str, Any] | None:
            job: dict[str, Any] = self.call("GET", f"{base}/jobs/{job_id}")
            return job if job["status"] in TERMINAL else None

        job = self.until(f"job {job_id}", probe)
        if job["status"] != "succeeded":
            raise SetupError(
                f"job {job_id} ended {job['status']} ({job['error_code']})"
            )
        return job


def report(environment: Environment, name: str, started: float) -> None:
    STATE.setdefault("jobs", {})[name] = time.monotonic() - started


def prepare(environment: Environment) -> None:
    setup = Setup(environment.host or "http://localhost:8000")
    setup.call("GET", "/api/auth/browser/v1/config")
    setup.call(
        "POST",
        "/api/auth/browser/v1/auth/signup",
        json={
            "email": f"load-{secrets.token_hex(6)}@example.com",
            "password": secrets.token_urlsafe(18),
        },
    )
    me = setup.call("GET", "/api/me")
    org = next(m for m in me["memberships"] if m["role"] == "owner")["organization"][
        "id"
    ]
    project = setup.call(
        "POST", f"/api/organizations/{org}/projects", json={"name": "load test"}
    )
    base = f"/api/organizations/{org}/projects/{project['id']}"

    datasets: dict[str, str] = {}
    for label, rows in (("small", SMALL_ROWS), ("1M", LARGE_ROWS)):
        payload = frame_csv(rows)
        started = time.monotonic()
        accepted = setup.call(
            "POST",
            f"{base}/datasets/upload",
            files={"file": (f"sales-{label}.csv", payload, "text/csv")},
        )
        setup.job(base, accepted["job_id"])
        report(environment, f"upload + ingest [{label}]", started)
        datasets[label] = accepted["dataset_id"]
        started = time.monotonic()
        url = f"{base}/datasets/{accepted['dataset_id']}/recommendations"

        def ready(url: str = url, label: str = label) -> dict[str, Any] | None:
            answer: dict[str, Any] = setup.call("GET", url)
            if answer["state"] in ("unavailable", "missing", "disabled"):
                raise SetupError(f"suggestions for {label}: {answer['state']}")
            return answer if answer["state"] == "ready" else None

        setup.until(f"suggestions [{label}]", ready)
        report(environment, f"recommend_charts job [{label}]", started)

    charts: dict[str, str] = {}
    for label, dataset in datasets.items():
        chart = setup.call(
            "POST",
            f"{base}/charts",
            json={
                "chart_type": "bar",
                "title": f"revenue by region {label}",
                "dataset_id": dataset,
                "spec": {"category_column": "region", "value_column": "revenue"},
            },
        )
        charts[label] = chart["id"]

    started = time.monotonic()
    render_path = f"{base}/charts/{charts['1M']}/render"

    def reduced() -> dict[str, Any] | None:
        drawn: dict[str, Any] = setup.call("POST", render_path)
        if drawn["reduction"] == "unavailable":
            raise SetupError(f"reduction unavailable ({drawn['reduction_reason']})")
        return drawn if drawn["reduction"] == "ready" else None

    setup.until("reduction [1M]", reduced)
    report(environment, "reduce_chart job [1M]", started)

    STATE.update(
        base=base,
        datasets=datasets,
        charts=charts,
        cookies=setup.session.cookies.get_dict(),
    )


@events.init.add_listener
def on_init(environment: Environment, **_: Any) -> None:
    try:
        prepare(environment)
    except (
        SetupError,
        requests.RequestException,
        LookupError,
        StopIteration,
        TypeError,
        ValueError,
        AttributeError,
    ) as error:
        logging.error("load test setup failed: %s", error)
        STATE["error"] = str(error)


@events.quitting.add_listener
def on_quitting(environment: Environment, **_: Any) -> None:
    if "error" in STATE:
        environment.process_exit_code = 1
        return
    for name, seconds in STATE.get("jobs", {}).items():
        logging.info("setup %s: %.1f s", name, seconds)
    failed = False
    if environment.stats.total.fail_ratio > 0:
        logging.error(
            "failed requests: %.2f%%", environment.stats.total.fail_ratio * 100
        )
        failed = True
    for (method, name), budget in BUDGETS_MS.items():
        entry = environment.stats.get(name, method)
        p95 = entry.get_response_time_percentile(0.95) or 0
        verdict = "ok" if entry.num_requests and p95 <= budget else "OVER"
        logging.info(
            "%s %s: p95 %.0f ms, budget %.0f ms, %d requests: %s",
            method,
            name,
            p95,
            budget,
            entry.num_requests,
            verdict,
        )
        failed = failed or verdict != "ok"
    environment.process_exit_code = 1 if failed else 0


class Analyst(HttpUser):
    wait_time = between(0.5, 1.5)

    def on_start(self) -> None:
        if "base" not in STATE:
            self.environment.runner.quit()
            return
        self.client.cookies.update(STATE["cookies"])
        self.headers = {"X-CSRFToken": STATE["cookies"].get("csrftoken", "")}
        self.large = (
            f"{STATE['base']}/datasets/{STATE['datasets']['1M']}/recommendations"
        )

    @task(3)
    def suggestions(self) -> None:
        with self.client.get(
            self.large, name="suggestions [1M]", catch_response=True
        ) as response:
            if response.status_code != 200 or response.json()["state"] != "ready":
                response.failure(f"status {response.status_code}")

    @task(3)
    def select(self) -> None:
        with self.client.post(
            f"{self.large}/select",
            json={"columns": [random.choice(("revenue", "region", "day"))], "limit": 8},
            headers=self.headers,
            name="select [1M]",
            catch_response=True,
        ) as response:
            if response.status_code != 200 or not response.json():
                response.failure(f"status {response.status_code}")

    @task(2)
    def render_small(self) -> None:
        with self.client.post(
            f"{STATE['base']}/charts/{STATE['charts']['small']}/render",
            headers=self.headers,
            name="render bar [small]",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"status {response.status_code}")

    @task(2)
    def render_large(self) -> None:
        with self.client.post(
            f"{STATE['base']}/charts/{STATE['charts']['1M']}/render",
            headers=self.headers,
            name="render reduced bar [1M]",
            catch_response=True,
        ) as response:
            body = response.json() if response.status_code == 200 else {}
            if (
                body.get("reduction") != "ready"
                or body.get("rows_used") != LARGE_ROWS
                or body.get("rows_total") != LARGE_ROWS
            ):
                response.failure(
                    f"status {response.status_code}, not the full reduction"
                )
