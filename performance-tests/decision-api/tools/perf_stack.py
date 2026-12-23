"""Shared plumbing for the Decision API load experiments.

Each experiment runs against a disposable copy of the demo stack
(compose.demo.yml plus compose.perf.yml) under its own compose project name,
with the API image built from an exact git commit. Only the standard library
is used, so the host needs Docker and Python 3.11+ and nothing else.
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILES = (
    ROOT / "compose.demo.yml",
    ROOT / "performance-tests" / "decision-api" / "compose.perf.yml",
)
# Layered on top when a run wants the API's stage timers (see profiling/).
PROFILE_COMPOSE_FILE = ROOT / "performance-tests" / "decision-api" / "compose.profile.yml"
PROJECT = "loopad-decision-perf"
# k6 exits with this code when a script calls exec.test.abort(), which the
# scenarios use to stop the probes once the measured work has finished.
K6_ABORTED_BY_SCRIPT = 108
# How the connection sampler's own session names itself to PostgreSQL.
SAMPLER_NAME = "perf-connection-sampler"
# Sessions that belong to the measurement, not to the application under test.
HARNESS_SESSIONS = f"('psql', '{SAMPLER_NAME}')"
# The application_name the API gives the sessions of its connection pool
# (app/db.py, DECISION_POSTGRES_POOL_APPLICATION_NAME).
POOL_SESSION_NAME = "loopad-decision-pool"


def run(command: list[str], *, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=check, text=True, **kwargs)


def git_commit(ref: str) -> str:
    return run(
        ["git", "-C", str(ROOT), "rev-parse", f"{ref}^{{commit}}"], capture_output=True
    ).stdout.strip()


def build_image(ref: str) -> tuple[str, str]:
    """Build the API image from the tree of one commit, never from the working tree."""
    commit = git_commit(ref)
    tag = f"loopad-decision-api:perf-{commit[:12]}"
    archive = subprocess.Popen(
        ["git", "-C", str(ROOT), "archive", "--format=tar", commit], stdout=subprocess.PIPE
    )
    try:
        run(["docker", "build", "--quiet", "--tag", tag, "-"], stdin=archive.stdout, capture_output=True)
    finally:
        if archive.stdout is not None:
            archive.stdout.close()
        if archive.wait() != 0:
            raise RuntimeError(f"git archive failed for {commit}")
    return tag, commit


def image_id(tag: str) -> str:
    return run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag], capture_output=True
    ).stdout.strip()


# Everything outside the API image that shapes a measurement. The runner
# refuses to start while any of it differs from the commit it records.
HARNESS_PATHS = (
    "compose.demo.yml",
    "scripts/demo",
    "performance-tests/decision-api/compose.perf.yml",
    "performance-tests/decision-api/compose.profile.yml",
    "performance-tests/decision-api/k6",
    "performance-tests/decision-api/profiling",
    "performance-tests/decision-api/tools",
)


def connection_sample_query(*, interval_seconds: float, pool_sessions: bool = False) -> str:
    """The psql input that prints one line of connection counts every interval."""
    counts = [
        "count(*)",
        "count(*) FILTER (WHERE state <> 'idle')",
        "count(*) FILTER (WHERE wait_event_type = 'Lock')",
    ]
    if pool_sessions:
        counts.append(f"count(*) FILTER (WHERE application_name = '{POOL_SESSION_NAME}')")
    return (
        "SELECT round(extract(epoch FROM clock_timestamp())::numeric, 3), "
        + ", ".join(counts)
        + " FROM pg_stat_activity "
        f"WHERE backend_type = 'client backend' AND application_name NOT IN {HARNESS_SESSIONS} "
        f"\\watch {interval_seconds}\n"
    )


def harness_commit() -> str:
    """The commit the measurement code is at; an error if it has uncommitted changes."""
    dirty = run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--", *HARNESS_PATHS], capture_output=True
    ).stdout.strip()
    if dirty:
        raise RuntimeError(f"commit the measurement code before measuring:\n{dirty}")
    return git_commit("HEAD")


def environment() -> dict[str, object]:
    """What the numbers were measured on. Recorded next to every result."""
    info = json.loads(run(["docker", "info", "--format", "{{json .}}"], capture_output=True).stdout)
    compose = run(["docker", "compose", "version", "--short"], capture_output=True).stdout.strip()
    return {
        "hostPlatform": platform.platform(),
        "hostMachine": platform.machine(),
        "dockerServerVersion": info.get("ServerVersion"),
        "dockerCpus": info.get("NCPU"),
        "dockerMemoryBytes": info.get("MemTotal"),
        "dockerOperatingSystem": info.get("OperatingSystem"),
        "composeVersion": compose,
        "apiContainerLimit": {"cpus": 1.0, "memoryMiB": 2048},
        "topology": "single node: API, PostgreSQL, ClickHouse and k6 share one Docker host",
    }


@dataclass
class Stack:
    """One disposable stack for one measurement run."""

    image: str
    output_dir: Path
    # LOOPAD_DECISION_POSTGRES_POOL_SIZE for the API; None leaves it unset.
    api_pool_size: int | None = None
    # Start the API with stage timers; profiles land in output_dir.
    profiled: bool = False

    def _compose(self, *args: str) -> list[str]:
        command = ["docker", "compose", "--project-name", PROJECT]
        for path in (*COMPOSE_FILES, *((PROFILE_COMPOSE_FILE,) if self.profiled else ())):
            command += ["--file", str(path)]
        return [*command, *args]

    def _env(self) -> dict[str, str]:
        return os.environ | {
            "PERF_API_IMAGE": self.image,
            # Absolute: compose reads a relative path without "./" as a volume name.
            "PERF_OUTPUT_DIR": str(self.output_dir.resolve()),
            "PERF_DECISION_POSTGRES_POOL_SIZE": "" if self.api_pool_size is None else str(self.api_pool_size),
        }

    def compose(self, *args: str, check: bool = True, log: str | None = None) -> subprocess.CompletedProcess:
        command = self._compose(*args)
        if log is None:
            return run(command, check=check, env=self._env(), capture_output=True)
        with (self.output_dir / log).open("w") as handle:
            return run(command, check=check, env=self._env(), stdout=handle, stderr=subprocess.STDOUT)

    def up(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        # k6 runs as an unprivileged user and writes its raw points here.
        self.output_dir.chmod(0o777)
        self.down()
        self.compose("up", "--detach", "--no-build", "--wait", log="compose-up.log")

    def down(self) -> None:
        self.compose("--profile", "tools", "down", "--volumes", "--remove-orphans", check=False)

    def seed(self, *args: str) -> float:
        started = time.monotonic()
        self.compose(
            "--profile", "tools", "run", "--rm", "-T", "demo-tools",
            "python", "scripts/demo/seed.py", *args,
            log="seed.log",
        )
        return time.monotonic() - started

    def k6(
        self, script: str, env: dict[str, str], *, points: str = "points.json", log: str = "k6.log"
    ) -> int:
        """Run one k6 script; raw points go to output_dir/points."""
        arguments = ["--profile", "tools", "run", "--rm", "-T"]
        for key, value in env.items():
            arguments += ["--env", f"{key}={value}"]
        arguments += ["k6", "run", "--out", f"json=/out/{points}", f"/scripts/{script}"]
        return self.compose(*arguments, check=False, log=log).returncode

    def start_connection_sampler(
        self, *, interval_seconds: float = 0.1, log: str = "connections.log", pool_sessions: bool = False
    ) -> subprocess.Popen:
        """Sample PostgreSQL client connections into a log file until terminated.

        Each line is: epoch seconds, client connections, connections not idle,
        connections waiting on a lock. With pool_sessions a fifth value
        follows: how many of the connections are sessions of the API's
        connection pool. The measurement's own sessions (this sampler and the
        runner's psql calls) are excluded from the counts; the sampler does
        occupy one of the server's connection slots while it runs.
        Stop it with stop_connection_sampler.
        """
        query = connection_sample_query(interval_seconds=interval_seconds, pool_sessions=pool_sessions)
        handle = (self.output_dir / log).open("w")
        sampler = subprocess.Popen(
            self._compose(
                "exec", "-T", "--env", f"PGAPPNAME={SAMPLER_NAME}", "postgres",
                "psql", "--username", "loopad", "--dbname", "loopad",
                "--tuples-only", "--no-align", "--field-separator", ",",
            ),
            stdin=subprocess.PIPE, stdout=handle, stderr=subprocess.STDOUT, env=self._env(), text=True,
        )
        assert sampler.stdin is not None
        sampler.stdin.write(query)
        sampler.stdin.flush()
        return sampler

    def stop_connection_sampler(self, sampler: subprocess.Popen) -> None:
        """Stop a sampler and end its database session.

        Terminating the docker client is not enough: psql keeps running inside
        the container, holding a connection slot and repeating its query. A
        stack that starts one sampler per cell would collect them.
        """
        sampler.terminate()
        sampler.wait(timeout=30)
        self.psql(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE application_name = '{SAMPLER_NAME}'"
        )

    def psql(self, query: str) -> str:
        result = self.compose(
            "exec", "-T", "postgres", "psql", "--username", "loopad", "--dbname", "loopad",
            "--tuples-only", "--no-align", "--command", query,
        )
        return result.stdout.strip()

    def api_answers_health(self, *, timeout_seconds: int = 5) -> bool:
        """Whether the API answers /health in time, asked from inside its own container."""
        probe = (
            "import urllib.request; "
            f"urllib.request.urlopen('http://127.0.0.1:8080/health', timeout={timeout_seconds}).read()"
        )
        try:
            result = subprocess.run(
                self._compose("exec", "-T", "decision-api", "python", "-c", probe),
                env=self._env(), capture_output=True, timeout=timeout_seconds + 20, check=False,
            )
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0

    def database_sessions(self) -> dict[str, int]:
        """Client sessions by state and wait type, such as 'active/Lock' or 'idle in transaction/Client'."""
        rows = self.psql(
            "SELECT state || '/' || coalesce(wait_event_type, '-'), count(*) "
            "FROM pg_stat_activity "
            f"WHERE backend_type = 'client backend' AND application_name NOT IN {HARNESS_SESSIONS} "
            "GROUP BY 1 ORDER BY 1"
        )
        return {key: int(count) for key, _, count in (row.partition("|") for row in rows.splitlines() if row)}

    def save_api_logs(self, *, log: str = "api.log", since: str | None = None) -> None:
        """Save the API container's log; since is an RFC 3339 time to start from."""
        arguments = ["logs", "--no-color"]
        if since is not None:
            arguments += ["--since", since]
        self.compose(*arguments, "decision-api", log=log)

    def api_container_state(self) -> dict[str, object]:
        """Whether the API container survived the run (restarts, OOM kill)."""
        container = self.compose("ps", "--all", "--quiet", "decision-api").stdout.strip()
        state = json.loads(
            run(
                ["docker", "inspect", "--format", "{{json .State}}", container],
                capture_output=True,
            ).stdout
        )
        restarts = run(
            ["docker", "inspect", "--format", "{{.RestartCount}}", container],
            capture_output=True,
        ).stdout.strip()
        return {
            "status": state.get("Status"),
            "oomKilled": state.get("OOMKilled"),
            "restartCount": int(restarts),
        }
