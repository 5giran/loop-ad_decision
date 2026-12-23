"""Decision endpoints must not hold the event loop while their service runs.

The API runs as one uvicorn process with one event loop. A service call is
blocking work (PostgreSQL, ClickHouse, pure-Python matching) and can take
seconds to minutes for a large audience. If an endpoint runs it directly on
the event loop, nothing else is served meanwhile, including /health, which
the load balancer uses to decide whether to keep the task.
"""
from __future__ import annotations

import threading

import anyio
import anyio.to_thread
import httpx
import pytest

from app.config import load_settings
from app.decision.assignment_service import SegmentAssignmentRunNotFoundError
from app.decision.evaluation_service import (
    AdExperimentEvaluationNotFoundError,
    PromotionRunEvaluationNotFoundError,
)
from app.decision.next_loop_service import NextLoopNotFoundError
from app.decision.router import (
    get_ad_experiment_evaluation_service,
    get_next_loop_service,
    get_promotion_run_evaluation_service,
    get_promotion_run_service,
    get_segment_assignment_service,
)
from app.decision.service import PromotionNotFoundError
from app.main import create_app
from tests.config_env import required_env_values

# How long the stand-in service waits to be released before giving up. Only a
# failing run takes this long; a passing run is released within milliseconds.
BLOCK_LIMIT_SECONDS = 2.0


class BlockingService:
    """A service whose call blocks its thread, like a long database operation."""

    def __init__(self, error: Exception) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_while_blocked: bool | None = None
        self._error = error

    def _call(self, **_: object):
        self.entered.set()
        self.released_while_blocked = self.release.wait(timeout=BLOCK_LIMIT_SECONDS)
        raise self._error

    create_run = build_assignments = evaluate = create_next_loop = _call


CASES = [
    pytest.param(
        get_promotion_run_service,
        "/decision/v1/promotions/promotion-1/runs",
        PromotionNotFoundError("promotion not found: promotion-1"),
        id="create_promotion_run",
    ),
    pytest.param(
        get_segment_assignment_service,
        "/decision/v1/promotion-runs/run-1/segment-assignments/build",
        SegmentAssignmentRunNotFoundError("promotion run not found: run-1"),
        id="build_segment_assignments",
    ),
    pytest.param(
        get_promotion_run_evaluation_service,
        "/decision/v1/promotion-runs/run-1/evaluate",
        PromotionRunEvaluationNotFoundError("promotion run not found: run-1"),
        id="evaluate_promotion_run",
    ),
    pytest.param(
        get_next_loop_service,
        "/decision/v1/promotion-runs/run-1/next-loop",
        NextLoopNotFoundError("promotion run not found: run-1"),
        id="create_next_loop",
    ),
    pytest.param(
        get_ad_experiment_evaluation_service,
        "/decision/v1/ad-experiments/experiment-1/evaluate",
        AdExperimentEvaluationNotFoundError("ad experiment not found: experiment-1"),
        id="evaluate_ad_experiment",
    ),
]


def _app():
    values = required_env_values()
    values.update(
        LOOPAD_ENV="test", LOOPAD_SERVICE_ID="decision-api", PORT="8080", LOOPAD_AURORA_PORT="15432"
    )
    return create_app(settings=load_settings(values))


async def _call_health_during(app, service: BlockingService, path: str) -> dict[str, httpx.Response]:
    responses: dict[str, httpx.Response] = {}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://decision.test") as client:

        async def slow_request() -> None:
            responses["slow"] = await client.post(path, json={})

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(slow_request)
            # On a blocked event loop this loop cannot run until the service gives up.
            while not service.entered.is_set():
                await anyio.sleep(0.005)
            responses["health"] = await client.get("/health")
            service.release.set()
    return responses


def test_health_is_served_while_every_worker_thread_is_busy():
    # /health must not need a worker thread. When every thread is taken by a
    # slow service call, a health check that queues for one waits as long as
    # those calls do, and the load balancer sees a service that is down.
    service = BlockingService(PromotionNotFoundError("promotion not found: promotion-1"))
    app = _app()
    app.dependency_overrides[get_promotion_run_service] = lambda: service

    async def scenario() -> dict[str, httpx.Response]:
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1
        return await _call_health_during(app, service, "/decision/v1/promotions/promotion-1/runs")

    responses = anyio.run(scenario)

    assert responses["health"].status_code == 200
    assert service.released_while_blocked is True


@pytest.mark.parametrize(("dependency", "path", "error"), CASES)
def test_health_is_served_while_the_service_call_is_running(dependency, path, error):
    service = BlockingService(error)
    app = _app()
    app.dependency_overrides[dependency] = lambda: service

    responses = anyio.run(_call_health_during, app, service, path)

    assert responses["health"].status_code == 200
    # True only if /health returned, and released the service, before the service gave up.
    assert service.released_while_blocked is True
    # The service's own error still reaches the endpoint's error mapping.
    assert responses["slow"].status_code == 404
    assert str(error) in responses["slow"].text
