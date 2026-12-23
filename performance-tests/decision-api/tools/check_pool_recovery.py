"""Check the first request after PostgreSQL ended every session of the API's connection pool.

A database restart or failover ends all pooled sessions at once. This check
makes that happen on a disposable stack: while the API is idle it ends every
pool session with pg_terminate_backend, then sends one run-creation request
and records its status and how long it took, and a second request after it.

Each variant gets one stack. A trial starts only when the pool holds its full
number of sessions again, so the trials on a stack do not depend on each
other.

Raw output goes under the ignored artifacts/ directory.

Example:
  python performance-tests/decision-api/tools/check_pool_recovery.py \\
      --variant before=main --variant after=HEAD --trials 5
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

import perf_stack

CHECK_ID = "pool-recovery-check"
DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / CHECK_ID
USERS = 300
POOL_SIZE = 5
PROMOTION = "demo_promotion"
COLUMNS = (
    "variant", "commit", "trial", "dropped_sessions",
    "first_status", "first_seconds", "next_status", "next_seconds",
)

_POOL_SESSIONS = f"FROM pg_stat_activity WHERE application_name = '{perf_stack.POOL_SESSION_NAME}'"
# Runs inside the API container, so the time is the request's own and not
# that of starting a process through Docker.
_PROBE = f"""
import json, time, urllib.error, urllib.request
body = json.dumps({{
    "analysis_id": "demo_analysis",
    "generation_id": "demo_generation",
    "segment_ids": ["demo_segment_a", "demo_segment_b"],
    "loop_count": 1,
}}).encode()
request = urllib.request.Request(
    "http://127.0.0.1:8080/decision/v1/promotions/{PROMOTION}/runs",
    data=body, headers={{"Content-Type": "application/json"}},
)
started = time.monotonic()
try:
    with urllib.request.urlopen(request, timeout=120) as response:
        status = response.status
except urllib.error.HTTPError as error:
    status = error.code
print(json.dumps({{"status": status, "seconds": round(time.monotonic() - started, 3)}}))
"""


class CheckError(Exception):
    """The stack was not in the state a trial needs; what was timed would mean nothing."""


def parse_variant(value: str) -> tuple[str, str]:
    name, separator, ref = value.partition("=")
    if not separator or not name or not ref:
        raise argparse.ArgumentTypeError("expected NAME=GIT_REF, for example after=HEAD")
    return name, ref


def probe(stack) -> dict[str, object]:
    """Send one run-creation request; its HTTP status and seconds."""
    output = stack.compose("exec", "-T", "decision-api", "python", "-c", _PROBE).stdout
    return json.loads(output.strip().splitlines()[-1])


def wait_for_pool(stack, *, pool_size: int, sleep: Callable[[float], None], attempts: int = 120) -> None:
    count = 0
    for _ in range(attempts):
        count = int(stack.psql(f"SELECT count(*) {_POOL_SESSIONS}"))
        if count == pool_size:
            return
        sleep(0.5)
    raise CheckError(f"the API holds {count} of {pool_size} pool sessions; not starting a trial")


def run_trial(stack, *, pool_size: int = POOL_SIZE, sleep: Callable[[float], None] = time.sleep) -> dict[str, object]:
    wait_for_pool(stack, pool_size=pool_size, sleep=sleep)
    dropped = int(
        stack.psql(
            f"SELECT count(*) FROM (SELECT pg_terminate_backend(pid) AS ended {_POOL_SESSIONS}) AS dropped WHERE ended"
        )
    )
    if dropped != pool_size:
        raise CheckError(f"dropped {dropped} of {pool_size} pool sessions; the trial is not a full disconnect")
    first = probe(stack)
    following = probe(stack)
    return {
        "dropped_sessions": dropped,
        "first_status": first["status"],
        "first_seconds": first["seconds"],
        "next_status": following["status"],
        "next_seconds": following["seconds"],
    }


def summarize(trials: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    summary: dict[str, dict[str, object]] = {}
    for variant in dict.fromkeys(str(trial["variant"]) for trial in trials):
        rows = [trial for trial in trials if trial["variant"] == variant]
        seconds = [float(row["first_seconds"]) for row in rows]
        summary[variant] = {
            "trials": len(rows),
            "firstAnswered200": sum(int(row["first_status"]) == 200 for row in rows),
            "firstSecondsMedian": round(statistics.median(seconds), 3),
            "firstSecondsMin": min(seconds),
            "firstSecondsMax": max(seconds),
            "nextAnswered200": sum(int(row["next_status"]) == 200 for row in rows),
        }
    return summary


def run_variant(*, name: str, image: str, commit: str, trials: int, run_dir: Path) -> list[dict[str, object]]:
    stack = perf_stack.Stack(image=image, output_dir=run_dir, api_pool_size=POOL_SIZE)
    rows: list[dict[str, object]] = []
    try:
        stack.up()
        stack.seed("--users", str(USERS))
        created = probe(stack)
        if created["status"] != 200:
            raise CheckError(f"the run could not be created before the trials: {created}")
        for trial in range(1, trials + 1):
            row = {"variant": name, "commit": commit[:12], "trial": trial} | run_trial(stack)
            rows.append(row)
            print(
                f"  {name} trial {trial}: first request {row['first_status']} in {row['first_seconds']} s, "
                f"next {row['next_status']} in {row['next_seconds']} s",
                flush=True,
            )
        stack.save_api_logs()
    finally:
        stack.down()
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--variant", type=parse_variant, action="append", required=True,
                        help="NAME=GIT_REF; repeat for each variant to compare")
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    harness = perf_stack.harness_commit()
    images = {}
    for name, ref in args.variant:
        tag, commit = perf_stack.build_image(ref)
        images[name] = (tag, commit)
        print(f"built {name}: {ref} -> {commit[:12]} as {tag}", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "environment.json").write_text(
        json.dumps(perf_stack.environment() | {"harnessCommit": harness}, indent=2) + "\n"
    )
    rows: list[dict[str, object]] = []
    for name, (tag, commit) in images.items():
        rows += run_variant(name=name, image=tag, commit=commit, trials=args.trials, run_dir=args.output / name)

    with (args.output / "trials.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    result = {
        "check": CHECK_ID,
        "recordedAt": datetime.now(UTC).isoformat(timespec="seconds"),
        "harnessCommit": harness,
        "poolSize": POOL_SIZE,
        "users": USERS,
        "variants": summarize(rows),
    }
    (args.output / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["variants"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
