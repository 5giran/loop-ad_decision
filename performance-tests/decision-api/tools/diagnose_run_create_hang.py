"""Capture what the API is doing when it stops answering after a duplicate burst.

This is a diagnosis, not a measurement, and nothing it records is used for a
verdict. It starts one stack on the given commit, fires one burst of identical
run-creation requests with k6/duplicate-run-create.js and, if the API then
fails to answer /health, writes hang-diagnosis.txt with:

  - every PostgreSQL client session that is not idle: its state, what it
    waits for, which session blocks it, and its current or last statement
  - the Python stack of every thread of the API process (py-spy dump)

A burst does not always leave the API stuck, so the tool retries on a fresh
stack up to --attempts times.

py-spy is installed into the running API container for the dump; the image
that the experiment measures is not changed.

Example:
  python performance-tests/decision-api/tools/diagnose_run_create_hang.py --ref a9ea3e0
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import perf_stack

DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / "concurrent-duplicate-runs-v1-diagnosis"
PROMOTION = "demo_promotion"
SESSIONS_QUERY = (
    "SELECT pid, state, coalesce(wait_event_type || ':' || wait_event, '-') AS waiting_for, "
    "pg_blocking_pids(pid) AS blocked_by, "
    "regexp_replace(left(query, 110), '\\s+', ' ', 'g') AS current_or_last_statement "
    "FROM pg_stat_activity "
    "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() "
    "AND application_name <> 'psql' AND state <> 'idle' ORDER BY state, pid"
)


def sessions(stack: perf_stack.Stack) -> str:
    """The non-idle sessions as an aligned table."""
    return stack.compose(
        "exec", "-T", "postgres", "psql", "--username", "loopad", "--dbname", "loopad",
        "--command", SESSIONS_QUERY,
    ).stdout.strip()


def thread_stacks(stack: perf_stack.Stack) -> tuple[str, str]:
    """py-spy's version and its dump of the API process (PID 1 of the container)."""
    command = (
        "pip install --quiet --disable-pip-version-check --root-user-action=ignore py-spy >/dev/null 2>&1 "
        "&& py-spy --version && py-spy dump --pid 1"
    )
    result = subprocess.run(
        stack._compose("exec", "-T", "--privileged", "--user", "root", "decision-api", "sh", "-c", command),
        env=stack._env(), capture_output=True, text=True, timeout=300, check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"py-spy failed:\n{result.stdout}\n{result.stderr}")
    version, _, dump = result.stdout.partition("\n")
    return version.strip(), dump.strip()


def attempt(*, image: str, concurrency: int, request_timeout_seconds: int, work_dir: Path) -> tuple[str, str, str] | None:
    """One burst on a fresh stack; the sessions, py-spy version and stacks if the API got stuck."""
    stack = perf_stack.Stack(image=image, output_dir=work_dir)
    try:
        stack.up()
        stack.seed("--users", "300")
        stack.k6(
            "duplicate-run-create.js",
            {
                "PROMOTION": PROMOTION,
                "CONCURRENCY": str(concurrency),
                "REQUEST_TIMEOUT_SECONDS": str(request_timeout_seconds),
            },
        )
        if stack.api_answers_health(timeout_seconds=5):
            return None
        table = sessions(stack)
        version, dump = thread_stacks(stack)
        return table, version, dump
    finally:
        stack.down()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", required=True, help="git ref of the API code to diagnose")
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--attempts", type=int, default=5)
    parser.add_argument("--request-timeout-seconds", type=int, default=20,
                        help="how long k6 waits before giving up on the burst")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    image, commit = perf_stack.build_image(args.ref)
    args.output.mkdir(parents=True, exist_ok=True)
    for number in range(1, args.attempts + 1):
        print(f"attempt {number} ...", flush=True)
        captured = attempt(
            image=image, concurrency=args.concurrency,
            request_timeout_seconds=args.request_timeout_seconds,
            work_dir=args.output / f"attempt-{number:02d}",
        )
        if captured is None:
            print("  the API still answers /health; nothing to diagnose", flush=True)
            continue
        table, version, dump = captured
        report = args.output / "hang-diagnosis.txt"
        report.write_text(
            "\n".join(
                [
                    "Diagnosis of an API that stopped answering after a burst of identical run-creation requests.",
                    "Captured once, outside the measured runs. Not used for any verdict.",
                    "",
                    f"captured at : {datetime.now(UTC).isoformat(timespec='seconds')}",
                    f"API commit  : {commit}",
                    f"burst       : {args.concurrency} identical requests (k6/duplicate-run-create.js)",
                    f"attempt     : {number} of at most {args.attempts}",
                    "observed    : /health did not answer within 5 s after the burst",
                    "",
                    "== PostgreSQL client sessions that are not idle ==",
                    "",
                    table,
                    "",
                    f"== Python stacks of the API process ({version}; py-spy dump --pid 1) ==",
                    "",
                    dump,
                    "",
                ]
            )
        )
        print(f"  wrote {report}", flush=True)
        return 0
    print("the API never got stuck; no diagnosis written", flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
