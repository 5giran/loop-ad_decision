"""Run the concurrent duplicate run-creation experiment.

One round is one burst: a fresh stack is started and seeded with one small
promotion, then the k6 scenario k6/duplicate-run-create.js fires N identical
run-creation requests at that promotion at the same instant. After the burst
the runner records whether the API still answers /health, what the PostgreSQL
sessions are doing, and which rows the burst left behind. A sampler records
PostgreSQL client connections throughout.

Every round gets its own stack, because a round that leaves the API stuck
must not affect the next one.

Raw output goes under the ignored artifacts/ directory;
analyze_duplicate_run_create.py turns it into evidence.

Example:
  python performance-tests/decision-api/tools/run_duplicate_run_create.py \\
      --variant before=a9ea3e0 --variant after=main --repetitions 5
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import perf_stack

EXPERIMENT_ID = "concurrent-duplicate-runs-v1"
DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / EXPERIMENT_ID
LEVELS = (1, 10, 50, 200)
USERS = 300
PROMOTION = "demo_promotion"


def parse_variant(value: str) -> tuple[str, str]:
    name, separator, ref = value.partition("=")
    if not separator or not name or not ref:
        raise argparse.ArgumentTypeError("expected NAME=GIT_REF, for example after=main")
    return name, ref


def count_rows(stack: perf_stack.Stack) -> dict[str, object]:
    """What the burst left in the database for its promotion."""
    runs = stack.psql(
        f"SELECT promotion_run_id FROM promotion_runs WHERE promotion_id = '{PROMOTION}' ORDER BY 1"
    )
    return {
        "promotionRunIds": [line for line in runs.splitlines() if line],
        "adExperiments": int(
            stack.psql(f"SELECT count(*) FROM ad_experiments WHERE promotion_id = '{PROMOTION}'")
        ),
        "runTargetBindings": int(
            stack.psql(
                "SELECT count(*) FROM promotion_run_target_bindings AS binding "
                "JOIN promotion_runs AS run USING (promotion_run_id) "
                f"WHERE run.promotion_id = '{PROMOTION}'"
            )
        ),
    }


def run_once(
    *, variant: str, image: str, commit: str, concurrency: int, repetition: int, run_dir: Path,
    k6_env: dict[str, str],
) -> dict:
    stack = perf_stack.Stack(image=image, output_dir=run_dir)
    record: dict[str, object] = {
        "experiment": EXPERIMENT_ID,
        "variant": variant,
        "commit": commit,
        "image": image,
        "imageId": perf_stack.image_id(image),
        "concurrency": concurrency,
        "repetition": repetition,
        "users": USERS,
        "promotion": PROMOTION,
        "k6Env": k6_env,
        "startedAt": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    sampler = None
    try:
        stack.up()
        record["seedSeconds"] = round(stack.seed("--users", str(USERS)), 2)
        record["maxConnections"] = int(stack.psql("SHOW max_connections"))
        sampler = stack.start_connection_sampler()
        record["k6ExitCode"] = stack.k6(
            "duplicate-run-create.js",
            k6_env | {"PROMOTION": PROMOTION, "CONCURRENCY": str(concurrency)},
        )
        # Asked before anything else, while the state the burst left is intact.
        record["healthAfterBurst"] = stack.api_answers_health(timeout_seconds=5)
        record["sessionsAfterBurst"] = stack.database_sessions()
        record["database"] = count_rows(stack)
        record["apiContainer"] = stack.api_container_state()
        stack.save_api_logs()
    finally:
        if sampler is not None:
            sampler.terminate()
            sampler.wait(timeout=30)
        record["finishedAt"] = datetime.now(UTC).isoformat(timespec="seconds")
        (run_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n")
        stack.down()
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--variant", type=parse_variant, action="append", required=True,
                        help="NAME=GIT_REF; repeat for each variant to compare")
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--first-repetition", type=int, default=1,
                        help="number of the first repetition, to add runs to an existing set")
    parser.add_argument("--levels", type=int, nargs="+", default=list(LEVELS), help="concurrency levels")
    parser.add_argument("--gate-seconds", type=int, default=5,
                        help="how long the virtual users get to start before the burst")
    parser.add_argument("--request-timeout-seconds", type=int, default=120,
                        help="a request unanswered for this long is recorded as no response")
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
    k6_env = {
        "GATE_SECONDS": str(args.gate_seconds),
        "REQUEST_TIMEOUT_SECONDS": str(args.request_timeout_seconds),
    }
    # Levels and variants interleave within each repetition so that drift over
    # the session does not line up with one cell.
    for repetition in range(args.first_repetition, args.first_repetition + args.repetitions):
        for concurrency in args.levels:
            for name, (tag, commit) in images.items():
                run_dir = args.output / f"{name}-c{concurrency:03d}-{repetition:02d}"
                print(f"run {run_dir.name} ...", flush=True)
                record = run_once(
                    variant=name, image=tag, commit=commit, concurrency=concurrency,
                    repetition=repetition, run_dir=run_dir, k6_env=k6_env,
                )
                database = record.get("database", {})
                print(
                    f"  k6 exit {record.get('k6ExitCode')}, health after burst "
                    f"{record.get('healthAfterBurst')}, runs {len(database.get('promotionRunIds', []))}, "
                    f"experiments {database.get('adExperiments')}, "
                    f"bindings {database.get('runTargetBindings')}, sessions {record.get('sessionsAfterBurst')}",
                    flush=True,
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
