"""How a Decision request gets, uses and gives back its PostgreSQL connection.

Every Decision endpoint runs its service inside one transaction: commit when
the request succeeds, roll back when it fails, and always give the connection
back. The connection is taken when the work first touches the database, not
when the dependency is resolved. A request that is still waiting for a worker
thread therefore holds no connection, and a request that holds one already
has the thread it needs to finish.
"""
from __future__ import annotations

import queue
import time
from types import SimpleNamespace

import anyio
import anyio.to_thread
import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from app.config import load_settings
from app.decision import router
from tests.config_env import required_env_values


class RecordingConnection:
    def __init__(self, *, commit_error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self._commit_error = commit_error

    def cursor(self, **_: object) -> str:
        self.calls.append("cursor")
        return "cursor"

    def commit(self) -> None:
        self.calls.append("commit")
        if self._commit_error is not None:
            raise self._commit_error

    def rollback(self) -> None:
        self.calls.append("rollback")

    def close(self) -> None:
        self.calls.append("close")


class RecordingPool:
    """Hands out a fixed set of connections and blocks, up to a limit, when none is free."""

    def __init__(self, size: int = 1, *, wait_seconds: float = 2.0) -> None:
        self._free: queue.Queue[RecordingConnection] = queue.Queue()
        self.connections = [RecordingConnection() for _ in range(size)]
        for connection in self.connections:
            self._free.put(connection)
        self._wait_seconds = wait_seconds
        self.taken = 0
        self.returned = 0

    def getconn(self) -> RecordingConnection:
        try:
            connection = self._free.get(timeout=self._wait_seconds)
        except queue.Empty as exc:
            raise TimeoutError("no pooled connection became free") from exc
        self.taken += 1
        return connection

    def putconn(self, connection: RecordingConnection) -> None:
        self.returned += 1
        self._free.put(connection)


def _settings():
    values = required_env_values()
    values.update(LOOPAD_ENV="test", LOOPAD_SERVICE_ID="decision-api", PORT="8080", LOOPAD_AURORA_PORT="15432")
    return load_settings(values)


def _request(pool: RecordingPool | None = None) -> SimpleNamespace:
    state = SimpleNamespace(settings=_settings(), decision_postgres_pool=pool)
    return SimpleNamespace(app=SimpleNamespace(state=state))


@pytest.fixture
def opened(monkeypatch) -> list[RecordingConnection]:
    """Connections opened through the per-request factory, in order."""
    connections: list[RecordingConnection] = []

    def factory(_settings) -> RecordingConnection:
        connection = RecordingConnection()
        connections.append(connection)
        return connection

    monkeypatch.setattr(router, "create_postgres_connection", factory)
    return connections


# --- one transaction per request ---------------------------------------------


def test_a_successful_request_commits_and_closes_its_connection(opened):
    with router._request_transaction(_request()) as connection:
        connection.cursor()

    assert opened[0].calls == ["cursor", "commit", "close"]


def test_a_failed_request_rolls_back_and_closes_its_connection(opened):
    with pytest.raises(RuntimeError, match="service failed"):
        with router._request_transaction(_request()) as connection:
            connection.cursor()
            raise RuntimeError("service failed")

    assert opened[0].calls == ["cursor", "rollback", "close"]


def test_a_failed_commit_is_rolled_back_and_reported(monkeypatch):
    connection = RecordingConnection(commit_error=RuntimeError("deferred constraint failed"))
    monkeypatch.setattr(router, "create_postgres_connection", lambda _settings: connection)

    with pytest.raises(RuntimeError, match="deferred constraint failed"):
        with router._request_transaction(_request()) as transaction:
            transaction.cursor()

    assert connection.calls == ["cursor", "commit", "rollback", "close"]


# --- the connection is taken when it is first used ---------------------------


def test_no_connection_is_opened_for_work_that_never_touches_the_database(opened):
    with router._request_transaction(_request()):
        pass

    assert opened == []


def test_no_connection_is_opened_when_the_request_fails_before_touching_the_database(opened):
    with pytest.raises(ValueError):
        with router._request_transaction(_request()):
            raise ValueError("rejected before any query")

    assert opened == []


def test_one_request_uses_one_connection_however_often_it_is_used(opened):
    with router._request_transaction(_request()) as connection:
        connection.cursor()
        connection.cursor()

    assert len(opened) == 1
    assert opened[0].calls == ["cursor", "cursor", "commit", "close"]


def test_anything_else_asked_of_the_connection_reaches_the_real_one(monkeypatch):
    real = SimpleNamespace(
        info="server 16", commit=lambda: None, rollback=lambda: None, close=lambda: None
    )
    monkeypatch.setattr(router, "create_postgres_connection", lambda _settings: real)

    with router._request_transaction(_request()) as connection:
        assert connection.info == "server 16"


# --- a configured pool supplies the connection -------------------------------


def test_a_configured_pool_supplies_the_connection_and_gets_it_back(opened):
    pool = RecordingPool()

    with router._request_transaction(_request(pool)) as connection:
        connection.cursor()

    assert opened == []
    assert (pool.taken, pool.returned) == (1, 1)
    # Returned to the pool, not closed: the next request reuses it.
    assert pool.connections[0].calls == ["cursor", "commit"]


def test_a_failed_request_returns_its_pooled_connection_rolled_back():
    pool = RecordingPool()

    with pytest.raises(RuntimeError):
        with router._request_transaction(_request(pool)) as connection:
            connection.cursor()
            raise RuntimeError("service failed")

    assert (pool.taken, pool.returned) == (1, 1)
    assert pool.connections[0].calls == ["cursor", "rollback"]


def test_the_pool_is_not_asked_for_work_that_never_touches_the_database():
    pool = RecordingPool()

    with router._request_transaction(_request(pool)):
        pass

    assert (pool.taken, pool.returned) == (0, 0)


# --- wired the way the endpoints are wired -----------------------------------

HOLD_SECONDS = 0.05


def _app_using(pool: RecordingPool) -> tuple[FastAPI, list[int]]:
    """An endpoint wired like the Decision endpoints: a dependency owns the
    transaction, the blocking work runs on a worker thread.

    Also returns how many connections had been taken from the pool each time
    the work started.
    """
    app = FastAPI()
    app.state.settings = _settings()
    app.state.decision_postgres_pool = pool
    taken_when_work_started: list[int] = []

    def transaction(request: Request):
        with router._request_transaction(request) as connection:
            yield connection

    def work(connection) -> None:
        taken_when_work_started.append(pool.taken)
        connection.cursor()
        time.sleep(HOLD_SECONDS)

    @app.post("/work")
    async def endpoint(connection=Depends(transaction, scope="function")) -> dict[str, bool]:
        await run_in_threadpool(work, connection)
        return {"done": True}

    return app, taken_when_work_started


async def _post_concurrently(app: FastAPI, count: int, *, worker_threads: int) -> tuple[list[int], float]:
    anyio.to_thread.current_default_thread_limiter().total_tokens = worker_threads
    statuses: list[int] = []
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://decision.test") as client:

        async def post() -> None:
            statuses.append((await client.post("/work")).status_code)

        started = time.monotonic()
        async with anyio.create_task_group() as tasks:
            for _ in range(count):
                tasks.start_soon(post)
        return statuses, time.monotonic() - started


def test_the_connection_is_not_taken_until_the_work_asks_for_it():
    pool = RecordingPool()
    app, taken_when_work_started = _app_using(pool)

    statuses, _ = anyio.run(lambda: _post_concurrently(app, 1, worker_threads=4))

    assert statuses == [200]
    # Resolving the dependency took nothing; the work's first query did.
    assert taken_when_work_started == [0]
    assert (pool.taken, pool.returned) == (1, 1)


def test_requests_waiting_for_a_connection_do_not_starve_the_request_that_holds_it():
    # One pooled connection, two worker threads, six requests at once. If a
    # request took its connection before it had a thread for its work, the
    # waiting requests would fill both threads and the one holding the
    # connection could never run: nothing moves until the pool's wait runs out.
    pool = RecordingPool(size=1, wait_seconds=2.0)
    app, _ = _app_using(pool)

    statuses, elapsed = anyio.run(lambda: _post_concurrently(app, 6, worker_threads=2))

    assert statuses == [200] * 6
    assert (pool.taken, pool.returned) == (6, 6)
    # Six requests sharing one connection for HOLD_SECONDS each, far below the pool's wait.
    assert elapsed < 1.5
