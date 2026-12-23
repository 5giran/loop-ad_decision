"""Record how long PostgreSQL spends inside functions during one assignment batch.

This is a diagnosis, not a measurement. It answers none of the experiment's
questions. Its one use is to tell two of the pre-registered fix rules apart:
is the largest stage slow because of the statement this repository sends, or
because of the functions the contract schema runs inside it?

The stage timers of the profiling experiment say how long the API waited for
each statement. They cannot say why a statement took that long. Much of the
schema's checking is done by trigger functions, which run inside the
statements (and, for deferred triggers, inside COMMIT). This tool turns on
track_functions for one batch and reads pg_stat_user_functions afterwards, so
a statement's time can be split into "inside the schema's functions" and the
rest.

track_functions adds two clock readings to every function call, so the batch
measured here is not one of the experiment's runs.

Writes, under the output directory: diagnosis.json (the stages of the batch,
the function times and the schema's triggers), function-times.tsv, the
request profiles (requests.jsonl) of the same batch, and run.json.

Example:
  python performance-tests/decision-api/tools/diagnose_batch_functions.py --ref HEAD --users 100000
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import analyze_assignment_batch_profile as analysis
import perf_stack
from run_assignment_batch_profile import BATCH_REQUESTS, FINISH_LIMIT_SECONDS, prepare_database, wait_for_profiles

DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / "assignment-batch-profile-v1-diagnosis"
FUNCTIONS_QUERY = (
    "SELECT funcname, calls, total_time, self_time FROM pg_stat_user_functions ORDER BY total_time DESC"
)
# tgtype bits: 4 is INSERT, 8 DELETE, 16 UPDATE.
TRIGGERS_QUERY = (
    "SELECT p.proname, c.relname, t.tgname, t.tginitdeferred, concat_ws(',', "
    "CASE WHEN (t.tgtype & 4) <> 0 THEN 'INSERT' END, "
    "CASE WHEN (t.tgtype & 8) <> 0 THEN 'DELETE' END, "
    "CASE WHEN (t.tgtype & 16) <> 0 THEN 'UPDATE' END) "
    "FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid JOIN pg_class c ON c.oid = t.tgrelid "
    "WHERE NOT t.tgisinternal ORDER BY c.relname, t.tgname"
)
# A backend reports its function statistics a little after it goes idle.
STATISTICS_SETTLE_SECONDS = 15


def parse_function_stats(text: str) -> list[dict]:
    """Rows of FUNCTIONS_QUERY as psql prints them unaligned; times become seconds."""
    functions = []
    for line in text.splitlines():
        if not line.strip():
            continue
        name, calls, total_ms, self_ms = line.split("|")
        functions.append(
            {
                "function": name,
                "calls": int(calls),
                "totalSeconds": float(total_ms) / 1000.0,
                "selfSeconds": float(self_ms) / 1000.0,
            }
        )
    return sorted(functions, key=lambda item: item["totalSeconds"], reverse=True)


def parse_triggers(text: str) -> list[dict]:
    """Rows of TRIGGERS_QUERY as psql prints them unaligned."""
    triggers = []
    for line in text.splitlines():
        if not line.strip():
            continue
        function, table, trigger, deferred, events = line.split("|")
        triggers.append(
            {
                "function": function,
                "table": table,
                "trigger": trigger,
                "deferred": deferred == "t",
                "events": events.split(","),
            }
        )
    return triggers


def batch_stages(profiles: list[dict]) -> list[dict]:
    """The stages of the batch's two requests, largest first."""
    stages = []
    for profile in profiles:
        request = analysis.request_name(profile)
        if request is None:
            continue
        for row in analysis.stage_table(profile):
            stages.append({"request": request, "name": row["name"], "kind": row["kind"], "seconds": row["seconds"]})
    return sorted(stages, key=lambda item: item["seconds"], reverse=True)


def render(functions: list[dict], *, batch_seconds: float) -> str:
    """A tab-separated table, with each function's own time as a share of the batch."""
    lines = ["\t".join(["function", "calls", "self_seconds", "total_seconds", "self_share_of_batch"])]
    for item in functions:
        lines.append(
            "\t".join(
                [
                    item["function"], str(item["calls"]), f"{item['selfSeconds']:.3f}",
                    f"{item['totalSeconds']:.3f}", f"{item['selfSeconds'] / batch_seconds:.4f}",
                ]
            )
        )
    own = sum(item["selfSeconds"] for item in functions)
    lines.append(
        "\t".join(
            ["(all functions)", str(sum(item["calls"] for item in functions)), f"{own:.3f}", "",
             f"{own / batch_seconds:.4f}"]
        )
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", required=True, help="git ref of the API code to diagnose")
    parser.add_argument("--users", type=int, default=100_000)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    image, commit = perf_stack.build_image(args.ref)
    run_dir = args.output / f"u{args.users:07d}"
    stack = perf_stack.Stack(image=image, output_dir=run_dir, profiled=True)
    record: dict[str, object] = {"commit": commit, "users": args.users}
    try:
        stack.up()
        record.update(prepare_database(stack, users=args.users))
        stack.psql("ALTER SYSTEM SET track_functions = 'all'")
        stack.psql("SELECT pg_reload_conf()")
        # Seeding called the same trigger functions; count the batch only.
        stack.psql("SELECT pg_stat_reset()")
        record["trackFunctions"] = stack.psql("SHOW track_functions")
        started = time.monotonic()
        record["k6ExitCode"] = stack.k6("batch-profile.js", {})
        record["finish"] = wait_for_profiles(
            run_dir / "requests.jsonl",
            expected=BATCH_REQUESTS,
            is_running=lambda: stack.api_container_state()["status"] == "running",
            limit_seconds=FINISH_LIMIT_SECONDS,
        )
        record["batchSeconds"] = round(time.monotonic() - started, 2)
        time.sleep(STATISTICS_SETTLE_SECONDS)
        functions = parse_function_stats(stack.psql(FUNCTIONS_QUERY))
        triggers = parse_triggers(stack.psql(TRIGGERS_QUERY))
        stages = batch_stages(analysis.read_profiles(run_dir / "requests.jsonl"))
        batch_seconds = sum(item["seconds"] for item in stages)
        record["profiledBatchSeconds"] = batch_seconds
        table = render(functions, batch_seconds=batch_seconds)
        (run_dir / "function-times.tsv").write_text(table)
        (run_dir / "diagnosis.json").write_text(
            json.dumps(
                {
                    "commit": commit,
                    "users": args.users,
                    "batchSeconds": batch_seconds,
                    "stages": stages,
                    "functions": functions,
                    "triggers": triggers,
                },
                indent=2,
            )
            + "\n"
        )
        stack.save_api_logs()
        print(table)
    finally:
        (run_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n")
        stack.down()
    return 0


if __name__ == "__main__":
    sys.exit(main())
