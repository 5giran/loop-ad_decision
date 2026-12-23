"""Run the concurrent duplicate run-creation experiment.

For each variant (a git ref of the API) and repetition: start a fresh stack
and seed one small promotion per concurrency level. For each level, the k6
scenario k6/duplicate-run-create.js fires that many identical run-creation
requests at one promotion at the same instant; afterwards the rows the burst
left behind are counted in PostgreSQL. A sampler records PostgreSQL client
connections for the whole run.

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
import time
from datetime import UTC, datetime
from pathlib import Path

import perf_stack

EXPERIMENT_ID = "concurrent-duplicate-runs-v1"
DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / EXPERIMENT_ID
LEVELS = (1, 10, 50, 200)
USERS_PER_PROMOTION = 300


def parse_variant(value: str) -> tuple[str, str]:
    name, separator, ref = value.partition("=")
    if not separator or not name or not ref:
        raise argparse.ArgumentTypeError("expected NAME=GIT_REF, for example after=main")
    return name, ref


def promotion_id(index: int) -> str:
    """The id scripts/demo/seed.py gives the index-th promotion (1-based)."""
    return "demo_promotion" if index == 1 else f"demo{index:04d}_promotion"


def level_order(levels: tuple[int, ...], repetition: int) -> list[int]:
    """Rotate the levels by repetition so no level always runs first or last."""
    shift = (repetition - 1) % len(levels)
    return [*levels[shift:], *levels[:shift]]


def count_rows(stack: perf_stack.Stack, promotion: str) -> dict[str, object]:
    """What one burst left in the database for its promotion."""
    runs = stack.psql(
        f"SELECT promotion_run_id FROM promotion_runs WHERE promotion_id = '{promotion}' ORDER BY 1"
    )
    return {
        "promotionRunIds": [line for line in runs.splitlines() if line],
        "adExperiments": int(
            stack.psql(f"SELECT count(*) FROM ad_experiments WHERE promotion_id = '{promotion}'")
        ),
        "runTargetBindings": int(
            stack.psql(
                "SELECT count(*) FROM promotion_run_target_bindings AS binding "
                "JOIN promotion_runs AS run USING (promotion_run_id) "
                f"WHERE run.promotion_id = '{promotion}'"
            )
        ),
    }


def run_once(
    *, variant: str, image: str, commit: str, repetition: int, levels: tuple[int, ...],
    run_dir: Path, gate_seconds: int,
) -> dict:
    stack = perf_stack.Stack(image=image, output_dir=run_dir)
    record: dict[str, object] = {
        "experiment": EXPERIMENT_ID,
        "variant": variant,
        "commit": commit,
        "image": image,
        "imageId": perf_stack.image_id(image),
        "repetition": repetition,
        "usersPerPromotion": USERS_PER_PROMOTION,
        "startedAt": datetime.now(UTC).isoformat(timespec="seconds"),
        "rounds": [],
    }
    sampler = None
    try:
        stack.up()
        record["seedSeconds"] = round(
            stack.seed(
                "--users", str(USERS_PER_PROMOTION),
                "--extra-promotions", str(len(levels) - 1),
                "--extra-users", str(USERS_PER_PROMOTION),
            ),
            2,
        )
        record["maxConnections"] = int(stack.psql("SHOW max_connections"))
        sampler = stack.start_connection_sampler()
        for position, level in enumerate(level_order(levels, repetition), start=1):
            promotion = promotion_id(position)
            started = time.time()
            exit_code = stack.k6(
                "duplicate-run-create.js",
                {"PROMOTION": promotion, "CONCURRENCY": str(level), "GATE_SECONDS": str(gate_seconds)},
                points=f"points-c{level:03d}.json",
                log=f"k6-c{level:03d}.log",
            )
            record["rounds"].append(
                {
                    "concurrency": level,
                    "position": position,
                    "promotion": promotion,
                    "k6ExitCode": exit_code,
                    "startedEpoch": round(started, 3),
                    "finishedEpoch": round(time.time(), 3),
                    "database": count_rows(stack, promotion),
                }
            )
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
    parser.add_argument("--levels", type=int, nargs="+", default=list(LEVELS),
                        help="concurrency levels; one promotion is seeded per level")
    parser.add_argument("--gate-seconds", type=int, default=5,
                        help="how long the virtual users get to start before the burst")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    levels = tuple(args.levels)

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
    failures = 0
    # Variants alternate within each repetition so that drift over the session
    # does not line up with one variant.
    for repetition in range(args.first_repetition, args.first_repetition + args.repetitions):
        for name, (tag, commit) in images.items():
            run_dir = args.output / f"{name}-{repetition:02d}"
            print(f"run {run_dir.name} ...", flush=True)
            record = run_once(
                variant=name, image=tag, commit=commit, repetition=repetition, levels=levels,
                run_dir=run_dir, gate_seconds=args.gate_seconds,
            )
            for entry in record["rounds"]:
                database = entry["database"]
                print(
                    f"  c={entry['concurrency']:<3d} {entry['promotion']}: k6 exit {entry['k6ExitCode']}, "
                    f"runs {len(database['promotionRunIds'])}, experiments {database['adExperiments']}, "
                    f"bindings {database['runTargetBindings']}",
                    flush=True,
                )
                failures += 0 if entry["k6ExitCode"] == 0 else 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
