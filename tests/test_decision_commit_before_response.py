"""A Decision endpoint that writes answers 200 only after its transaction committed.

Each endpoint gets its service from a provider that commits when the request
is done. FastAPI runs the end of a request-scoped dependency after the
response has been sent, so a commit that fails there (a deferred constraint,
a serialization failure) reaches a client that already has its 200, and the
rows the response described are rolled back. Run creation was moved to a
function-scoped dependency for this reason (upstream PR #394). These tests
hold every write endpoint to the same rule.
"""
from __future__ import annotations

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from psycopg import errors

from app.config import load_settings
from app.decision import router as decision_router
from app.main import create_app
from tests.config_env import required_env_values
from tests.test_decision_ad_experiment_evaluation_api import FakeEvaluationService
from tests.test_decision_promotion_run_evaluation_api import (
    FakePromotionRunEvaluationService,
)
from tests.test_decision_segment_assignment_api import FakeAssignmentService

# (endpoint, the service class the provider builds, a stand-in for its result)
ENDPOINTS = {
    "assignment-build": (
        "/decision/v1/promotion-runs/prun_1/segment-assignments/build",
        "SegmentAssignmentService",
        FakeAssignmentService,
        "build_assignments",
    ),
    "promotion-run-evaluate": (
        "/decision/v1/promotion-runs/prun_1/evaluate",
        "PromotionRunEvaluationService",
        FakePromotionRunEvaluationService,
        "evaluate",
    ),
    "ad-experiment-evaluate": (
        "/decision/v1/ad-experiments/adexp_1/evaluate",
        "AdExperimentEvaluationService",
        FakeEvaluationService,
        "evaluate",
    ),
}

# Every provider that hands an endpoint a service inside a transaction.
TRANSACTION_PROVIDERS = (
    decision_router.get_promotion_run_service,
    decision_router.get_segment_assignment_service,
    decision_router.get_ad_experiment_evaluation_service,
    decision_router.get_promotion_run_evaluation_service,
    decision_router.get_next_loop_service,
)


class Cursor:
    def __init__(self, connection: "Connection") -> None:
        self._connection = connection

    def __enter__(self) -> "Cursor":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def execute(self, query: str, params: object = None) -> None:
        self._connection.statements += 1

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list:
        return []


class Connection:
    def __init__(self, *, commit_error: Exception | None = None) -> None:
        self._commit_error = commit_error
        self.statements = 0
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0

    def cursor(self, **_: object) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self.commits += 1
        if self._commit_error is not None:
            raise self._commit_error

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closes += 1


class ClickHouse:
    def close(self) -> None:
        return None


def _settings():
    values = required_env_values()
    values.update(LOOPAD_ENV="test", LOOPAD_SERVICE_ID="decision-api", PORT="8080", LOOPAD_AURORA_PORT="15432")
    return load_settings(values)


def _app_with(monkeypatch: pytest.MonkeyPatch, name: str, connection: Connection):
    """The real endpoint and provider, around a service that makes one query and succeeds."""
    url, service_class, fake_class, method = ENDPOINTS[name]

    class Service(fake_class):
        def __init__(self, **repositories: object) -> None:
            super().__init__()
            self._runs = repositories["promotion_run_repository"]

    def call(self, **kwargs):
        # Touch the database the way a real service does, so the request has
        # an open transaction to commit.
        self._runs.get_by_id("prun_1")
        return getattr(fake_class, method)(self, **kwargs)

    setattr(Service, method, call)
    monkeypatch.setattr(decision_router, service_class, Service)
    monkeypatch.setattr(decision_router, "create_postgres_connection", lambda _settings: connection)
    monkeypatch.setattr(decision_router, "create_clickhouse_client", lambda _settings: ClickHouse())
    return create_app(settings=_settings()), url


@pytest.mark.parametrize("name", ENDPOINTS)
def test_the_transaction_is_committed_before_the_success_response_starts(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    connection = Connection()
    app, url = _app_with(monkeypatch, name, connection)
    at_response_start: list[tuple[int, int, int]] = []

    async def observe(scope, receive, send):
        async def record(message):
            if message["type"] == "http.response.start":
                at_response_start.append((message["status"], connection.commits, connection.closes))
            await send(message)

        await app(scope, receive, record)

    with TestClient(observe) as client:
        response = client.post(url, json={})

    assert response.status_code == 200
    assert connection.statements == 1
    # Committed, and the connection given back, before the first byte of the response.
    assert at_response_start == [(200, 1, 1)]
    assert connection.rollbacks == 0


@pytest.mark.parametrize("name", ENDPOINTS)
@pytest.mark.parametrize(
    "commit_error",
    [
        errors.CheckViolation("synthetic deferred constraint failure"),
        errors.SerializationFailure("synthetic commit serialization failure"),
    ],
    ids=["deferred-constraint", "serialization-failure"],
)
def test_a_commit_that_fails_is_not_answered_with_success(
    monkeypatch: pytest.MonkeyPatch, name: str, commit_error: Exception
) -> None:
    connection = Connection(commit_error=commit_error)
    app, url = _app_with(monkeypatch, name, connection)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(url, json={})

    assert response.status_code == 500
    assert (connection.commits, connection.rollbacks, connection.closes) == (1, 1, 1)


def test_every_endpoint_that_gets_a_transaction_commits_before_it_responds() -> None:
    """A new write endpoint that leaves the scope out fails here, not in production."""
    routers = (
        decision_router.router,
        decision_router.promotion_run_router,
        decision_router.ad_experiment_router,
    )
    scopes = {}
    for route in (route for router in routers for route in router.routes):
        if not isinstance(route, APIRoute):
            continue
        for dependency in route.dependant.dependencies:
            if dependency.call in TRANSACTION_PROVIDERS:
                scopes[f"{sorted(route.methods)[0]} {route.path}"] = dependency.scope

    assert len(scopes) == 5, scopes
    assert set(scopes.values()) == {"function"}, scopes
