"""Stage timers for the Decision API. Installed only by the profiling stack.

The application code is not changed. profiled_server.py starts the same
server with these timers attached from outside:

- every statement a request runs on its PostgreSQL connection, split into
  running the statement and reading its rows;
- taking the connection, COMMIT and ROLLBACK;
- ClickHouse queries;
- chosen application functions (the service call, the pure-Python steps);
- the process's resident memory while the request is being served.

A stage records wall time and the CPU time of the thread that ran it. For a
statement, the difference is time spent waiting for the database rather
than working in this process.

One JSON line per request is appended to the output file when the request
ends, which is after the response was sent and the transaction committed.
"""
from __future__ import annotations

import contextvars
import functools
import hashlib
import importlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

# Replaced by the tests so that time only moves when a test moves it.
wall_clock: Callable[[], float] = time.perf_counter
thread_cpu_clock: Callable[[], float] = time.thread_time

_active: contextvars.ContextVar["RequestProfile | None"] = contextvars.ContextVar(
    "decision_api_request_profile", default=None
)
# The stages open on the current thread, innermost last.
_open = threading.local()

STATEMENT_TEXT_LIMIT = 600


class RequestProfile:
    """What one request spent its time on."""

    def __init__(self, *, method: str, path: str) -> None:
        self.method = method
        self.path = path
        self.started = wall_clock()
        self.started_at = time.time()
        self.stages: dict[str, dict[str, Any]] = {}
        self.statements: dict[str, str] = {}
        self._lock = threading.Lock()

    def record(
        self,
        name: str,
        kind: str,
        *,
        started: float,
        ended: float,
        exclusive: float,
        cpu: float,
        rows: int,
    ) -> None:
        with self._lock:
            stage_record = self.stages.get(name)
            if stage_record is None:
                stage_record = self.stages[name] = {
                    "kind": kind,
                    "calls": 0,
                    "seconds": 0.0,
                    "exclusiveSeconds": 0.0,
                    "cpuSeconds": 0.0,
                    "rows": 0,
                    "firstStart": started - self.started,
                    "lastEnd": 0.0,
                }
            stage_record["calls"] += 1
            stage_record["seconds"] += ended - started
            stage_record["exclusiveSeconds"] += exclusive
            stage_record["cpuSeconds"] += cpu
            stage_record["rows"] += rows
            stage_record["lastEnd"] = ended - self.started

    def remember_statement(self, key: str, text: str) -> None:
        with self._lock:
            self.statements.setdefault(key, text[:STATEMENT_TEXT_LIMIT])


def activate(profile: RequestProfile) -> contextvars.Token:
    return _active.set(profile)


def deactivate(token: contextvars.Token) -> None:
    _active.reset(token)


class _Timed:
    """What a stage hands to its body: somewhere to say how many rows it touched."""

    __slots__ = ("rows", "children", "children_cpu")

    def __init__(self) -> None:
        self.rows = 0
        self.children = 0.0
        self.children_cpu = 0.0


@contextmanager
def stage(name: str, kind: str) -> Iterator[_Timed]:
    """Time the body as one call of the named stage of the current request.

    Stages nest. A stage's exclusive time and its CPU time leave out the
    stages opened inside it on the same thread, so the exclusive times of a
    request add up without counting anything twice.
    """

    timed = _Timed()
    profile = _active.get()
    if profile is None:
        yield timed
        return
    stack = _open.__dict__.setdefault("stack", [])
    stack.append(timed)
    cpu_started = thread_cpu_clock()
    started = wall_clock()
    try:
        yield timed
    finally:
        ended = wall_clock()
        cpu = thread_cpu_clock() - cpu_started
        stack.pop()
        if stack:
            stack[-1].children += ended - started
            stack[-1].children_cpu += cpu
        profile.record(
            name,
            kind,
            started=started,
            ended=ended,
            exclusive=(ended - started) - timed.children,
            cpu=cpu - timed.children_cpu,
            rows=timed.rows,
        )


# --- statements ---------------------------------------------------------------

_TABLE_AFTER = {
    "INSERT": re.compile(r"^INSERT\s+INTO\s+([\w.]+)", re.IGNORECASE),
    "UPDATE": re.compile(r"^UPDATE\s+(?:ONLY\s+)?([\w.]+)", re.IGNORECASE),
    "DELETE": re.compile(r"^DELETE\s+FROM\s+([\w.]+)", re.IGNORECASE),
    "WITH": re.compile(r"^WITH\s+(?:RECURSIVE\s+)?([\w.]+)", re.IGNORECASE),
}
_FROM = re.compile(r"\bFROM\s+([\w.]+)", re.IGNORECASE)
# The write a WITH statement ends in, if it has one.
_WRITE_AFTER_WITH = re.compile(
    r"\)\s*(INSERT)\s+INTO\s+([\w.]+)|\)\s*(UPDATE)\s+(?:ONLY\s+)?([\w.]+)|\)\s*(DELETE)\s+FROM\s+([\w.]+)",
    re.IGNORECASE,
)
_CALL = re.compile(r"^SELECT\s+([\w.]+)\s*\(", re.IGNORECASE)


def statement_key(statement: Any) -> str:
    """A short stable name for a statement: what it touches, then a hash of its text.

    The readable part groups statements for a person. The hash keeps two
    different statements on the same table apart.
    """

    text = " ".join(str(statement).split())
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]
    verb = text.split(" ", 1)[0].upper() if text else "?"
    label = verb
    pattern = _TABLE_AFTER.get(verb)
    write = _WRITE_AFTER_WITH.search(text) if verb == "WITH" else None
    if write is not None:
        # Named for the table it writes, so it reads like any other write.
        written = [group for group in write.groups() if group]
        label = f"{written[0].upper()} {written[1]}"
    elif pattern is not None:
        match = pattern.match(text)
        if match:
            label = f"{verb} {match.group(1)}"
    elif verb == "SELECT":
        call = _CALL.match(text)
        source = _FROM.search(text)
        if call and (source is None or call.start(1) < source.start()):
            # A function call in the select list names the statement better
            # than a table it may also read from.
            label = f"SELECT {call.group(1)}()"
        elif source:
            label = f"SELECT {source.group(1)}"
    return f"{label} #{digest}"


class TimedCursor:
    """A cursor that reports each statement it runs to the current request."""

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor
        self._key = "?"

    def __enter__(self) -> "TimedCursor":
        self._cursor.__enter__()
        return self

    def __exit__(self, *exc_info: Any) -> Any:
        return self._cursor.__exit__(*exc_info)

    def execute(self, query: Any, params: Any = None, **kwargs: Any) -> "TimedCursor":
        self._key = statement_key(query)
        profile = _active.get()
        if profile is not None:
            profile.remember_statement(self._key, " ".join(str(query).split()))
        with stage(self._key, "sql") as timed:
            self._cursor.execute(query, params, **kwargs)
            timed.rows = max(int(getattr(self._cursor, "rowcount", 0) or 0), 0)
        return self

    def fetchone(self) -> Any:
        with stage(f"{self._key} (rows)", "fetch"):
            return self._cursor.fetchone()

    def fetchall(self) -> Any:
        with stage(f"{self._key} (rows)", "fetch"):
            return self._cursor.fetchall()

    def fetchmany(self, size: int = 0) -> Any:
        with stage(f"{self._key} (rows)", "fetch"):
            return self._cursor.fetchmany(size)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._cursor)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


def patch_connection(deferred_connection_class: type, *, setter: Callable[..., None] = setattr) -> None:
    """Time what a request does with its connection.

    The class is app.decision.router._DeferredConnection: every statement of
    a Decision request goes through its cursor(), and its commit() is the
    request's COMMIT. setter is how an attribute is replaced; a test passes
    one that puts the original back afterwards.
    """

    original_taken = deferred_connection_class._taken
    original_cursor = deferred_connection_class.cursor
    original_commit = deferred_connection_class.commit
    original_rollback = deferred_connection_class.rollback

    def taken(self: Any) -> Any:
        if self._connection is not None:
            return original_taken(self)
        with stage("connection", "connect"):
            return original_taken(self)

    def cursor(self: Any, *args: Any, **kwargs: Any) -> TimedCursor:
        # The original takes the connection here, through _taken above, so
        # taking it is its own stage and not part of the first statement.
        return TimedCursor(original_cursor(self, *args, **kwargs))

    def commit(self: Any) -> None:
        if self._connection is None:
            return original_commit(self)
        with stage("COMMIT", "commit"):
            original_commit(self)

    def rollback(self: Any) -> None:
        if self._connection is None:
            return original_rollback(self)
        with stage("ROLLBACK", "commit"):
            original_rollback(self)

    setter(deferred_connection_class, "_taken", taken)
    setter(deferred_connection_class, "cursor", cursor)
    setter(deferred_connection_class, "commit", commit)
    setter(deferred_connection_class, "rollback", rollback)


class TimedClickHouseClient:
    """A ClickHouse client that reports its queries to the current request."""

    _TIMED = ("query", "command", "insert", "query_df", "raw_query")

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._client, name)
        if name not in self._TIMED:
            return attribute

        @functools.wraps(attribute)
        def timed_call(*args: Any, **kwargs: Any) -> Any:
            statement = args[0] if args else kwargs.get("query", name)
            key = statement_key(statement)
            profile = _active.get()
            if profile is not None:
                profile.remember_statement(key, " ".join(str(statement).split()))
            with stage(key, "clickhouse"):
                return attribute(*args, **kwargs)

        return timed_call


# --- application functions ------------------------------------------------------


def resolve(target: str) -> tuple[Any, str]:
    """"package.module:Class.method" -> (the class, "method")."""

    module_name, _, path = target.partition(":")
    owner: Any = importlib.import_module(module_name)
    *parents, attribute = path.split(".")
    for parent in parents:
        owner = getattr(owner, parent)
    return owner, attribute


def wrap(
    owner: Any,
    attribute: str,
    *,
    kind: str,
    name: str | None = None,
    setter: Callable[..., None] = setattr,
) -> None:
    """Make every call of owner.attribute a stage.

    owner is a module (for a function) or a class (for a method).
    """

    function = getattr(owner, attribute)
    stage_name = name or attribute

    @functools.wraps(function)
    def timed_call(*args: Any, **kwargs: Any) -> Any:
        with stage(stage_name, kind):
            return function(*args, **kwargs)

    setter(owner, attribute, timed_call)


# --- memory -------------------------------------------------------------------

_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def resident_bytes() -> int:
    """Resident set size of this process, from /proc (Linux)."""

    with open("/proc/self/statm") as handle:
        return int(handle.read().split()[1]) * _PAGE_SIZE


class _MemoryWindow:
    def __init__(self, sampler: "MemorySampler", start: int) -> None:
        self._sampler = sampler
        self.start = start
        self.peak = start

    def close(self) -> dict[str, int]:
        end = self._sampler._close(self)
        return {"startBytes": self.start, "peakBytes": max(self.peak, end), "endBytes": end}


class MemorySampler:
    """Reads the process's resident memory; a window reports the peak it saw.

    A request opens a window when it arrives and closes it when it ends.
    start() samples on a background thread in between. The timeline file, if
    given, receives every timeline_every-th sample as it is taken, so the
    growth up to an out-of-memory kill is still on disk afterwards.
    """

    def __init__(
        self,
        *,
        read: Callable[[], int] = resident_bytes,
        timeline: Path | None = None,
        timeline_every: int = 10,
    ) -> None:
        self._read = read
        self._timeline = timeline
        self._timeline_every = timeline_every
        self._samples = 0
        self._windows: list[_MemoryWindow] = []
        self._lock = threading.Lock()

    def sample(self) -> int:
        value = self._read()
        with self._lock:
            for window in self._windows:
                window.peak = max(window.peak, value)
            write = self._timeline is not None and self._samples % self._timeline_every == 0
            self._samples += 1
        if write:
            line = json.dumps({"at": time.time(), "residentBytes": value})
            with self._timeline.open("a") as handle:  # type: ignore[union-attr]
                handle.write(line + "\n")
        return value

    def open(self) -> _MemoryWindow:
        window = _MemoryWindow(self, self._read())
        with self._lock:
            self._windows.append(window)
        return window

    def _close(self, window: _MemoryWindow) -> int:
        end = self._read()
        with self._lock:
            self._windows.remove(window)
        return end

    def start(self, *, interval_seconds: float = 0.05) -> None:
        def loop() -> None:
            while True:
                self.sample()
                time.sleep(interval_seconds)

        threading.Thread(target=loop, name="perf-memory-sampler", daemon=True).start()


# --- the request wrapper --------------------------------------------------------


class ProfileRequests:
    """ASGI wrapper: one profile per Decision API request, written when it ends."""

    def __init__(
        self,
        app: Any,
        *,
        output: Path,
        memory: MemorySampler,
        prefix: str = "/decision/",
    ) -> None:
        self._app = app
        self._output = output
        self._memory = memory
        self._prefix = prefix
        self._write_lock = threading.Lock()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self._prefix):
            await self._app(scope, receive, send)
            return

        profile = RequestProfile(method=scope["method"], path=scope["path"])
        window = self._memory.open()
        process_cpu_started = time.process_time()
        response: dict[str, Any] = {"status": None, "start": None, "end": None}

        async def timed_send(message: dict) -> None:
            await send(message)
            if message["type"] == "http.response.start":
                response["status"] = message["status"]
                response["start"] = wall_clock() - profile.started
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                response["end"] = wall_clock() - profile.started

        token = activate(profile)
        try:
            await self._app(scope, receive, timed_send)
        finally:
            deactivate(token)
            self._write(
                {
                    "method": profile.method,
                    "path": profile.path,
                    "status": response["status"],
                    "startedAt": profile.started_at,
                    # Until everything the request started had finished,
                    # which includes a commit made after the response.
                    "seconds": wall_clock() - profile.started,
                    "responseStartSeconds": response["start"],
                    "responseEndSeconds": response["end"],
                    "processCpuSeconds": time.process_time() - process_cpu_started,
                    "memory": window.close(),
                    "stages": profile.stages,
                    "statements": profile.statements,
                }
            )

    def _write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record)
        with self._write_lock, self._output.open("a") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
