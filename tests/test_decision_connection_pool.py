"""The Decision endpoints' PostgreSQL connection pool: its size, lifecycle and exhaustion."""
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout

import app.main as main
from app.config import DECISION_POSTGRES_POOL_SIZE, SettingsError, load_settings
from app.db import DECISION_POSTGRES_POOL_TIMEOUT_SECONDS, create_decision_connection_pool
from tests.config_env import required_env_values


def _env(**overrides: str) -> dict[str, str]:
    values = required_env_values()
    values.update(LOOPAD_ENV="test", LOOPAD_SERVICE_ID="decision-api", PORT="8080", LOOPAD_AURORA_PORT="15432")
    values.update(overrides)
    return values


# --- settings ----------------------------------------------------------------


def test_the_default_pool_size_is_the_one_the_connection_pool_experiment_chose():
    # performance-tests/decision-api/evidence/experiments/connection-pool-v1:
    # five connections met every criterion and were the fastest of 5, 10 and 20.
    assert DECISION_POSTGRES_POOL_SIZE == 5
    assert load_settings(_env()).decision_postgres_pool_size == 5


def test_the_pool_size_can_be_set_from_the_environment():
    assert load_settings(_env(LOOPAD_DECISION_POSTGRES_POOL_SIZE="7")).decision_postgres_pool_size == 7


def test_a_pool_size_of_zero_turns_the_pool_off():
    assert load_settings(_env(LOOPAD_DECISION_POSTGRES_POOL_SIZE="0")).decision_postgres_pool_size == 0


@pytest.mark.parametrize("value", ["-1", "ten", "1.5"])
def test_an_invalid_pool_size_is_rejected(value: str):
    with pytest.raises(SettingsError, match="LOOPAD_DECISION_POSTGRES_POOL_SIZE"):
        load_settings(_env(LOOPAD_DECISION_POSTGRES_POOL_SIZE=value))


# --- building the pool -------------------------------------------------------


def test_the_pool_connects_like_a_single_connection_and_is_bounded_by_the_setting(monkeypatch: Any):
    built: list[dict[str, object]] = []

    class RecordingPool:
        check_connection = staticmethod(lambda connection: None)

        def __init__(self, **options: object) -> None:
            built.append(options)

    monkeypatch.setattr("app.db.ConnectionPool", RecordingPool)
    settings = load_settings(_env(LOOPAD_DECISION_POSTGRES_POOL_SIZE="7"))

    pool = create_decision_connection_pool(settings)

    assert isinstance(pool, RecordingPool)
    assert built == [
        {
            "kwargs": {
                "host": settings.aurora_host,
                "port": settings.aurora_port,
                "dbname": settings.aurora_database,
                "user": settings.aurora_username,
                "password": settings.aurora_password,
                "autocommit": False,
                # Lets pg_stat_activity tell the pool's sessions from any other.
                "application_name": "loopad-decision-pool",
            },
            "min_size": 7,
            "max_size": 7,
            "timeout": DECISION_POSTGRES_POOL_TIMEOUT_SECONDS,
            "check": RecordingPool.check_connection,
            "name": "decision",
            # Opened by the application's lifespan, not as a side effect of building it.
            "open": False,
        }
    ]


# --- lifecycle ---------------------------------------------------------------


class FakePool:
    def __init__(self) -> None:
        self.events: list[str] = []

    def open(self) -> None:
        self.events.append("open")

    def close(self) -> None:
        self.events.append("close")


class FakeCoordinator:
    def __init__(self, **_: object) -> None:
        pass

    def start(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


@pytest.fixture
def pools(monkeypatch: Any) -> list[FakePool]:
    created: list[FakePool] = []

    def create(_settings) -> FakePool:
        created.append(FakePool())
        return created[-1]

    monkeypatch.setattr(main, "create_decision_connection_pool", create)
    monkeypatch.setattr(main, "GenerationCoordinator", FakeCoordinator)
    return created


def test_the_pool_is_open_while_the_application_runs(pools: list[FakePool]):
    app = main.create_app(settings=load_settings(_env(LOOPAD_ENV="local")))

    assert app.state.decision_postgres_pool is None
    with TestClient(app):
        assert app.state.decision_postgres_pool is pools[0]
        assert pools[0].events == ["open"]
    assert pools[0].events == ["open", "close"]
    assert app.state.decision_postgres_pool is None


def test_no_pool_is_created_when_the_size_is_zero(pools: list[FakePool]):
    app = main.create_app(settings=load_settings(_env(LOOPAD_ENV="local", LOOPAD_DECISION_POSTGRES_POOL_SIZE="0")))

    with TestClient(app):
        assert app.state.decision_postgres_pool is None
    assert pools == []


def test_no_pool_is_created_in_the_test_environment(pools: list[FakePool]):
    # Tests replace the per-request connection factory; a real pool would bypass it.
    app = main.create_app(settings=load_settings(_env()))

    with TestClient(app):
        assert app.state.decision_postgres_pool is None
    assert pools == []


# --- exhaustion --------------------------------------------------------------


class ExhaustedPool:
    def getconn(self):
        raise PoolTimeout("couldn't get a connection after 10.00 sec")

    def putconn(self, connection) -> None:
        raise AssertionError("nothing was taken")


def test_a_request_that_cannot_get_a_connection_is_told_to_retry():
    app = main.create_app(settings=load_settings(_env()))
    app.state.decision_postgres_pool = ExhaustedPool()
    body = {
        "analysis_id": "analysis-1",
        "generation_id": "generation-1",
        "segment_ids": ["segment-a"],
        "loop_count": 1,
    }

    response = TestClient(app).post("/decision/v1/promotions/promotion-1/runs", json=body)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.json() == {"detail": "database connections are busy; retry shortly"}
