"""Record the plans PostgreSQL actually ran for the slow statements of one assignment batch.

This is a diagnosis, not a measurement. It answers none of the experiment's
questions. It is how the pre-registered fix rule for a slow statement is
carried out: look at the plan, then change the statement.

The plans are taken from inside the batch with auto_explain instead of by
running EXPLAIN by hand afterwards. Run creation validates rows it has just
changed in the same transaction, and a statement run by hand later meets
different rows and different planner statistics.

auto_explain counts rows in every plan node, which slows the batch, so the
batch measured here is not one of the experiment's runs. Per-node clocks are
left off; the time given for a statement is its whole duration.

--statistics none leaves the seeded tables without planner statistics, to
see the plans in the state the experiment's runs avoid by analyzing after
the seed.

Writes, under the output directory: plans.txt (the plans, named like the
stages of the request profiles), plans.json, the PostgreSQL log, the request
profiles (requests.jsonl) of the same batch, and run.json.

Example:
  python performance-tests/decision-api/tools/diagnose_batch_plans.py --ref HEAD --users 100000
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import textwrap
import time
from pathlib import Path

import perf_stack
from run_assignment_batch_profile import (
    BATCH_REQUESTS,
    FINISH_LIMIT_SECONDS,
    STATISTICS,
    prepare_database,
    wait_for_profiles,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "profiling"))
import stage_timers  # noqa: E402  (the API's own stage names, so plans and profiles agree)

DEFAULT_OUTPUT = perf_stack.ROOT / "artifacts" / "decision-api" / "assignment-batch-profile-v1-plans"
MIN_DURATION_MS = 500
AUTO_EXPLAIN_SETTINGS = (
    ("session_preload_libraries", "auto_explain"),
    ("auto_explain.log_min_duration", f"{MIN_DURATION_MS}ms"),
    ("auto_explain.log_analyze", "on"),
    ("auto_explain.log_timing", "off"),
    ("auto_explain.log_buffers", "on"),
    ("auto_explain.log_nested_statements", "on"),
    ("auto_explain.log_parameter_max_length", "0"),
)
SERVER_TIME_QUERY = "SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.MS')"
API_RESTART_LIMIT_SECONDS = 120

_HEADER = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+) UTC \[(\d+)\] LOG:  duration: ([\d.]+) ms  plan:$")
_PLAN_NODE = re.compile(r"\(cost=[\d.]+\.\.[\d.]+ rows=\d+ width=\d+\)")
_QUERY_TEXT = "Query Text:"
_QUERY_PARAMETERS = "Query Parameters:"
_SERVER_PLACEHOLDER = re.compile(r"\$\d+")


def _entry(logged_at: str, pid: str, duration_ms: str, lines: list[str]) -> dict:
    """One logged plan. lines are what followed the header, without their leading tab."""
    parameters = next((index for index, line in enumerate(lines) if line.startswith(_QUERY_PARAMETERS)), None)
    if parameters is not None:
        statement, plan = lines[:parameters], lines[parameters + 1:]
    else:
        start = next((index for index, line in enumerate(lines) if _PLAN_NODE.search(line)), len(lines))
        statement, plan = lines[:start], lines[start:]
    if statement and statement[0].startswith(_QUERY_TEXT):
        statement = [statement[0][len(_QUERY_TEXT):], *statement[1:]]
    return {
        "loggedAt": logged_at,
        "pid": int(pid),
        "durationSeconds": float(duration_ms) / 1000.0,
        "statement": textwrap.dedent("\n".join(statement)).strip(),
        "plan": "\n".join(plan),
    }


def parse_plans(log: str) -> list[dict]:
    """Every plan auto_explain wrote to a PostgreSQL log, in the order logged.

    A plan is logged when its statement ends, as a header line followed by
    lines that start with a tab: the statement, its parameters if they are
    logged, then the plan.
    """
    plans = []
    header: tuple[str, str, str] | None = None
    lines: list[str] = []
    for line in [*log.splitlines(), ""]:
        if header is not None and line.startswith("\t"):
            lines.append(line[1:])
            continue
        if header is not None:
            plans.append(_entry(*header, lines))
            header, lines = None, []
        match = _HEADER.match(line)
        if match:
            header = match.groups()
    return plans


def since(plans: list[dict], server_time: str) -> list[dict]:
    """The plans logged at or after a server time written like the log writes it (UTC)."""
    return [plan for plan in plans if plan["loggedAt"] >= server_time]


def stage_name(statement: str) -> str:
    """The name the stage timers give the statement.

    The API writes a placeholder as %s and the driver sends it as $1, $2,
    ...; the log has the latter.
    """
    return stage_timers.statement_key(_SERVER_PLACEHOLDER.sub("%s", statement))


def render(plans: list[dict], *, title: str) -> str:
    """The plans as text: each under its stage name, a repeated statement printed once."""
    lines = [f"# {title}", ""]
    first_seen: dict[str, int] = {}
    for number, plan in enumerate(plans, start=1):
        name = stage_name(plan["statement"])
        lines.append(f"== {number}. {name} | {plan['durationSeconds']:.3f} s | logged {plan['loggedAt']} UTC")
        if name in first_seen:
            lines.append(f"(statement as in {first_seen[name]})")
        else:
            first_seen[name] = number
            lines += plan["statement"].splitlines()
        lines.append("")
        lines += plan["plan"].splitlines()
        lines.append("")
    return "\n".join(lines)


def enable_auto_explain(stack) -> None:
    """Make every new database session log the plans of its slow statements.

    The API holds its pooled sessions from startup, so it is restarted to
    get sessions that have the module loaded.
    """
    commands = ["LOAD 'auto_explain'"]
    commands += [f"ALTER SYSTEM SET {name} = '{value}'" for name, value in AUTO_EXPLAIN_SETTINGS]
    commands.append("SELECT pg_reload_conf()")
    arguments = []
    for command in commands:
        arguments += ["--command", command]
    stack.compose("exec", "-T", "postgres", "psql", "--username", "loopad", "--dbname", "loopad", *arguments)
    stack.compose("restart", "decision-api")
    waited = 0
    while not stack.api_answers_health():
        if waited >= API_RESTART_LIMIT_SECONDS:
            raise RuntimeError("the API did not come back after the restart")
        time.sleep(1)
        waited += 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", required=True, help="git ref of the API code to diagnose")
    parser.add_argument("--users", type=int, default=100_000)
    parser.add_argument("--statistics", choices=STATISTICS, default="analyzed",
                        help="planner statistics of the seeded tables when the batch starts")
    parser.add_argument("--label", default="plans", help="first part of the output directory's name")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    image, commit = perf_stack.build_image(args.ref)
    run_dir = args.output / f"{args.label}-{args.statistics}-u{args.users:07d}"
    stack = perf_stack.Stack(image=image, output_dir=run_dir, profiled=True)
    record: dict[str, object] = {"commit": commit, "users": args.users, "autoExplain": dict(AUTO_EXPLAIN_SETTINGS)}
    try:
        stack.up()
        enable_auto_explain(stack)
        record.update(prepare_database(stack, users=args.users, statistics=args.statistics))
        batch_started = stack.psql(SERVER_TIME_QUERY)
        record["batchStartedAtServerTime"] = batch_started
        started = time.monotonic()
        record["k6ExitCode"] = stack.k6("batch-profile.js", {})
        record["finish"] = wait_for_profiles(
            run_dir / "requests.jsonl",
            expected=BATCH_REQUESTS,
            is_running=lambda: stack.api_container_state()["status"] == "running",
            limit_seconds=FINISH_LIMIT_SECONDS,
        )
        record["batchSeconds"] = round(time.monotonic() - started, 2)
        log = stack.compose("logs", "--no-color", "--no-log-prefix", "postgres").stdout
        (run_dir / "postgres.log").write_text(log)
        plans = since(parse_plans(log), batch_started)
        title = (
            f"ref {commit[:12]}, {args.users} users, statistics after the seed: {args.statistics}. "
            f"Plans of the statements that took {MIN_DURATION_MS} ms or longer in one batch, from auto_explain. "
            "Times include auto_explain's row counting and are not measurements."
        )
        report = render(plans, title=title)
        (run_dir / "plans.txt").write_text(report)
        (run_dir / "plans.json").write_text(
            json.dumps(
                {"commit": commit, "users": args.users, "statistics": args.statistics, "plans": plans}, indent=2
            )
            + "\n"
        )
        stack.save_api_logs()
        for number, plan in enumerate(plans, start=1):
            print(f"{number}. {stage_name(plan['statement'])}: {plan['durationSeconds']:.1f} s")
    finally:
        (run_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n")
        stack.down()
    return 0


if __name__ == "__main__":
    sys.exit(main())
