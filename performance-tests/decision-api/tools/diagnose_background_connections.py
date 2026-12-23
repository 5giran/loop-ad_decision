"""List the PostgreSQL sessions the API opens while it serves no request.

This is a diagnosis, not a measurement, and nothing it records is used for a
verdict. The connection-pool experiment samples how many client connections
PostgreSQL has. Some of those are not opened by request handling at all: the
generation coordinator's workers poll the database on a timer, each with a
short-lived connection of its own. This tool shows them.

It starts a stack with the given pool size, turns on PostgreSQL's connection
and statement logging, restarts the API so that the pool's own sessions are
logged too, leaves the API alone for a while and then reads the log.

Writes, under the output directory: postgres.log, the raw log, and
background-connections.txt, the sessions the API opened outside its pool.

Example:
  python performance-tests/decision-api/tools/diagnose_background_connections.py --ref HEAD --pool-size 5
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import perf_stack

DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / "connection-pool-v1-diagnosis"
_PREFIX = re.compile(r"^[\w.-]+\s+\| ?")
_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+) UTC \[(\d+)\] LOG:\s+(.*)$")
_RECEIVED = re.compile(r"^connection received: host=(\S+)")
_AUTHORIZED = re.compile(r"^connection authorized: user=\S+ database=\S+(?: application_name=(\S+))?")
_STATEMENT = re.compile(r"^(?:statement|execute [^:]+): (.*)$")
_TRANSACTION_CONTROL = re.compile(r"^(BEGIN|COMMIT|ROLLBACK|START TRANSACTION)\b", re.IGNORECASE)
START_LIMIT_SECONDS = 120
# A statement is shown up to this many characters.
STATEMENT_LIMIT = 160


def parse_sessions(log: str) -> list[dict]:
    """The sessions in a PostgreSQL log written with log_connections, log_disconnections and log_statement.

    Each has the process id, the client host, the application_name it
    connected with (None if it gave none), when it was opened and closed
    (None if it was still open when the log ends) and its first statement
    that is not transaction control.
    """
    sessions: list[dict] = []
    current: dict[int, dict] = {}
    # The session whose statement the lines that follow continue, if any.
    continued: dict | None = None
    for raw in log.splitlines():
        text = _PREFIX.sub("", raw, count=1)
        if continued is not None and text.startswith("\t"):
            continued["statement"] = _shown(f"{continued['statement']} {text}")
            continue
        continued = None
        match = _LINE.match(text)
        if not match:
            continue
        moment = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=UTC).timestamp()
        pid, message = int(match.group(2)), match.group(3)
        received = _RECEIVED.match(message)
        if received:
            current[pid] = {
                "pid": pid, "host": received.group(1), "application": None,
                "opened": moment, "closed": None, "statement": None,
            }
            sessions.append(current[pid])
            continue
        session = current.get(pid)
        if session is None:
            continue
        authorized = _AUTHORIZED.match(message)
        statement = _STATEMENT.match(message)
        if authorized:
            session["application"] = authorized.group(1)
        elif statement:
            if session["statement"] is None and not _TRANSACTION_CONTROL.match(statement.group(1)):
                session["statement"] = _shown(statement.group(1))
                continued = session
        elif message.startswith("disconnection:"):
            session["closed"] = moment
            del current[pid]
    return sessions


def _shown(statement: str) -> str:
    """A statement on one line, cut short if it is long."""
    text = " ".join(statement.split())
    return text if len(text) <= STATEMENT_LIMIT else text[: STATEMENT_LIMIT - 3] + "..."


def background_sessions(sessions: list[dict], *, pool_name: str) -> list[dict]:
    """Sessions the API opened outside its pool. The harness's own psql sessions are local to the database."""
    return [item for item in sessions if item["host"] != "[local]" and item["application"] != pool_name]


def most_at_once(sessions: list[dict]) -> int:
    """The largest number of the sessions that were open at the same moment."""
    events = []
    for item in sessions:
        events.append((item["opened"], 1))
        if item["closed"] is not None:
            events.append((item["closed"], -1))
    open_now = most = 0
    # At the same moment a close is counted before an open.
    for _, change in sorted(events):
        open_now += change
        most = max(most, open_now)
    return most


def render(sessions: list[dict], *, pool_name: str, watched_seconds: float) -> str:
    background = background_sessions(sessions, pool_name=pool_name)
    pooled = [item for item in sessions if item["application"] == pool_name]
    lines = [
        f"watched: {watched_seconds:g} s with no request sent to the API",
        f"pool sessions opened: {len(pooled)}",
        f"background sessions opened: {len(background)}",
        f"most background sessions open at once: {most_at_once(background)}",
        "",
        "opened_at_s\tsession_ms\tapplication\tfirst_statement",
    ]
    start = min((item["opened"] for item in background), default=0.0)
    for item in background:
        length = "-" if item["closed"] is None else f"{(item['closed'] - item['opened']) * 1000:.0f}"
        lines.append(
            "\t".join(
                [f"{item['opened'] - start:.3f}", length, item["application"] or "-", item["statement"] or "-"]
            )
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", required=True, help="git ref of the API code to diagnose")
    parser.add_argument("--pool-size", type=int, default=5)
    parser.add_argument("--seconds", type=int, default=100, help="how long to leave the API alone")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    image, _ = perf_stack.build_image(args.ref)
    stack = perf_stack.Stack(image=image, output_dir=args.output, api_pool_size=args.pool_size)
    try:
        stack.up()
        for setting in ("log_connections = on", "log_disconnections = on", "log_statement = 'all'"):
            stack.psql(f"ALTER SYSTEM SET {setting}")
        stack.psql("SELECT pg_reload_conf()")
        stack.compose("restart", "decision-api")
        waited = 0
        while not stack.api_answers_health(timeout_seconds=5):
            waited += 1
            if waited >= START_LIMIT_SECONDS:
                raise RuntimeError("the API did not answer /health after the restart")
            time.sleep(1)
        time.sleep(args.seconds)
        stack.compose("logs", "--no-color", "postgres", log="postgres.log")
        report = render(
            parse_sessions((args.output / "postgres.log").read_text(errors="replace")),
            pool_name=perf_stack.POOL_SESSION_NAME,
            watched_seconds=args.seconds,
        )
        (args.output / "background-connections.txt").write_text(report)
        print(report)
    finally:
        stack.down()
    return 0


if __name__ == "__main__":
    sys.exit(main())
