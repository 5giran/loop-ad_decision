"""The stage timers the batch-profiling experiment installs in the API process."""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool

import tests.decision_api_perf_support  # noqa: F401  (puts the profiling directory on sys.path)
from app.config import load_settings
from app.decision import router
from tests.config_env import required_env_values

import profiled_server  # noqa: E402
import stage_timers  # noqa: E402


class FakeClock:
    """Wall time and thread CPU time that only move when a test moves them."""

    def __init__(self) -> None:
        self.now = 100.0
        self.cpu = 5.0

    def wall(self) -> float:
        return self.now

    def thread_cpu(self) -> float:
        return self.cpu

    def spend(self, seconds: float, *, cpu: float = 0.0) -> None:
        self.now += seconds
        self.cpu += cpu


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(stage_timers, "wall_clock", fake.wall)
    monkeypatch.setattr(stage_timers, "thread_cpu_clock", fake.thread_cpu)
    return fake


@pytest.fixture
def profile(clock: FakeClock):
    request_profile = stage_timers.RequestProfile(method="POST", path="/decision/v1/x")
    token = stage_timers.activate(request_profile)
    yield request_profile
    stage_timers.deactivate(token)


class FakeCursor:
    def __init__(self, clock: FakeClock, *, rows: list[dict], execute_seconds: float = 0.0) -> None:
        self._clock = clock
        self._rows = rows
        self._execute_seconds = execute_seconds
        self.rowcount = -1
        self.executed: list[tuple[str, object]] = []
        self.entered = False
        self.exited = False
        self.description = "columns"

    def __enter__(self) -> "FakeCursor":
        self.entered = True
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.exited = True

    def execute(self, query: str, params: object = None) -> "FakeCursor":
        self.executed.append((query, params))
        self._clock.spend(self._execute_seconds, cpu=self._execute_seconds / 4)
        self.rowcount = len(self._rows)
        return self

    def fetchone(self) -> dict | None:
        self._clock.spend(0.5, cpu=0.5)
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict]:
        self._clock.spend(2.0, cpu=2.0)
        return list(self._rows)


# --- statement keys ---------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "label"),
    [
        ("SELECT a, b FROM promotion_runs WHERE promotion_run_id = %s", "SELECT promotion_runs"),
        ("\n   INSERT INTO ad_experiment_units (\n a, b\n) SELECT * FROM unnest(%s)", "INSERT ad_experiment_units"),
        ("UPDATE promotion_target_segments SET x = 1", "UPDATE promotion_target_segments"),
        ("DELETE FROM user_segment_assignments WHERE a = %s", "DELETE user_segment_assignments"),
        ("SELECT finalize_uplift_assignment_execution(%s)", "SELECT finalize_uplift_assignment_execution()"),
        ("SELECT set_config('hnsw.ef_search', %s, true)", "SELECT set_config()"),
        ("SELECT now() AS clock", "SELECT now()"),
        ("WITH picked AS (SELECT 1) SELECT * FROM picked", "WITH picked"),
        # A statement that writes is named for the table it writes, wherever the write is.
        (
            "WITH assignment_rows AS (SELECT * FROM unnest(%s::text[])) "
            "INSERT INTO user_segment_assignments (user_id) SELECT user_id FROM assignment_rows",
            "INSERT user_segment_assignments",
        ),
        ("WITH gone AS (SELECT 1) DELETE FROM user_segment_assignments WHERE a = %s", "DELETE user_segment_assignments"),
        ("WITH picked AS (SELECT 1) UPDATE promotion_runs SET x = 1", "UPDATE promotion_runs"),
        ("LOCK TABLE promotion_runs", "LOCK"),
    ],
)
def test_a_statement_key_names_what_the_statement_touches(statement: str, label: str):
    key = stage_timers.statement_key(statement)

    assert key.startswith(label + " #")


def test_the_same_statement_has_the_same_key_however_it_is_laid_out():
    one = stage_timers.statement_key("SELECT a\n  FROM promotion_runs\n  WHERE b = %s")
    other = stage_timers.statement_key("  SELECT a FROM promotion_runs WHERE b = %s  ")

    assert one == other


def test_two_statements_on_one_table_have_different_keys():
    one = stage_timers.statement_key("SELECT a FROM promotion_runs WHERE b = %s")
    other = stage_timers.statement_key("SELECT a FROM promotion_runs WHERE c = %s FOR UPDATE")

    assert one != other
    assert one.split(" #")[0] == other.split(" #")[0]


# --- stages -----------------------------------------------------------------


def test_a_stage_adds_up_its_calls_and_time(profile, clock: FakeClock):
    for _ in range(3):
        with stage_timers.stage("allocate", "python"):
            clock.spend(2.0, cpu=1.5)

    recorded = profile.stages["allocate"]
    assert recorded["kind"] == "python"
    assert recorded["calls"] == 3
    assert recorded["seconds"] == pytest.approx(6.0)
    assert recorded["exclusiveSeconds"] == pytest.approx(6.0)
    assert recorded["cpuSeconds"] == pytest.approx(4.5)


def test_time_spent_in_an_inner_stage_is_not_counted_twice(profile, clock: FakeClock):
    with stage_timers.stage("service", "service"):
        clock.spend(1.0, cpu=1.0)
        with stage_timers.stage("insert", "sql"):
            clock.spend(4.0, cpu=0.5)
        clock.spend(2.0, cpu=2.0)

    assert profile.stages["service"]["seconds"] == pytest.approx(7.0)
    assert profile.stages["service"]["exclusiveSeconds"] == pytest.approx(3.0)
    assert profile.stages["service"]["cpuSeconds"] == pytest.approx(3.0)
    assert profile.stages["insert"]["exclusiveSeconds"] == pytest.approx(4.0)
    assert profile.stages["insert"]["cpuSeconds"] == pytest.approx(0.5)
    total = sum(stage["exclusiveSeconds"] for stage in profile.stages.values())
    assert total == pytest.approx(7.0)


def test_a_stage_records_when_it_first_started_and_last_ended(profile, clock: FakeClock):
    clock.spend(3.0)
    with stage_timers.stage("page", "sql"):
        clock.spend(1.0)
    clock.spend(10.0)
    with stage_timers.stage("page", "sql"):
        clock.spend(1.0)

    assert profile.stages["page"]["firstStart"] == pytest.approx(3.0)
    assert profile.stages["page"]["lastEnd"] == pytest.approx(15.0)


def test_a_stage_that_raises_is_still_recorded(profile, clock: FakeClock):
    with pytest.raises(RuntimeError):
        with stage_timers.stage("finalize", "sql"):
            clock.spend(2.0)
            raise RuntimeError("constraint")

    assert profile.stages["finalize"]["seconds"] == pytest.approx(2.0)


def test_outside_a_profiled_request_a_stage_does_nothing(clock: FakeClock):
    with stage_timers.stage("anything", "sql") as timed:
        timed.rows = 5
        clock.spend(1.0)


# --- cursors and connections ------------------------------------------------


def test_a_timed_cursor_records_the_statement_and_how_many_rows_it_touched(profile, clock: FakeClock):
    inner = FakeCursor(clock, rows=[{"a": 1}, {"a": 2}], execute_seconds=4.0)
    statement = "SELECT a FROM promotion_runs WHERE b = %s"

    with stage_timers.TimedCursor(inner) as cursor:
        cursor.execute(statement, ("x",))
        rows = cursor.fetchall()

    key = stage_timers.statement_key(statement)
    assert rows == [{"a": 1}, {"a": 2}]
    assert inner.executed == [(statement, ("x",))]
    assert (inner.entered, inner.exited) == (True, True)
    assert profile.stages[key]["kind"] == "sql"
    assert profile.stages[key]["seconds"] == pytest.approx(4.0)
    assert profile.stages[key]["cpuSeconds"] == pytest.approx(1.0)
    assert profile.stages[key]["rows"] == 2
    assert profile.statements[key] == statement


def test_reading_the_rows_is_timed_apart_from_running_the_statement(profile, clock: FakeClock):
    inner = FakeCursor(clock, rows=[{"a": 1}], execute_seconds=4.0)
    statement = "SELECT a FROM promotion_runs"

    cursor = stage_timers.TimedCursor(inner)
    cursor.execute(statement)
    cursor.fetchall()
    cursor.fetchone()

    key = stage_timers.statement_key(statement)
    fetch = profile.stages[key + " (rows)"]
    assert fetch["kind"] == "fetch"
    assert fetch["calls"] == 2
    assert fetch["seconds"] == pytest.approx(2.5)
    assert profile.stages[key]["seconds"] == pytest.approx(4.0)


def test_a_timed_cursor_passes_everything_else_through(profile, clock: FakeClock):
    cursor = stage_timers.TimedCursor(FakeCursor(clock, rows=[]))

    assert cursor.description == "columns"
    assert cursor.rowcount == -1


class FakeConnection:
    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, **kwargs: object) -> FakeCursor:
        return FakeCursor(self._clock, rows=[{"a": 1}], execute_seconds=1.0)

    def commit(self) -> None:
        self._clock.spend(6.0, cpu=0.1)
        self.commits += 1

    def rollback(self) -> None:
        self._clock.spend(0.5)
        self.rollbacks += 1


def _deferred_connection_class():
    """A stand-in with the shape of app.decision.router._DeferredConnection."""

    class Deferred:
        def __init__(self, acquire) -> None:
            self._acquire = acquire
            self._connection = None

        def _taken(self):
            if self._connection is None:
                self._connection = self._acquire()
            return self._connection

        def cursor(self, *args, **kwargs):
            return self._taken().cursor(*args, **kwargs)

        def commit(self) -> None:
            if self._connection is not None:
                self._connection.commit()

        def rollback(self) -> None:
            if self._connection is not None:
                self._connection.rollback()

    return Deferred


def test_a_patched_connection_times_taking_the_connection_once(profile, clock: FakeClock):
    deferred_class = _deferred_connection_class()
    stage_timers.patch_connection(deferred_class)

    def acquire() -> FakeConnection:
        clock.spend(3.0)
        return FakeConnection(clock)

    connection = deferred_class(acquire)
    connection.cursor().execute("SELECT 1 FROM promotion_runs")
    connection.cursor().execute("SELECT 1 FROM promotion_runs")

    assert profile.stages["connection"]["kind"] == "connect"
    assert profile.stages["connection"]["calls"] == 1
    assert profile.stages["connection"]["seconds"] == pytest.approx(3.0)
    key = stage_timers.statement_key("SELECT 1 FROM promotion_runs")
    assert profile.stages[key]["calls"] == 2
    # Taking the connection is not part of the first statement's time.
    assert profile.stages[key]["seconds"] == pytest.approx(2.0)


def test_a_patched_connection_times_commit_and_rollback(profile, clock: FakeClock):
    deferred_class = _deferred_connection_class()
    stage_timers.patch_connection(deferred_class)
    real = FakeConnection(clock)
    connection = deferred_class(lambda: real)
    connection.cursor()

    connection.commit()
    connection.rollback()

    assert real.commits == 1 and real.rollbacks == 1
    assert profile.stages["COMMIT"]["kind"] == "commit"
    assert profile.stages["COMMIT"]["seconds"] == pytest.approx(6.0)
    assert profile.stages["ROLLBACK"]["seconds"] == pytest.approx(0.5)


def test_a_commit_with_no_connection_is_not_recorded(profile, clock: FakeClock):
    deferred_class = _deferred_connection_class()
    stage_timers.patch_connection(deferred_class)

    deferred_class(lambda: FakeConnection(clock)).commit()

    assert "COMMIT" not in profile.stages


def test_a_timed_clickhouse_client_records_its_queries(profile, clock: FakeClock):
    class Client:
        closed = False

        def query(self, statement: str, parameters: dict | None = None) -> str:
            clock.spend(1.5)
            return "result"

        def close(self) -> None:
            self.closed = True

    inner = Client()
    client = stage_timers.TimedClickHouseClient(inner)
    statement = "SELECT count() FROM events WHERE project_id = {project_id:String}"

    assert client.query(statement, parameters={"project_id": "p"}) == "result"
    client.close()

    key = stage_timers.statement_key(statement)
    assert inner.closed is True
    # Only the round trips are stages; closing the client is not one.
    assert set(profile.stages) == {key}
    assert profile.stages[key]["kind"] == "clickhouse"
    assert profile.stages[key]["seconds"] == pytest.approx(1.5)


# --- wrapping application functions -----------------------------------------


def test_a_wrapped_function_becomes_a_stage(profile, clock: FakeClock):
    def allocate(members: list[int], *, salt: str) -> int:
        clock.spend(2.0, cpu=2.0)
        return len(members)

    module = SimpleNamespace(allocate=allocate)
    stage_timers.wrap(module, "allocate", kind="python")

    assert module.allocate([1, 2, 3], salt="s") == 3
    assert profile.stages["allocate"]["kind"] == "python"
    assert profile.stages["allocate"]["seconds"] == pytest.approx(2.0)


def test_a_wrapped_method_keeps_its_instance(profile, clock: FakeClock):
    class Service:
        def __init__(self) -> None:
            self.calls = 0

        def build(self, *, run_id: str) -> str:
            self.calls += 1
            clock.spend(1.0)
            return run_id

    stage_timers.wrap(Service, "build", kind="service", name="build_assignments")
    service = Service()

    assert service.build(run_id="r1") == "r1"
    assert service.calls == 1
    assert profile.stages["build_assignments"]["kind"] == "service"


def test_a_target_is_a_module_and_a_dotted_attribute():
    owner, attribute = stage_timers.resolve("json:JSONDecoder.decode")

    assert owner is json.JSONDecoder
    assert attribute == "decode"
    owner, attribute = stage_timers.resolve("json:dumps")
    assert owner is json
    assert attribute == "dumps"


# --- memory -----------------------------------------------------------------


def test_a_memory_window_reports_the_peak_seen_while_it_was_open():
    readings = iter([100, 250, 900, 400, 300, 50])
    sampler = stage_timers.MemorySampler(read=lambda: next(readings))

    sampler.sample()            # 100, before the window
    window = sampler.open()     # 250 at the start
    sampler.sample()            # 900
    sampler.sample()            # 400
    summary = window.close()    # 300 at the end
    sampler.sample()            # 50, after the window

    assert summary == {"startBytes": 250, "peakBytes": 900, "endBytes": 300}


def test_two_open_windows_each_see_the_shared_peak():
    readings = iter([10, 20, 700, 30, 40])
    sampler = stage_timers.MemorySampler(read=lambda: next(readings))

    first = sampler.open()      # 10
    second = sampler.open()     # 20
    sampler.sample()            # 700

    assert first.close()["peakBytes"] == 700    # 30 at the end
    assert second.close()["peakBytes"] == 700   # 40 at the end


def test_the_sampler_keeps_a_timeline_for_a_process_that_dies(tmp_path: Path, clock: FakeClock):
    readings = iter([100, 200, 300])
    timeline = tmp_path / "memory.jsonl"
    sampler = stage_timers.MemorySampler(read=lambda: next(readings), timeline=timeline, timeline_every=2)

    for _ in range(3):
        sampler.sample()
        clock.spend(1.0)

    lines = [json.loads(line) for line in timeline.read_text().splitlines()]
    # Every second sample, each written and flushed as it is taken.
    assert [line["residentBytes"] for line in lines] == [100, 300]


# --- the request wrapper ----------------------------------------------------


def _asgi_app(work):
    async def app(scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await send({"type": "lifespan.startup.complete"})
            return
        status = await work(scope)
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    return app


async def _call(app, path: str, *, kind: str = "http") -> list[dict]:
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    await app({"type": kind, "method": "POST", "path": path}, receive, send)
    return sent


def test_a_profiled_request_is_written_as_one_line(tmp_path: Path, clock: FakeClock):
    async def work(scope) -> int:
        with stage_timers.stage("allocate", "python"):
            clock.spend(2.0, cpu=2.0)
        clock.spend(1.0)
        return 200

    output = tmp_path / "requests.jsonl"
    sampler = stage_timers.MemorySampler(read=lambda: 4096)
    app = stage_timers.ProfileRequests(_asgi_app(work), output=output, memory=sampler)

    sent = asyncio.run(_call(app, "/decision/v1/promotion-runs/r1/segment-assignments/build"))

    assert [message["type"] for message in sent] == ["http.response.start", "http.response.body"]
    (line,) = output.read_text().splitlines()
    record = json.loads(line)
    assert record["method"] == "POST"
    assert record["path"] == "/decision/v1/promotion-runs/r1/segment-assignments/build"
    assert record["status"] == 200
    assert record["seconds"] == pytest.approx(3.0)
    assert record["responseStartSeconds"] == pytest.approx(3.0)
    assert record["stages"]["allocate"]["seconds"] == pytest.approx(2.0)
    assert record["memory"] == {"startBytes": 4096, "peakBytes": 4096, "endBytes": 4096}


def test_work_after_the_response_was_sent_is_still_part_of_the_request(tmp_path: Path, clock: FakeClock):
    # FastAPI resolves a request-scoped dependency's exit, where the commit
    # happens, after the response has been handed to the server.
    async def app(scope, receive, send) -> None:
        clock.spend(5.0)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})
        with stage_timers.stage("COMMIT", "commit"):
            clock.spend(7.0)

    output = tmp_path / "requests.jsonl"
    profiled = stage_timers.ProfileRequests(app, output=output, memory=stage_timers.MemorySampler(read=lambda: 1))

    asyncio.run(_call(profiled, "/decision/v1/x"))

    record = json.loads(output.read_text())
    assert record["responseStartSeconds"] == pytest.approx(5.0)
    assert record["responseEndSeconds"] == pytest.approx(5.0)
    assert record["seconds"] == pytest.approx(12.0)
    assert record["stages"]["COMMIT"]["firstStart"] == pytest.approx(5.0)


def test_stages_recorded_on_a_worker_thread_belong_to_the_request(tmp_path: Path, clock: FakeClock):
    seen_threads: list[int] = []

    def blocking_service() -> None:
        seen_threads.append(threading.get_ident())
        with stage_timers.stage("service", "service"):
            clock.spend(4.0)

    async def work(scope) -> int:
        await anyio.to_thread.run_sync(blocking_service)
        return 200

    output = tmp_path / "requests.jsonl"
    app = stage_timers.ProfileRequests(
        _asgi_app(work), output=output, memory=stage_timers.MemorySampler(read=lambda: 1)
    )

    anyio.run(_call, app, "/decision/v1/x")

    record = json.loads(output.read_text())
    assert seen_threads != [threading.get_ident()]
    assert record["stages"]["service"]["seconds"] == pytest.approx(4.0)


def test_requests_outside_the_decision_api_are_not_profiled(tmp_path: Path, clock: FakeClock):
    async def work(scope) -> int:
        return 200

    output = tmp_path / "requests.jsonl"
    app = stage_timers.ProfileRequests(
        _asgi_app(work), output=output, memory=stage_timers.MemorySampler(read=lambda: 1)
    )

    sent = asyncio.run(_call(app, "/health"))
    lifespan = asyncio.run(_call(app, "", kind="lifespan"))

    assert sent[0]["status"] == 200
    assert lifespan == [{"type": "lifespan.startup.complete"}]
    assert not output.exists()


def test_a_request_that_fails_is_recorded_with_what_it_did(tmp_path: Path, clock: FakeClock):
    async def app(scope, receive, send) -> None:
        with stage_timers.stage("insert", "sql"):
            clock.spend(2.0)
        raise RuntimeError("boom")

    output = tmp_path / "requests.jsonl"
    profiled = stage_timers.ProfileRequests(app, output=output, memory=stage_timers.MemorySampler(read=lambda: 1))

    with pytest.raises(RuntimeError):
        asyncio.run(_call(profiled, "/decision/v1/x"))

    record = json.loads(output.read_text())
    assert record["status"] is None
    assert record["responseStartSeconds"] is None
    assert record["stages"]["insert"]["seconds"] == pytest.approx(2.0)


# --- attached to the real application ------------------------------------------


def test_the_timers_attach_to_the_connection_a_real_decision_request_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    class Cursor:
        rowcount = 1

        def __enter__(self) -> "Cursor":
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def execute(self, query: str, params: object = None) -> None:
            return None

        def fetchall(self) -> list[dict]:
            return [{"promotion_run_id": "r1"}]

    class Connection:
        committed = False
        closed = False

        def cursor(self, **kwargs: object) -> Cursor:
            return Cursor()

        def commit(self) -> None:
            self.committed = True

        def rollback(self) -> None:
            raise AssertionError("the request succeeded")

        def close(self) -> None:
            self.closed = True

    connection = Connection()
    monkeypatch.setattr(router, "create_postgres_connection", lambda settings: connection)
    values = required_env_values()
    values.update(LOOPAD_ENV="test", LOOPAD_SERVICE_ID="decision-api", PORT="8080", LOOPAD_AURORA_PORT="15432")
    api = FastAPI()
    api.state.settings = load_settings(values)

    def transaction(request: Request):
        with router._request_transaction(request) as taken:
            yield taken

    statement = "SELECT promotion_run_id FROM promotion_runs WHERE promotion_id = %s"

    @api.post("/decision/v1/work")
    async def work(taken=Depends(transaction)) -> dict:
        executor = router.PsycopgPostgresExecutor(taken)
        rows = await run_in_threadpool(executor.fetchall, statement, ("p1",))
        return {"rows": len(rows)}

    holder = SimpleNamespace(app=api)
    profiled_server.install(
        output_dir=tmp_path,
        app_module=holder,
        setter=monkeypatch.setattr,
        memory=stage_timers.MemorySampler(read=lambda: 1),
    )

    async def post() -> httpx.Response:
        transport = httpx.ASGITransport(app=holder.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
            return await client.post("/decision/v1/work")

    response = anyio.run(post)

    assert response.json() == {"rows": 1}
    assert connection.committed and connection.closed
    record = json.loads((tmp_path / "requests.jsonl").read_text())
    key = stage_timers.statement_key(statement)
    assert record["status"] == 200
    assert {name: stage["kind"] for name, stage in record["stages"].items()} == {
        "connection": "connect",
        key: "sql",
        key + " (rows)": "fetch",
        "COMMIT": "commit",
    }
    assert record["stages"][key]["rows"] == 1
    assert record["statements"] == {key: statement}


def test_every_stage_the_profiled_server_wraps_exists_in_the_application():
    for target, _, _ in profiled_server.STAGES:
        owner, attribute = stage_timers.resolve(target)

        assert callable(getattr(owner, attribute)), target
