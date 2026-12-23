"""Run the connection-pool experiment.

One run is one fresh stack for one variant: the stack is started, seeded with
one small promotion per virtual user and prepared (a run and its assignments
for every promotion). Then the k6 scenario k6/sustained-load.js is run once
per cell, a cell being one endpoint at one number of virtual users. A sampler
records PostgreSQL client connections during each cell.

Before each cell the runner waits until the API answers /health and no
database session is in the middle of work, so a cell does not inherit load
from the one before it. If that does not happen within the limit, the stack
is replaced by a fresh one and the replacement is recorded.

A variant is an API image built from a git commit plus, optionally, the pool
size the API is started with.

Raw output goes under the ignored artifacts/ directory;
analyze_connection_pool.py turns it into evidence.

Example:
  python performance-tests/decision-api/tools/run_connection_pool.py \\
      --variant baseline=main --variant pool-10=HEAD,pool=10 --repetitions 5
"""
from __future__ import annotations

import argparse
import gzip
import json
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import perf_stack

EXPERIMENT_ID = "connection-pool-v1"
DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / EXPERIMENT_ID
LEVELS = (10, 50, 100, 200)
ENDPOINTS = ("run_create", "evaluate")
USERS_PER_PROMOTION = 300
IDLE_LIMIT_SECONDS = 60


@dataclass(frozen=True)
class Variant:
    name: str
    ref: str
    pool_size: int | None


def parse_variant(value: str) -> Variant:
    """NAME=GIT_REF or NAME=GIT_REF,pool=SIZE."""
    name, separator, rest = value.partition("=")
    ref, comma, option = rest.partition(",")
    if not separator or not name or not ref:
        raise argparse.ArgumentTypeError("expected NAME=GIT_REF[,pool=SIZE], for example pool-10=HEAD,pool=10")
    pool_size = None
    if comma:
        key, _, size = option.partition("=")
        if key != "pool" or not size.isdigit():
            raise argparse.ArgumentTypeError(f"expected pool=SIZE with a size of 0 or more, got {option!r}")
        pool_size = int(size)
    return Variant(name, ref, pool_size)


def order_for(variants: list, *, repetition: int) -> list:
    """The variants, starting one further along in each repetition."""
    shift = (repetition - 1) % len(variants)
    return variants[shift:] + variants[:shift]


def cells(endpoints: tuple[str, ...], levels: tuple[int, ...]) -> list[tuple[str, int]]:
    return [(endpoint, level) for endpoint in endpoints for level in sorted(levels)]


def busy_sessions(sessions: dict[str, int]) -> dict[str, int]:
    """The sessions that are in the middle of work; idle pool connections are not."""
    return {state: count for state, count in sessions.items() if not state.startswith("idle/")}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def wait_until_idle(stack: perf_stack.Stack) -> dict[str, object]:
    """Wait for the API to answer /health with no database work in progress."""
    started = time.monotonic()
    while True:
        healthy = stack.api_answers_health(timeout_seconds=5)
        sessions = stack.database_sessions() if healthy else {}
        waited = round(time.monotonic() - started, 1)
        if healthy and not busy_sessions(sessions):
            return {"idle": True, "waitedSeconds": waited}
        if waited >= IDLE_LIMIT_SECONDS:
            return {"idle": False, "waitedSeconds": waited, "healthy": healthy, "sessions": sessions}
        time.sleep(1)


def start_stack(stack: perf_stack.Stack, *, promotions: int) -> dict[str, object]:
    stack.up()
    seed_seconds = stack.seed(
        "--users", str(USERS_PER_PROMOTION),
        "--extra-promotions", str(promotions - 1),
        "--extra-users", str(USERS_PER_PROMOTION),
    )
    started = time.monotonic()
    exit_code = stack.k6(
        "prepare-runs.js", {"PROMOTIONS": str(promotions)}, points="prepare-points.json", log="prepare.log"
    )
    (stack.output_dir / "prepare-points.json").unlink(missing_ok=True)
    if exit_code != 0:
        raise RuntimeError(f"preparing the promotions failed (k6 exit {exit_code}); see prepare.log")
    return {
        "seedSeconds": round(seed_seconds, 2),
        "prepareSeconds": round(time.monotonic() - started, 2),
        "maxConnections": int(stack.psql("SHOW max_connections")),
    }


def run_cell(
    stack: perf_stack.Stack, *, endpoint: str, vus: int, k6_env: dict[str, str]
) -> dict[str, object]:
    name = f"{endpoint}-c{vus:03d}"
    cell: dict[str, object] = {"endpoint": endpoint, "vus": vus, "name": name}
    sampler = stack.start_connection_sampler(log=f"connections-{name}.log", pool_sessions=True)
    started_at = now()
    cell["startedAt"] = started_at
    try:
        cell["k6ExitCode"] = stack.k6(
            "sustained-load.js",
            k6_env | {"ENDPOINT": endpoint, "VUS": str(vus)},
            points=f"points-{name}.json",
            log=f"k6-{name}.log",
        )
    finally:
        stack.stop_connection_sampler(sampler)
    cell["finishedAt"] = now()
    stack.save_api_logs(log=f"api-{name}.log", since=started_at.replace("+00:00", "Z"))
    cell["apiContainer"] = stack.api_container_state()
    # The raw points are several megabytes of repetitive JSON per cell.
    points = stack.output_dir / f"points-{name}.json"
    with points.open("rb") as source, gzip.open(f"{points}.gz", "wb") as target:
        shutil.copyfileobj(source, target)
    points.unlink()
    return cell


def run_once(
    *, variant: Variant, image: str, commit: str, repetition: int, run_dir: Path,
    plan: list[tuple[str, int]], k6_env: dict[str, str],
) -> dict:
    stack = perf_stack.Stack(image=image, output_dir=run_dir, api_pool_size=variant.pool_size)
    promotions = max(vus for _, vus in plan)
    record: dict[str, object] = {
        "experiment": EXPERIMENT_ID,
        "variant": variant.name,
        "commit": commit,
        "image": image,
        "imageId": perf_stack.image_id(image),
        "poolSize": variant.pool_size,
        "repetition": repetition,
        "promotions": promotions,
        "usersPerPromotion": USERS_PER_PROMOTION,
        "k6Env": k6_env,
        "startedAt": now(),
        "stackStarts": [],
        "cells": [],
    }
    try:
        record["stackStarts"].append(start_stack(stack, promotions=promotions))
        for endpoint, vus in plan:
            idle = wait_until_idle(stack)
            if not idle["idle"]:
                # The previous cell left work behind. Start over on a clean stack.
                stack.save_api_logs(log=f"api-before-restart-{endpoint}-c{vus:03d}.log")
                record["stackStarts"].append(
                    start_stack(stack, promotions=promotions) | {"before": f"{endpoint}-c{vus:03d}", "reason": idle}
                )
                idle = wait_until_idle(stack) | {"afterRestart": True}
            cell = run_cell(stack, endpoint=endpoint, vus=vus, k6_env=k6_env)
            cell["idleBefore"] = idle
            record["cells"].append(cell)
            print(f"    {cell['name']}: k6 exit {cell['k6ExitCode']}, idle wait {idle['waitedSeconds']}s", flush=True)
    finally:
        record["finishedAt"] = now()
        (run_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n")
        stack.down()
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--variant", type=parse_variant, action="append", required=True,
                        help="NAME=GIT_REF[,pool=SIZE]; repeat for each variant to compare")
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--first-repetition", type=int, default=1,
                        help="number of the first repetition, to add runs to an existing set")
    parser.add_argument("--levels", type=int, nargs="+", default=list(LEVELS), help="virtual users per cell")
    parser.add_argument("--endpoints", nargs="+", choices=ENDPOINTS, default=list(ENDPOINTS))
    parser.add_argument("--duration-seconds", type=int, default=30, help="length of each cell")
    parser.add_argument("--request-timeout-seconds", type=int, default=60,
                        help="a request unanswered for this long is recorded as no response")
    parser.add_argument("--health-rate", type=int, default=10, help="/health probes per second")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    harness = perf_stack.harness_commit()
    images = {}
    for variant in args.variant:
        tag, commit = perf_stack.build_image(variant.ref)
        images[variant.name] = (tag, commit)
        print(f"built {variant.name}: {variant.ref} -> {commit[:12]} as {tag}, pool {variant.pool_size}", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "environment.json").write_text(
        json.dumps(perf_stack.environment() | {"harnessCommit": harness}, indent=2) + "\n"
    )
    k6_env = {
        "DURATION_SECONDS": str(args.duration_seconds),
        "REQUEST_TIMEOUT_SECONDS": str(args.request_timeout_seconds),
        "HEALTH_RATE": str(args.health_rate),
    }
    plan = cells(tuple(args.endpoints), tuple(args.levels))
    for repetition in range(args.first_repetition, args.first_repetition + args.repetitions):
        for variant in order_for(args.variant, repetition=repetition):
            tag, commit = images[variant.name]
            run_dir = args.output / f"{variant.name}-{repetition:02d}"
            print(f"run {run_dir.name} ...", flush=True)
            record = run_once(
                variant=variant, image=tag, commit=commit, repetition=repetition, run_dir=run_dir,
                plan=plan, k6_env=k6_env,
            )
            print(f"  {len(record['cells'])} cells, {len(record['stackStarts'])} stack start(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
