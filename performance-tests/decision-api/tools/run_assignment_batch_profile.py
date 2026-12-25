"""Run the assignment-batch profiling experiment.

One run is one fresh stack with the API's stage timers attached
(compose.profile.yml). The stack is seeded with one promotion whose audience
has the given number of users, and the k6 scenario k6/batch-profile.js sends
the batch once: run creation, then the assignment build. Nothing else is
sent to the API during the batch.

The build's response is sent before its transaction commits, so the runner
waits for the API to finish writing both request profiles before it reads
what the batch left in the database.

The seed is followed by ANALYZE, so every run starts with planner statistics
that describe the seeded tables.

A variant written NAME=GIT_REF,timers=off runs the same batch on the plain
server. Comparing it with the timed runs shows what the timers cost.

Raw output goes under the ignored artifacts/ directory;
analyze_assignment_batch_profile.py turns it into evidence.

Example:
  python performance-tests/decision-api/tools/run_assignment_batch_profile.py \\
      --variant current=HEAD --users 100000 500000 1000000 --repetitions 5
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

import perf_stack

EXPERIMENT_ID = "assignment-batch-profile-v1"
DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / EXPERIMENT_ID
SIZES = (100_000, 500_000, 1_000_000)
# Run creation and the assignment build.
BATCH_REQUESTS = 2
# How long the API may take to finish (commit) after k6 has its last response.
FINISH_LIMIT_SECONDS = 3600


@dataclass(frozen=True)
class Variant:
    name: str
    ref: str
    # False runs the plain server, without the stage timers.
    timers: bool = True


def parse_variant(value: str) -> Variant:
    name, separator, rest = value.partition("=")
    ref, _, option = rest.partition(",")
    timers = {"": True, "timers=on": True, "timers=off": False}.get(option)
    if not separator or not name or not ref or timers is None:
        raise argparse.ArgumentTypeError(
            "expected NAME=GIT_REF or NAME=GIT_REF,timers=off, for example current=HEAD"
        )
    return Variant(name, ref, timers=timers)


def plan(variants: list[Variant], *, sizes: tuple[int, ...], repetition: int) -> list[tuple[Variant, int]]:
    """One repetition: every size from the smallest, the variants one further along each time."""
    shift = (repetition - 1) % len(variants)
    rotated = variants[shift:] + variants[:shift]
    return [(variant, users) for users in sorted(sizes) for variant in rotated]


def run_name(variant: Variant, *, users: int, repetition: int) -> str:
    return f"{variant.name}-u{users:07d}-{repetition:02d}"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def wait_for_profiles(
    profiles: Path,
    *,
    expected: int,
    is_running: Callable[[], bool],
    limit_seconds: float,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """Wait until the API has written a profile for every request of the batch.

    A profile is written when its request has finished everything, including
    a commit made after the response. Stops early if the API container died.
    """
    waited = 0.0
    while True:
        written = len(profiles.read_text().splitlines()) if profiles.is_file() else 0
        if written >= expected:
            return {"profiles": written, "waitedSeconds": waited, "complete": True}
        if waited >= limit_seconds or not is_running():
            return {"profiles": written, "waitedSeconds": waited, "complete": False}
        sleep(1.0)
        waited += 1.0


def wait_for_database(
    sessions: Callable[[], dict[str, int]],
    *,
    is_running: Callable[[], bool],
    limit_seconds: float,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """Without timers: wait until no database session of the API is in the middle of work.

    sessions returns the API's sessions by state, as Stack.database_sessions does.
    """
    waited = 0.0
    while True:
        if all(state.startswith("idle/") for state in sessions()):
            return {"profiles": None, "waitedSeconds": waited, "complete": True}
        if waited >= limit_seconds or not is_running():
            return {"profiles": None, "waitedSeconds": waited, "complete": False}
        sleep(1.0)
        waited += 1.0


def database_summary(stack) -> dict[str, object]:
    """What the batch left behind: row counts, and who was assigned what.

    The fingerprints leave out generated ids and timestamps, so two runs
    that assigned the same users to the same segments and arms agree.
    """
    return {
        "promotionRuns": int(stack.psql("SELECT count(*) FROM promotion_runs")),
        "adExperimentUnits": int(stack.psql("SELECT count(*) FROM ad_experiment_units")),
        "userSegmentAssignments": int(stack.psql("SELECT count(*) FROM user_segment_assignments")),
        "adExperimentUnitsFingerprint": stack.psql(
            "SELECT md5(coalesce(string_agg(user_id || '|' || segment_id || '|' || arm, ',' "
            "ORDER BY user_id), '')) FROM ad_experiment_units"
        ),
        "userSegmentAssignmentsFingerprint": stack.psql(
            "SELECT md5(coalesce(string_agg(user_id || '|' || segment_id, ',' "
            "ORDER BY user_id), '')) FROM user_segment_assignments"
        ),
    }


STATISTICS = ("analyzed", "none")


def prepare_database(stack, *, users: int, statistics: str = "analyzed") -> dict[str, object]:
    """Seed one promotion with the given audience and settle the planner statistics.

    A freshly seeded table has no statistics until autovacuum analyzes it,
    and when that happens differs from run to run. The plans of the batch
    depend on it. Every measured run therefore analyzes right after the
    seed. "none" skips that; only a diagnosis uses it, to look at the other
    state.
    """
    if statistics not in STATISTICS:
        raise ValueError(f"statistics must be one of {STATISTICS}, not {statistics!r}")
    seconds = stack.seed("--users", str(users), "--fast-load")
    if statistics == "analyzed":
        stack.psql("ANALYZE")
    return {"seedSeconds": round(seconds, 2), "statistics": statistics}


def run_once(*, variant: Variant, image: str, commit: str, users: int, repetition: int, run_dir: Path) -> dict:
    stack = perf_stack.Stack(image=image, output_dir=run_dir, profiled=variant.timers)
    record: dict[str, object] = {
        "experiment": EXPERIMENT_ID,
        "variant": variant.name,
        "timers": variant.timers,
        "commit": commit,
        "image": image,
        "imageId": perf_stack.image_id(image),
        "users": users,
        "repetition": repetition,
        "startedAt": now(),
    }
    try:
        stack.up()
        record.update(prepare_database(stack, users=users))
        wal_before = stack.psql("SELECT pg_current_wal_lsn()")
        started = time.monotonic()
        record["k6ExitCode"] = stack.k6("batch-profile.js", {})
        record["k6Seconds"] = round(time.monotonic() - started, 2)
        def is_running() -> bool:
            return stack.api_container_state()["status"] == "running"

        if variant.timers:
            record["finish"] = wait_for_profiles(
                run_dir / "requests.jsonl",
                expected=BATCH_REQUESTS,
                is_running=is_running,
                limit_seconds=FINISH_LIMIT_SECONDS,
            )
        else:
            record["finish"] = wait_for_database(
                stack.database_sessions, is_running=is_running, limit_seconds=FINISH_LIMIT_SECONDS
            )
        record["batchSeconds"] = round(time.monotonic() - started, 2)
        record["apiContainer"] = stack.api_container_state()
        record["walBytes"] = int(
            stack.psql(f"SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), '{wal_before}')::bigint")
        )
        record["database"] = database_summary(stack)
        stack.save_api_logs()
    finally:
        record["finishedAt"] = now()
        (run_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n")
        stack.down()
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--variant", type=parse_variant, action="append", required=True,
                        help="NAME=GIT_REF[,timers=off]; repeat to compare, for example before=main after=HEAD")
    parser.add_argument("--users", type=int, nargs="+", default=list(SIZES),
                        help="audience sizes; a run is made for each")
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--first-repetition", type=int, default=1,
                        help="number of the first repetition, to add runs to an existing set")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    harness = perf_stack.harness_commit()
    images = {}
    for variant in args.variant:
        tag, commit = perf_stack.build_image(variant.ref)
        images[variant.name] = (tag, commit)
        print(f"built {variant.name}: {variant.ref} -> {commit[:12]} as {tag}", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "environment.json").write_text(
        json.dumps(perf_stack.environment() | {"harnessCommit": harness}, indent=2) + "\n"
    )
    for repetition in range(args.first_repetition, args.first_repetition + args.repetitions):
        for variant, users in plan(args.variant, sizes=tuple(args.users), repetition=repetition):
            tag, commit = images[variant.name]
            run_dir = args.output / run_name(variant, users=users, repetition=repetition)
            print(f"run {run_dir.name} ...", flush=True)
            record = run_once(
                variant=variant, image=tag, commit=commit, users=users,
                repetition=repetition, run_dir=run_dir,
            )
            print(
                f"  seed {record.get('seedSeconds')}s, batch {record.get('batchSeconds')}s, "
                f"k6 exit {record.get('k6ExitCode')}, api {record.get('apiContainer')}, "
                f"db {record.get('database')}",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
