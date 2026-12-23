"""Run the event-loop blocking experiment.

For each variant (a git ref of the API) and repetition: start a fresh stack,
seed one large promotion and one small probe promotion, then run the k6
scenario k6/event-loop-blocking.js. Raw output goes under the ignored
artifacts/ directory; analyze_event_loop_blocking.py turns it into evidence.

Example:
  python performance-tests/decision-api/tools/run_event_loop_blocking.py \\
      --variant before=main --variant after=HEAD --users 100000 --repetitions 5
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import perf_stack

EXPERIMENT_ID = "event-loop-blocking-v1"
DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / EXPERIMENT_ID
PROBE_USERS = 300


def parse_variant(value: str) -> tuple[str, str]:
    name, separator, ref = value.partition("=")
    if not separator or not name or not ref:
        raise argparse.ArgumentTypeError("expected NAME=GIT_REF, for example before=main")
    return name, ref


def run_once(*, variant: str, image: str, commit: str, users: int, run_dir: Path, k6_env: dict[str, str]) -> dict:
    stack = perf_stack.Stack(image=image, output_dir=run_dir)
    record: dict[str, object] = {
        "experiment": EXPERIMENT_ID,
        "variant": variant,
        "commit": commit,
        "image": image,
        "imageId": perf_stack.image_id(image),
        "users": users,
        "probeUsers": PROBE_USERS,
        "startedAt": datetime.now(UTC).isoformat(timespec="seconds"),
        "k6Env": k6_env,
    }
    try:
        stack.up()
        record["seedSeconds"] = round(
            stack.seed(
                "--users", str(users),
                "--extra-promotions", "1",
                "--extra-users", str(PROBE_USERS),
                "--fast-load",
            ),
            2,
        )
        started = time.monotonic()
        record["k6ExitCode"] = stack.k6("event-loop-blocking.js", k6_env)
        record["k6Seconds"] = round(time.monotonic() - started, 2)
        # What the batch left in the database, to confirm it really completed.
        record["database"] = {
            "promotionRuns": int(stack.psql("SELECT count(*) FROM promotion_runs")),
            "adExperimentUnits": int(stack.psql("SELECT count(*) FROM ad_experiment_units")),
            "userSegmentAssignments": int(stack.psql("SELECT count(*) FROM user_segment_assignments")),
        }
        record["apiContainer"] = stack.api_container_state()
        stack.save_api_logs()
    finally:
        record["finishedAt"] = datetime.now(UTC).isoformat(timespec="seconds")
        (run_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n")
        stack.down()
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--variant", type=parse_variant, action="append", required=True,
                        help="NAME=GIT_REF; repeat for each variant to compare")
    parser.add_argument("--users", type=int, default=100_000)
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--first-repetition", type=int, default=1,
                        help="number of the first repetition, to add runs to an existing set")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--health-rate", type=int, default=10)
    parser.add_argument("--probe-rate", type=int, default=1)
    parser.add_argument("--max-stall-seconds", type=int, default=300,
                        help="longest stall the probes are sized for (VUs are allocated up front)")
    parser.add_argument("--baseline-seconds", type=int, default=15)
    parser.add_argument("--tail-seconds", type=int, default=15)
    args = parser.parse_args()

    images = {}
    for name, ref in args.variant:
        tag, commit = perf_stack.build_image(ref)
        images[name] = (tag, commit)
        print(f"built {name}: {ref} -> {commit[:12]} as {tag}", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "environment.json").write_text(
        json.dumps(perf_stack.environment(), indent=2) + "\n"
    )
    k6_env = {
        "HEALTH_RATE": str(args.health_rate),
        "PROBE_RATE": str(args.probe_rate),
        "MAX_STALL_SECONDS": str(args.max_stall_seconds),
        "BASELINE_SECONDS": str(args.baseline_seconds),
        "TAIL_SECONDS": str(args.tail_seconds),
    }
    failures = 0
    # Variants alternate within each repetition so that drift over the session
    # (thermal state, caches) does not line up with one variant.
    for repetition in range(args.first_repetition, args.first_repetition + args.repetitions):
        for name, (tag, commit) in images.items():
            run_dir = args.output / f"{name}-{repetition:02d}"
            print(f"run {run_dir.name} ...", flush=True)
            record = run_once(
                variant=name, image=tag, commit=commit, users=args.users,
                run_dir=run_dir, k6_env=k6_env,
            )
            ok = record.get("k6ExitCode") == perf_stack.K6_ABORTED_BY_SCRIPT
            failures += 0 if ok else 1
            print(
                f"  seed {record.get('seedSeconds')}s, k6 {record.get('k6Seconds')}s, "
                f"exit {record.get('k6ExitCode')}, db {record.get('database')}",
                flush=True,
            )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
