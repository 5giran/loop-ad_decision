"""Turn raw assignment-batch profiling runs into the committed evidence.

Input: the run directories written by run_assignment_batch_profile.py. Each
holds run.json and requests.jsonl, the profiles the API's stage timers wrote
for the two requests of the batch (run creation and the assignment build).

Writes, into the experiment's evidence directory:

  runs.csv                 one row per run
  stages.csv               one row per stage of each request of each completed run
  function-diagnosis.json  the function-time diagnosis, if one is given
  summary.json             the answers, the decision, provenance and hashes

It also updates evidence/experiment-index.json.

The rules that answer the three questions, choose what to fix, judge a fix
and discard a run were fixed before measuring (see the experiment report).
A run that breaks a discard rule must be moved to <source>/invalid/ and
repeated; the analysis refuses to use it and lists the moved ones.

A stage's time here is always its exclusive time: what it spent itself, not
counting the stages that ran inside it. The stages of a request, plus the
time no stage accounts for, therefore add up to the request.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
import sys
from datetime import date
from pathlib import Path

import evidence
import latency
from analyze_event_loop_blocking import expected_assigned_users

EXPERIMENT_ID = "assignment-batch-profile-v1"
EXPERIMENT_VERSION = "decision_api.assignment-batch-profile.v1"

QUESTIONS = [
    "Is there a stage that takes half or more of the batch's time, and which one?",
    "Does the API process's memory grow in proportion to the number of users?",
    "How long does each request keep its one transaction open?",
]
LIMITATIONS = [
    "One local machine runs the API, PostgreSQL, ClickHouse and k6 together; the times are not production numbers.",
    "Only the API container is limited (1 vCPU, 2048 MiB); PostgreSQL runs with default settings, which a production database does not.",
    "The batch profiled is the audience-snapshot path, the one the demo seed and the Run Contract Gate exercise; the older path that matches ClickHouse user vectors is not measured.",
    "The data is synthetic: users are spread evenly over three segments and every targeted user is assigned.",
    "Stage times come from timers attached to the API from outside; what they cost is measured at one size only.",
    "Memory is the process's resident set size, sampled every 0.05 s: it overstates what Python objects use and short peaks can be missed.",
]
# A diagnosis is described only when one was run for the evidence being written.
FUNCTION_DIAGNOSIS_LIMITATION = (
    "The function-time diagnosis is a single batch with track_functions on; "
    "it is used to choose a fix rule, not as a measurement."
)
PLAN_DIAGNOSIS_LIMITATION = (
    "Each plan diagnosis is a single batch with auto_explain on; "
    "it shows how PostgreSQL executed a statement and is not a measurement."
)
MEASUREMENT_CODE = [
    "compose.demo.yml",
    "scripts/demo/seed.py",
    "performance-tests/decision-api/compose.perf.yml",
    "performance-tests/decision-api/compose.profile.yml",
    "performance-tests/decision-api/k6/batch-profile.js",
    "performance-tests/decision-api/profiling/stage_timers.py",
    "performance-tests/decision-api/profiling/profiled_server.py",
    "performance-tests/decision-api/tools/perf_stack.py",
    "performance-tests/decision-api/tools/run_assignment_batch_profile.py",
]

REQUEST_PATHS = {
    "run_create": re.compile(r"^/decision/v1/promotions/[^/]+/runs$"),
    "build": re.compile(r"^/decision/v1/promotion-runs/[^/]+/segment-assignments/build$"),
}
REQUESTS = tuple(REQUEST_PATHS)
# The names k6/batch-profile.js gives the two requests.
K6_NAMES = {"batch_run_create": "run_create", "batch_build": "build"}
# The API container's memory limit in the perf stack (compose.perf.yml).
MEMORY_LIMIT_BYTES = 2048 * 1024 * 1024
# The API process samples its own memory every half second and stamps each
# sample with the wall clock. A longer break between two samples means the
# machine stopped, as a laptop does when it goes to sleep, and the batch was
# not measured undisturbed. This rule was added during the measurement, after
# one run was interrupted that way; the report says so.
SAMPLE_GAP_LIMIT_SECONDS = 30.0

ROWS_SUFFIX = " (rows)"
# Time of a request that no stage accounts for: routing, parsing, resolving
# dependencies, waiting for a worker thread, validating and sending the response.
OUTSIDE = "outside the service call"
# Stages that are a round trip to a database. Their wall time minus the CPU
# time this process spent in them is time spent waiting for the database.
DATABASE_KINDS = ("sql", "commit", "connect", "clickhouse")
# A stage "takes more than half of the time" from this share of the batch.
OVER_HALF = 0.5
# Memory "grows in proportion to the users" if, between two sizes, it grows
# as users**k with k in this range.
PROPORTIONAL_EXPONENT = (0.8, 1.2)

SIZES = (100_000, 500_000, 1_000_000)
REQUIRED_RUNS_PER_SIZE = 5
# The profiled runs of the code as it is, and of the code after a fix, if one is made.
BEFORE = "before"
AFTER = "after"
# Stages that are this repository's Python code.
PYTHON_KINDS = ("service", "python", "framework")
# "Half or more" in the rules that choose what to fix.
HALF = 0.5
# A fix passes if the fixed stage takes at most this share of its time before.
FIXED_STAGE_RATIO = 0.5

# Choosing between ways to rewrite a statement (fix rule 2 of the report).
# Each candidate gets a plan diagnosis at these sizes, with and without
# planner statistics.
CANDIDATE_SIZES = (100_000, 500_000)
CANDIDATE_STATISTICS = ("analyzed", "none")
# A candidate is discarded if, in any of those diagnoses and in any request,
# its statement took more than this share of the median time before.
CANDIDATE_LIMIT_RATIO = 0.5
# Among the rest, the one whose longest time at this size is shortest is chosen.
CANDIDATE_PICK_USERS = 500_000


def read_profiles(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def request_name(profile: dict) -> str | None:
    for name, pattern in REQUEST_PATHS.items():
        if pattern.match(profile["path"]):
            return name
    return None


def stage_table(profile: dict) -> list[dict]:
    """The stages of one request, largest first, each with its share of the request.

    Running a statement and reading its rows are recorded separately by the
    timers and shown as one stage here.
    """
    stages = profile["stages"]
    rows: list[dict] = []
    for name, recorded in stages.items():
        if recorded["kind"] == "fetch" and name.removesuffix(ROWS_SUFFIX) in stages:
            continue
        seconds = recorded["exclusiveSeconds"]
        cpu = recorded["cpuSeconds"]
        row_read = 0.0
        reading = stages.get(name + ROWS_SUFFIX)
        if reading is not None:
            row_read = reading["exclusiveSeconds"]
            seconds += row_read
            cpu += reading["cpuSeconds"]
        row = {
            "name": name,
            "kind": recorded["kind"],
            "calls": recorded["calls"],
            "rows": recorded["rows"],
            "seconds": seconds,
            "cpuSeconds": cpu,
            "waitSeconds": max(seconds - cpu, 0.0) if recorded["kind"] in DATABASE_KINDS else None,
        }
        if recorded["kind"] == "sql":
            row["rowReadSeconds"] = row_read
        rows.append(row)
    accounted = sum(row["seconds"] for row in rows)
    rows.append(
        {
            "name": OUTSIDE,
            "kind": "framework",
            "calls": None,
            "rows": None,
            "seconds": max(profile["seconds"] - accounted, 0.0),
            "cpuSeconds": None,
            "waitSeconds": None,
        }
    )
    total = profile["seconds"]
    for row in rows:
        row["share"] = row["seconds"] / total if total else 0.0
    return sorted(rows, key=lambda row: row["seconds"], reverse=True)


def analyze_request(profile: dict) -> dict:
    stages = profile["stages"]
    table = stage_table(profile)
    commit = stages.get("COMMIT")
    opened = [
        recorded["firstStart"]
        for recorded in stages.values()
        if recorded["kind"] in ("connect", "sql")
    ]
    response_end = profile["responseEndSeconds"]
    response_start = profile["responseStartSeconds"]
    memory = profile["memory"]
    return {
        "status": profile["status"],
        # Until everything the request started had finished.
        "seconds": profile["seconds"],
        # Until the client had the whole response.
        "responseSeconds": response_end,
        "afterResponseSeconds": None if response_end is None else profile["seconds"] - response_end,
        # From taking the connection to the end of COMMIT.
        "transactionSeconds": commit["lastEnd"] - min(opened) if commit and opened else None,
        "commitSeconds": commit["exclusiveSeconds"] if commit else None,
        "commitAfterResponse": (
            None if commit is None or response_start is None else commit["firstStart"] >= response_start
        ),
        "processCpuShare": profile["processCpuSeconds"] / profile["seconds"] if profile["seconds"] else None,
        "memory": memory | {"growthBytes": memory["peakBytes"] - memory["startBytes"]},
        "topStage": {"name": table[0]["name"], "share": table[0]["share"]},
        "stages": table,
    }


def analyze_run(record: dict, profiles: list[dict]) -> dict | None:
    """The batch of one run, or None if the API did not profile both requests."""
    by_name = {}
    for profile in profiles:
        name = request_name(profile)
        if name is not None:
            by_name[name] = analyze_request(profile)
    if set(by_name) != set(REQUESTS):
        return None
    requests = {name: by_name[name] for name in REQUESTS}
    batch_seconds = sum(request["seconds"] for request in requests.values())
    targeted = expected_assigned_users(record["users"])
    top_request, top = max(
        ((name, request["stages"][0]) for name, request in requests.items()),
        key=lambda item: item[1]["seconds"],
    )
    baseline = min(request["memory"]["startBytes"] for request in requests.values())
    peak = max(request["memory"]["peakBytes"] for request in requests.values())
    return {
        "variant": record["variant"],
        "users": record["users"],
        "repetition": record.get("repetition"),
        "targetedUsers": targeted,
        "batchSeconds": batch_seconds,
        "requests": requests,
        "topStage": {
            "request": top_request,
            "name": top["name"],
            "seconds": top["seconds"],
            "share": top["seconds"] / batch_seconds if batch_seconds else 0.0,
        },
        "transactionSeconds": {name: request["transactionSeconds"] for name, request in requests.items()},
        "memory": {
            "baselineBytes": baseline,
            "peakBytes": peak,
            "growthBytes": peak - baseline,
            "growthBytesPerTargetedUser": (peak - baseline) / targeted if targeted else None,
            "peakShareOfLimit": peak / MEMORY_LIMIT_BYTES,
        },
        "walBytes": record.get("walBytes"),
    }


def outcome(record: dict) -> str:
    """completed, out_of_memory, or failed. Running out of memory is a result, not a bad run."""
    container = record.get("apiContainer") or {}
    if container.get("oomKilled"):
        return "out_of_memory"
    finished = (record.get("finish") or {}).get("complete")
    return "completed" if finished and record.get("k6ExitCode") == 0 else "failed"


def k6_response_seconds(points: Path) -> dict[str, float] | None:
    """How long each request of the batch took as k6 saw it, or None without a points file."""
    if not points.is_file():
        return None
    return {
        K6_NAMES[request.name]: request.latency_ms / 1000.0
        for request in latency.read_requests(points)
        if request.name in K6_NAMES
    }


def invalid_reasons(record: dict, metrics: dict | None, k6: dict[str, float] | None = None) -> list[str]:
    """Why a run cannot be used, by the rules fixed in the report before measuring.

    k6 is given when the run directory is at hand; without it the response
    times k6 saw are not checked.
    """
    if any(key not in record for key in ("apiContainer", "finish", "k6ExitCode")):
        return ["the run did not record its result"]
    if outcome(record) == "out_of_memory":
        return []
    reasons = []
    if record["k6ExitCode"] != 0:
        reasons.append(f"k6 ended with exit code {record['k6ExitCode']}")
    finish = record["finish"]
    if record.get("timers", True):
        if not finish["complete"] or metrics is None:
            reasons.append(f"the API wrote {finish['profiles']} of {len(REQUESTS)} request profiles")
    elif not finish["complete"]:
        reasons.append("the database still had work in progress when the wait ended")
    if k6 is not None:
        unseen = [name for name in REQUESTS if name not in k6]
        if unseen:
            reasons.append(f"k6 recorded no response time for {', '.join(unseen)}")
    restarts = record["apiContainer"]["restartCount"]
    if restarts:
        reasons.append(f"the API container restarted {restarts} time(s)")
    database = record.get("database")
    if database is None:
        reasons.append("the run did not record what the batch left in the database")
    else:
        expected = expected_assigned_users(record["users"])
        found = (database["adExperimentUnits"], database["userSegmentAssignments"])
        if found != (expected, expected):
            reasons.append(
                f"expected {expected} experiment units and assignments, found {found[0]} and {found[1]}"
            )
    return reasons


def scaling_exponent(small: tuple[int, float], large: tuple[int, float]) -> float | None:
    """k such that time grows as size**k between two sizes: 1 is linear, 2 quadratic."""
    (small_size, small_time), (large_size, large_time) = small, large
    if small_time <= 0 or large_time <= 0 or small_size <= 0 or large_size <= small_size:
        return None
    return math.log(large_time / small_time) / math.log(large_size / small_size)


def _spread(values: list[float | None]) -> dict[str, float] | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return {"median": statistics.median(present), "min": min(present), "max": max(present)}


# --- the questions the report answers ----------------------------------------


def batch_stages(runs: list[dict]) -> list[dict]:
    """Every stage of both requests, largest first, with its share of the whole batch."""
    kinds: dict[tuple[str, str], str] = {}
    for run in runs:
        for request, metrics in run["requests"].items():
            for row in metrics["stages"]:
                kinds.setdefault((request, row["name"]), row["kind"])
    stages = []
    for (request, name), kind in kinds.items():
        rows = [
            next((row for row in run["requests"][request]["stages"] if row["name"] == name), None)
            for run in runs
        ]
        seconds = [0.0 if row is None else row["seconds"] for row in rows]
        present = [row for row in rows if row is not None]
        stages.append(
            {
                "request": request,
                "name": name,
                "kind": kind,
                "calls": statistics.median(row["calls"] for row in present) if present[0]["calls"] is not None else None,
                "rows": statistics.median(row["rows"] for row in present) if present[0]["rows"] is not None else None,
                "seconds": _spread(seconds),
                "shareOfBatch": _spread(
                    [value / run["batchSeconds"] if run["batchSeconds"] else 0.0 for value, run in zip(seconds, runs)]
                ),
                "cpuSeconds": _spread([None if row is None else row["cpuSeconds"] for row in rows]),
                "waitSeconds": _spread([None if row is None else row["waitSeconds"] for row in rows]),
            }
        )
    return sorted(stages, key=lambda row: row["seconds"]["median"], reverse=True)


def _by_kind(runs: list[dict]) -> dict[str, dict]:
    totals: list[dict[str, float]] = []
    for run in runs:
        of_run: dict[str, float] = {}
        for metrics in run["requests"].values():
            for row in metrics["stages"]:
                of_run[row["kind"]] = of_run.get(row["kind"], 0.0) + row["seconds"]
        totals.append(of_run)
    kinds = sorted({kind for of_run in totals for kind in of_run})
    return {
        kind: {
            "seconds": _spread([of_run.get(kind, 0.0) for of_run in totals]),
            "shareOfBatch": _spread(
                [
                    of_run.get(kind, 0.0) / run["batchSeconds"] if run["batchSeconds"] else 0.0
                    for of_run, run in zip(totals, runs)
                ]
            ),
        }
        for kind in kinds
    }


def time_answer(runs: list[dict]) -> dict:
    """Which stage takes more than half of the batch, at one size."""
    stages = batch_stages(runs)
    top = stages[0]
    return {
        "topStage": top,
        "overHalf": top["shareOfBatch"]["median"] >= OVER_HALF,
        "byKind": _by_kind(runs),
        "stages": stages,
    }


def _exponents(points: list[tuple[int, float | None]]) -> list[dict]:
    growth = []
    for (small_size, small_value), (large_size, large_value) in zip(points, points[1:]):
        if small_value is None or large_value is None:
            continue
        exponent = scaling_exponent((small_size, small_value), (large_size, large_value))
        if exponent is not None:
            growth.append({"fromUsers": small_size, "toUsers": large_size, "exponent": exponent})
    return growth


def time_growth(cells: dict[int, list[dict]]) -> list[dict]:
    """How the batch time grows between consecutive sizes: exponent 1 is linear."""
    return _exponents(
        [(users, statistics.median(run["batchSeconds"] for run in cells[users])) for users in sorted(cells)]
    )


def memory_answer(cells: dict[int, list[dict]]) -> dict:
    """Does memory grow in proportion to the number of users."""
    sizes = []
    for users in sorted(cells):
        runs = cells[users]
        sizes.append(
            {"users": users, "targetedUsers": runs[0]["targetedUsers"]}
            | {
                field: _spread([run["memory"][field] for run in runs])
                for field in ("growthBytes", "growthBytesPerTargetedUser", "peakBytes", "peakShareOfLimit")
            }
        )
    exponents = _exponents([(size["users"], size["growthBytes"]["median"]) for size in sizes])
    low, high = PROPORTIONAL_EXPONENT
    return {
        "sizes": sizes,
        "exponents": exponents,
        "proportional": all(low <= item["exponent"] <= high for item in exponents) if exponents else None,
    }


def transaction_answer(cells: dict[int, list[dict]]) -> list[dict]:
    """How long each request keeps its one transaction open, at each size."""
    answer = []
    for users in sorted(cells):
        requests = {}
        for name in REQUESTS:
            of_request = [run["requests"][name] for run in cells[users]]
            requests[name] = {
                field: _spread([request[field] for request in of_request])
                for field in ("transactionSeconds", "commitSeconds", "responseSeconds", "afterResponseSeconds")
            } | {
                "commitAfterResponse": sorted({request["commitAfterResponse"] for request in of_request}, key=str)
            }
        answer.append({"users": users, "requests": requests})
    return answer


# --- run directories ----------------------------------------------------------


def sample_breaks(directory: Path) -> dict | None:
    """The breaks in the memory samples of one run. None when it has no samples to judge by."""
    path = directory / "memory.jsonl"
    if not path.is_file():
        return None
    times = [json.loads(line)["at"] for line in path.read_text().splitlines() if line.strip()]
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    if not gaps:
        return None
    long = [gap for gap in gaps if gap > SAMPLE_GAP_LIMIT_SECONDS]
    return {
        "samples": len(times),
        "longestGapSeconds": max(gaps),
        "breaks": len(long),
        "stoppedSeconds": float(sum(long)),
    }


def break_reason(sampling: dict | None) -> str | None:
    """Why a run cannot be used if the machine stopped while it ran."""
    if sampling is None or not sampling["breaks"]:
        return None
    return (
        f"the machine stopped for {sampling['stoppedSeconds']:.0f} s during the run "
        f"({sampling['breaks']} break(s) of more than {SAMPLE_GAP_LIMIT_SECONDS:.0f} s between memory samples)"
    )


def load_run(run_file: Path) -> dict:
    """One run directory: its record, how it ended, and its metrics or why it is invalid."""
    directory = run_file.parent
    record = json.loads(run_file.read_text())
    metrics = analyze_run(record, read_profiles(directory / "requests.jsonl"))
    k6 = k6_response_seconds(directory / "points.json") or {}
    reasons = invalid_reasons(record, metrics, k6)
    sampling = sample_breaks(directory)
    stopped = break_reason(sampling)
    if stopped:
        reasons.append(stopped)
    ended = outcome(record)
    return {
        "name": directory.name,
        "directory": directory,
        "record": record,
        "outcome": ended,
        "metrics": metrics if ended == "completed" and not reasons else None,
        # The response times k6 saw. With or without timers, so the two can be compared.
        "k6": k6,
        "sampling": sampling,
        "reasons": reasons,
    }


def load_runs(source: Path) -> tuple[list[dict], list[dict]]:
    """The runs to report and the discarded ones kept under <source>/invalid/."""
    runs = [load_run(run_file) for run_file in sorted(source.glob("*/run.json"))]
    discarded = [load_run(run_file) for run_file in sorted(source.glob("invalid/*/run.json"))]
    if not runs:
        raise SystemExit(f"no runs found under {source}")
    broken = [run for run in runs if run["reasons"]]
    if broken:
        lines = "\n".join(f"  {run['name']}: {'; '.join(run['reasons'])}" for run in broken)
        raise SystemExit(
            f"these runs break a pre-registered discard rule:\n{lines}\n"
            f"move each to {source / 'invalid'} and repeat it with --first-repetition"
        )
    return runs, discarded


def _cell(value: object, digits: int | None = None) -> object:
    if value is None:
        return ""
    return round(value, digits) if digits is not None else value


RUN_COLUMNS = [
    "run", "variant", "commit", "users", "targeted_users", "repetition", "outcome", "seed_seconds",
    "timers", "k6_run_create_seconds", "k6_build_seconds", "longest_sample_gap_seconds",
    "batch_seconds",
    "run_create_seconds", "run_create_response_seconds", "run_create_transaction_seconds",
    "run_create_commit_seconds", "run_create_commit_after_response",
    "build_seconds", "build_response_seconds", "build_transaction_seconds",
    "build_commit_seconds", "build_commit_after_response",
    "memory_baseline_bytes", "memory_peak_bytes", "memory_growth_bytes", "wal_bytes",
    "experiment_units", "serving_assignments", "experiment_units_fingerprint", "serving_assignments_fingerprint",
    "top_stage_request", "top_stage", "top_stage_seconds", "top_stage_share_of_batch",
]


def write_runs_csv(path: Path, runs: list[dict]) -> None:
    """One row per run. A run that did not complete has no measurements."""
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(RUN_COLUMNS)
        for run in runs:
            record, metrics = run["record"], run["metrics"]
            row: list[object] = [
                run["name"], record["variant"], record["commit"][:12], record["users"],
                expected_assigned_users(record["users"]), record.get("repetition"), run["outcome"],
                _cell(record.get("seedSeconds")),
                record.get("timers", True),
                *(_cell(run["k6"].get(name), 3) for name in REQUESTS),
                _cell((run.get("sampling") or {}).get("longestGapSeconds"), 1),
            ]
            if metrics is None:
                writer.writerow(row + [""] * (len(RUN_COLUMNS) - len(row)))
                continue
            row.append(_cell(metrics["batchSeconds"], 3))
            for name in REQUESTS:
                request = metrics["requests"][name]
                row += [
                    _cell(request["seconds"], 3), _cell(request["responseSeconds"], 3),
                    _cell(request["transactionSeconds"], 3), _cell(request["commitSeconds"], 3),
                    _cell(request["commitAfterResponse"]),
                ]
            memory, database, top = metrics["memory"], record["database"], metrics["topStage"]
            row += [
                memory["baselineBytes"], memory["peakBytes"], memory["growthBytes"], _cell(metrics["walBytes"]),
                database["adExperimentUnits"], database["userSegmentAssignments"],
                database["adExperimentUnitsFingerprint"], database["userSegmentAssignmentsFingerprint"],
                top["request"], top["name"], _cell(top["seconds"], 3), _cell(top["share"], 6),
            ]
            writer.writerow(row)


STAGE_COLUMNS = [
    "run", "variant", "users", "repetition", "request", "stage", "kind", "calls", "rows",
    "seconds", "cpu_seconds", "wait_seconds", "share_of_request", "share_of_batch",
]


def write_stages_csv(path: Path, runs: list[dict]) -> None:
    """One row per stage of each request of each completed run."""
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(STAGE_COLUMNS)
        for run in runs:
            record, metrics = run["record"], run["metrics"]
            if metrics is None:
                continue
            batch = metrics["batchSeconds"]
            for name in REQUESTS:
                for stage in metrics["requests"][name]["stages"]:
                    writer.writerow(
                        [
                            run["name"], record["variant"], record["users"], record.get("repetition"), name,
                            stage["name"], stage["kind"], _cell(stage["calls"]), _cell(stage["rows"]),
                            _cell(stage["seconds"], 6), _cell(stage["cpuSeconds"], 6), _cell(stage["waitSeconds"], 6),
                            _cell(stage["share"], 6), _cell(stage["seconds"] / batch if batch else 0.0, 6),
                        ]
                    )


RESULT_FIELDS = (
    "adExperimentUnits", "userSegmentAssignments",
    "adExperimentUnitsFingerprint", "userSegmentAssignmentsFingerprint",
)


def _results(runs: list[dict]) -> list[dict]:
    """The distinct results the completed runs left in the database: row counts and who got what."""
    found = {
        tuple(run["record"]["database"][field] for field in RESULT_FIELDS)
        for run in runs
        if run["outcome"] == "completed"
    }
    return [dict(zip(RESULT_FIELDS, result)) for result in sorted(found, key=str)]


def summarize_variant(runs: list[dict]) -> dict:
    """All runs of one variant: what happened at each size, and the answers from the completed runs."""
    sizes = []
    cells: dict[int, list[dict]] = {}
    for users in sorted({run["record"]["users"] for run in runs}):
        of_size = [run for run in runs if run["record"]["users"] == users]
        outcomes: dict[str, int] = {}
        for run in of_size:
            outcomes[run["outcome"]] = outcomes.get(run["outcome"], 0) + 1
        completed = [run["metrics"] for run in of_size if run["metrics"] is not None]
        if completed:
            cells[users] = completed
        sizes.append(
            {
                "users": users,
                "targetedUsers": expected_assigned_users(users),
                "runs": len(of_size),
                "outcomes": outcomes,
                "batchSeconds": _spread([run["batchSeconds"] for run in completed]),
                "seedSeconds": _spread([run["record"].get("seedSeconds") for run in of_size]),
                "walBytes": _spread([run["walBytes"] for run in completed]),
                "results": _results(of_size),
                "time": time_answer(completed) if completed else None,
            }
        )
    return {
        "commit": runs[0]["record"]["commit"],
        "timers": runs[0]["record"].get("timers", True),
        "sizes": sizes,
        "timeGrowth": time_growth(cells),
        "memory": memory_answer(cells),
        "transactions": transaction_answer(cells),
    }


def _in_report_order(runs: list[dict]) -> list[dict]:
    """The code as it is first, a fix last; within a variant by size, then repetition."""

    def key(run: dict) -> tuple:
        record = run["record"]
        variant = record["variant"]
        return (variant == AFTER, variant != BEFORE, variant, record["users"], record.get("repetition") or 0)

    return sorted(runs, key=key)


def summarize_variants(runs: list[dict]) -> dict[str, dict]:
    names: list[str] = []
    for run in _in_report_order(runs):
        if run["record"]["variant"] not in names:
            names.append(run["record"]["variant"])
    return {name: summarize_variant([run for run in runs if run["record"]["variant"] == name]) for name in names}


# --- the schema functions inside a stage ------------------------------------------

_WRITE = re.compile(r"^(INSERT|UPDATE|DELETE) ([\w.]+)$")
_CALL = re.compile(r"^SELECT ([\w.]+)\(\)$")


def statement_functions(stage: str, triggers: list[dict]) -> list[str]:
    """The schema functions PostgreSQL runs inside a stage, going by the stage's name.

    A statement that writes a table runs that table's triggers for the event,
    except those that wait for COMMIT. COMMIT runs the ones that wait. A
    statement that calls a function runs that function.
    """
    if stage == "COMMIT":
        return sorted({trigger["function"] for trigger in triggers if trigger["deferred"]})
    label = stage.rsplit(" #", 1)[0]
    call = _CALL.match(label)
    if call:
        return [call.group(1)]
    write = _WRITE.match(label)
    if not write:
        return []
    verb, table = write.groups()
    return sorted(
        {
            trigger["function"]
            for trigger in triggers
            if trigger["table"] == table.rsplit(".", 1)[-1] and verb in trigger["events"] and not trigger["deferred"]
        }
    )


def can_run_schema_functions(stage: str) -> bool:
    """Whether a stage, going by its name, can run a schema function at all.

    Writing a table can fire its triggers, COMMIT runs the deferred ones, and
    a statement can call a function. A statement that only reads tables does
    none of these, whatever triggers the schema has.
    """
    label = stage.rsplit(" #", 1)[0]
    return stage == "COMMIT" or bool(_CALL.match(label) or _WRITE.match(label))


def schema_function_share(stage: str, *, stage_seconds: float, functions: list[dict], triggers: list[dict]) -> dict:
    """How much of a stage's time PostgreSQL spent inside the schema functions the stage runs.

    A function's total time includes the functions it calls, so the functions
    a stage runs directly are added up and the ones they call are not.
    """
    names = statement_functions(stage, triggers)
    seconds = sum(item["totalSeconds"] for item in functions if item["function"] in names)
    return {
        "stage": stage,
        "stageSeconds": stage_seconds,
        "functions": names,
        "functionSeconds": seconds,
        "share": seconds / stage_seconds if stage_seconds else None,
    }


def target_schema_share(target: dict, diagnosis: dict) -> dict:
    """What the diagnosis found for the stage a fix would go after."""
    seconds = next(
        (
            stage["seconds"]
            for stage in diagnosis["stages"]
            if (stage["request"], stage["name"]) == (target["request"], target["stage"])
        ),
        0.0,
    )
    share = schema_function_share(
        target["stage"], stage_seconds=seconds, functions=diagnosis["functions"], triggers=diagnosis["triggers"]
    )
    return share | {"users": diagnosis["users"], "commit": diagnosis["commit"]}


# --- what to fix, and the status ------------------------------------------------


def _all_completed(size: dict) -> bool:
    return size["runs"] >= REQUIRED_RUNS_PER_SIZE and size["outcomes"].get("completed", 0) == size["runs"]


def fix_target(variant: dict) -> dict | None:
    """The stage a fix would go after: the largest one at the largest size whose runs all completed."""
    complete = [size for size in variant["sizes"] if _all_completed(size)]
    if not complete:
        return None
    size = max(complete, key=lambda item: item["users"])
    top = size["time"]["topStage"]
    seconds = top["seconds"]["median"]

    def share(field: str) -> float | None:
        return top[field]["median"] / seconds if top[field] is not None and seconds else None

    return {
        "users": size["users"],
        "request": top["request"],
        "stage": top["name"],
        "kind": top["kind"],
        "seconds": seconds,
        "shareOfBatch": top["shareOfBatch"]["median"],
        "cpuShare": share("cpuSeconds"),
        "waitShare": share("waitSeconds"),
    }


def fix_rule(target: dict, *, schema_function_share: float | None) -> str | None:
    """Which pre-registered rule applies to the stage, or None if the diagnosis is needed first.

    python: this repository's code, fixed without a new dependency.
    statement: a statement this repository sends that waits for the database
        for reasons other than the contract schema's functions.
    contract_schema: time inside the contract schema's triggers and functions,
        or in COMMIT. Not fixed here.

    The diagnosis is needed only for a stage that can run schema functions.
    """
    if target["kind"] in PYTHON_KINDS:
        return "python"
    if target["kind"] == "commit":
        return "contract_schema"
    if target["cpuShare"] is not None and target["cpuShare"] >= HALF:
        return "python"
    if schema_function_share is None:
        return None if can_run_schema_functions(target["stage"]) else "statement"
    return "contract_schema" if schema_function_share >= HALF else "statement"


def _missing_runs(name: str, variant: dict | None) -> list[str]:
    runs = {size["users"]: size["runs"] for size in variant["sizes"]} if variant else {}
    return [
        f"{name} {users} users: {runs.get(users, 0)} of {REQUIRED_RUNS_PER_SIZE} runs"
        for users in SIZES
        if runs.get(users, 0) < REQUIRED_RUNS_PER_SIZE
    ]


def _stage_seconds(size: dict, request: str, name: str) -> float:
    """Median time of one stage at one size; a stage that never ran took no time."""
    for stage in size["time"]["stages"]:
        if (stage["request"], stage["name"]) == (request, name):
            return stage["seconds"]["median"]
    return 0.0


def compare_fix(before: dict, after: dict, target: dict, *, after_stage: str) -> list[dict]:
    """The fixed stage before and after, at every size both versions completed."""
    fixed = {size["users"]: size for size in after["sizes"] if _all_completed(size)}
    comparison = []
    for size in before["sizes"]:
        if not _all_completed(size) or size["users"] not in fixed:
            continue
        was = _stage_seconds(size, target["request"], target["stage"])
        now = _stage_seconds(fixed[size["users"]], target["request"], after_stage)
        ratio = now / was if was else None
        same = len(size["results"]) == 1 and size["results"] == fixed[size["users"]]["results"]
        comparison.append(
            {
                "users": size["users"],
                "beforeSeconds": was,
                "afterSeconds": now,
                "ratio": ratio,
                "sameResult": same,
                "passed": same and ratio is not None and ratio <= FIXED_STAGE_RATIO,
            }
        )
    return comparison


def decide(
    variants: dict[str, dict], *, schema_function_share: float | None = None, after_stage: str | None = None
) -> dict:
    """Apply the pre-registered rules: what to fix, and the status of the experiment.

    schema_function_share is the share of the largest stage's time that the
    function-time diagnosis found inside the contract schema's functions.
    after_stage names the stage that replaced the fixed one, if the fix
    changed the statement and with it the stage's name.
    """
    before = variants.get(BEFORE)
    missing = _missing_runs(BEFORE, before)
    if missing:
        return {"status": "incomplete", "missing": missing}
    target = fix_target(before)
    if target is None:
        return {"status": "incomplete", "missing": ["a size at which every run completed"]}
    rule = fix_rule(target, schema_function_share=schema_function_share)
    decision = {"fixTarget": target, "schemaFunctionShare": schema_function_share, "fixRule": rule}
    if rule is None:
        return decision | {
            "status": "incomplete",
            "missing": ["the share of the largest stage's time spent in schema functions"],
        }
    if rule == "contract_schema":
        return decision | {"status": "follow_up_required"}
    after = variants.get(AFTER)
    missing = _missing_runs(AFTER, after)
    if missing:
        return decision | {"status": "incomplete", "missing": missing}
    after_stage = after_stage or target["stage"]
    comparison = compare_fix(before, after, target, after_stage=after_stage)
    passed = bool(comparison) and all(item["passed"] for item in comparison)
    return decision | {
        "afterStage": after_stage,
        "comparison": comparison,
        "status": "passed" if passed else "fix_incomplete",
    }


# --- choosing between ways to rewrite a statement ---------------------------------


def load_candidate(name: str, stage: str, directory: Path) -> list[dict]:
    """How long one candidate's statement took in each of its plan diagnoses, per request.

    directory holds the run directories diagnose_batch_plans.py wrote for the
    candidate; stage is the name its statement has in the request profiles.
    """
    run_files = sorted(directory.glob("*/run.json"))
    if not run_files:
        raise ValueError(f"{directory} holds no plan diagnoses")
    rows = []
    for run_file in run_files:
        record = json.loads(run_file.read_text())
        label = run_file.parent.name
        if record.get("k6ExitCode") != 0 or not (record.get("finish") or {}).get("complete"):
            raise ValueError(f"{label}: the batch did not finish, so its times say nothing about the candidate")
        stopped = break_reason(sample_breaks(run_file.parent))
        if stopped:
            raise ValueError(f"{label}: {stopped}, so its times say nothing about the candidate")
        found = []
        for profile in read_profiles(run_file.parent / "requests.jsonl"):
            request = request_name(profile)
            if request is None:
                continue
            for row in stage_table(profile):
                if row["name"] == stage and row["calls"]:
                    found.append(
                        {
                            "candidate": name,
                            "commit": record["commit"],
                            "users": record["users"],
                            "statistics": record["statistics"],
                            "request": request,
                            "stage": stage,
                            "calls": row["calls"],
                            "seconds": row["seconds"],
                        }
                    )
        if not found:
            raise ValueError(f"{label}: no request ran {stage}")
        rows += found
    return rows


def select_candidate(rows: list[dict], before: dict, target: dict | None) -> dict:
    """Apply the pre-registered rule for choosing between rewrites of the statement to fix.

    rows are the candidates' times from load_candidate. Each is compared with
    the median time of the statement before, at the same size and in the same
    request. A candidate needs a time for every request that ran the
    statement before, in each of the four diagnoses.
    """
    if target is None:
        raise ValueError("there is no stage to fix yet, so nothing to compare the candidates with")
    sizes = {size["users"]: size for size in before["sizes"]}
    judged = []
    candidates = []
    for name in dict.fromkeys(row["candidate"] for row in rows):
        own = [row for row in rows if row["candidate"] == name]
        kept = []
        for users in CANDIDATE_SIZES:
            requests = [request for request in REQUESTS if _stage_seconds(sizes[users], request, target["stage"]) > 0]
            for state in CANDIDATE_STATISTICS:
                for request in requests:
                    match = [
                        row for row in own
                        if (row["users"], row["statistics"], row["request"]) == (users, state, request)
                    ]
                    if len(match) != 1:
                        raise ValueError(
                            f"{name} has no time for {request} at {users} users, statistics {state}"
                            if not match else
                            f"{name} has {len(match)} times for {request} at {users} users, statistics {state}"
                        )
                    was = _stage_seconds(sizes[users], request, target["stage"])
                    limit = was * CANDIDATE_LIMIT_RATIO
                    kept.append(
                        match[0] | {
                            "beforeMedianSeconds": was,
                            "limitSeconds": limit,
                            "withinLimit": match[0]["seconds"] <= limit,
                        }
                    )
        judged += kept
        candidates.append(
            {
                "name": name,
                "commit": kept[0]["commit"],
                "stage": kept[0]["stage"],
                "discarded": not all(row["withinLimit"] for row in kept),
                "longestSecondsAtPickUsers": max(
                    row["seconds"] for row in kept if row["users"] == CANDIDATE_PICK_USERS
                ),
            }
        )
    remaining = [item for item in candidates if not item["discarded"]]
    chosen = min(remaining, key=lambda item: (item["longestSecondsAtPickUsers"], item["name"])) if remaining else None
    return {
        "targetStage": target["stage"],
        "rule": {
            "sizes": list(CANDIDATE_SIZES),
            "statistics": list(CANDIDATE_STATISTICS),
            "limitRatio": CANDIDATE_LIMIT_RATIO,
            "pickUsers": CANDIDATE_PICK_USERS,
        },
        "rows": judged,
        "candidates": candidates,
        "chosen": chosen["name"] if chosen else None,
    }


CANDIDATE_COLUMNS = [
    "candidate", "commit", "users", "statistics", "request", "stage", "calls", "seconds",
    "before_median_seconds", "limit_seconds", "within_limit",
]


def write_candidates_csv(path: Path, rows: list[dict]) -> None:
    """One row per candidate, diagnosis and request: the time and the limit it was held against."""
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(CANDIDATE_COLUMNS)
        for row in rows:
            writer.writerow(
                [
                    row["candidate"], row["commit"], row["users"], row["statistics"], row["request"],
                    row["stage"], row["calls"], _cell(row["seconds"], 6), _cell(row["beforeMedianSeconds"], 6),
                    _cell(row["limitSeconds"], 6), row["withinLimit"],
                ]
            )


def check_fix_is_the_chosen_candidate(selection: dict, variants: dict[str, dict], after_stage: str | None) -> None:
    """A fix that was measured must be the candidate the rule chose, under that candidate's stage name."""
    after = variants.get(AFTER)
    if after is None:
        return
    chosen = next((item for item in selection["candidates"] if item["name"] == selection["chosen"]), None)
    if chosen is None:
        raise ValueError("a fix was measured although the rule chose no candidate")
    if after["commit"] != chosen["commit"]:
        raise ValueError(
            f"the fix that was measured is commit {after['commit'][:12]}, "
            f"the chosen candidate {chosen['name']} is commit {chosen['commit'][:12]}"
        )
    # Until every run of the fix is in, nothing is compared yet and there is no stage to check.
    if after_stage is not None and after_stage != chosen["stage"]:
        raise ValueError(
            f"the fix is compared under the stage {after_stage!r}, the chosen candidate's statement is {chosen['stage']!r}"
        )


# --- what the timers cost ---------------------------------------------------------


def timer_overhead(timed: list[dict], plain: list[dict]) -> dict | None:
    """What the stage timers cost: response times with them over response times without.

    Both sides are the times k6 saw, at the one size the plain runs were made at.
    """
    sizes = {run["record"]["users"] for run in plain}
    if len(sizes) != 1:
        return None
    (users,) = sizes
    with_timers = [run for run in timed if run["record"]["users"] == users and run["outcome"] == "completed"]
    without = [run for run in plain if run["outcome"] == "completed"]
    if not with_timers or not without:
        return None
    requests = {}
    for name in REQUESTS:
        slow = _spread([run["k6"].get(name) for run in with_timers])
        fast = _spread([run["k6"].get(name) for run in without])
        requests[name] = {
            "withTimers": slow,
            "withoutTimers": fast,
            "ratio": slow["median"] / fast["median"] if slow and fast and fast["median"] else None,
        }
    return {
        "users": users,
        "runs": {"withTimers": len(with_timers), "withoutTimers": len(without)},
        "requests": requests,
    }


# --- the committed evidence -------------------------------------------------------


def write_evidence(
    output: Path,
    runs: list[dict],
    *,
    invalid: list[dict],
    environment: dict | None,
    recorded_at: str,
    harness_commit: str | None,
    code: list[dict],
    sources: list[dict],
    diagnosis: dict | None = None,
    after_stage: str | None = None,
    plans: dict[str, Path] | None = None,
    candidates: list[dict] | None = None,
) -> dict:
    """Write the tables and summary.json for one set of runs; return the summary.

    plans maps a name to a plans.txt written by diagnose_batch_plans.py. The
    files are copied in as they are; no answer or status depends on them.

    candidates are the rows load_candidate read for each way the statement to
    fix could be rewritten. The rule for choosing between them is applied and
    recorded; a measured fix has to be the chosen one.
    """
    ordered = _in_report_order(runs)
    output.mkdir(parents=True, exist_ok=True)
    runs_csv, stages_csv = output / "runs.csv", output / "stages.csv"
    write_runs_csv(runs_csv, ordered)
    write_stages_csv(stages_csv, ordered)
    derived = [runs_csv, stages_csv]
    plan_diagnoses = []
    for name, source in (plans or {}).items():
        copy = output / f"plans-{name}.txt"
        copy.write_bytes(source.read_bytes())
        derived.append(copy)
        plan_diagnoses.append({"name": name, "path": copy.name})

    variants = summarize_variants(ordered)
    target = fix_target(variants[BEFORE]) if BEFORE in variants else None
    found = None
    if diagnosis is not None:
        diagnosis_file = output / "function-diagnosis.json"
        evidence.write_json(diagnosis_file, diagnosis)
        derived.append(diagnosis_file)
        if target is not None:
            found = target_schema_share(target, diagnosis)
    decision = decide(
        variants, schema_function_share=found["share"] if found else None, after_stage=after_stage
    )
    selection = None
    if candidates:
        selection = select_candidate(candidates, variants.get(BEFORE), target)
        check_fix_is_the_chosen_candidate(selection, variants, decision.get("afterStage"))
        candidates_csv = output / "candidates.csv"
        write_candidates_csv(candidates_csv, selection.pop("rows"))
        derived.append(candidates_csv)
        selection["path"] = candidates_csv.name

    timed = [run for run in ordered if run["record"]["variant"] == BEFORE]
    plain = [run for run in ordered if not run["record"].get("timers", True)]
    summary = {
        "schemaVersion": 1,
        "id": EXPERIMENT_ID,
        "experimentVersion": EXPERIMENT_VERSION,
        "status": decision["status"],
        "recordedAt": recorded_at,
        "claimScope": evidence.CLAIM_SCOPE,
        "questions": QUESTIONS,
        "scenario": {
            "sizes": list(SIZES),
            "requests": list(REQUESTS),
            "memoryLimitBytes": MEMORY_LIMIT_BYTES,
        },
        "criteria": {
            "requiredRunsPerSize": REQUIRED_RUNS_PER_SIZE,
            "overHalfShare": OVER_HALF,
            "proportionalExponent": list(PROPORTIONAL_EXPONENT),
            "fixRuleHalf": HALF,
            "fixedStageRatio": FIXED_STAGE_RATIO,
            "beforeVariant": BEFORE,
            "afterVariant": AFTER,
        },
        "decision": decision,
        "functionDiagnosis": found,
        "planDiagnoses": plan_diagnoses,
        "environment": environment,
        "variants": variants,
        "timerOverhead": timer_overhead(timed, plain) if plain else None,
        # What a discarded run measured stays readable, so that leaving it out can be judged.
        "invalidRuns": [
            {
                "run": run["name"],
                "variant": run["record"].get("variant"),
                "users": run["record"].get("users"),
                "repetition": run["record"].get("repetition"),
                "batchSeconds": run["record"].get("batchSeconds"),
                "longestSampleGapSeconds": (run.get("sampling") or {}).get("longestGapSeconds"),
                "reasons": run["reasons"],
            }
            for run in invalid
        ],
        "limitations": [
            *LIMITATIONS,
            *([FUNCTION_DIAGNOSIS_LIMITATION] if diagnosis is not None else []),
            *([PLAN_DIAGNOSIS_LIMITATION] if plan_diagnoses else []),
        ],
        "harnessCommit": harness_commit,
        "measurementCode": code,
        "derivedEvidence": [evidence.derived_record(path, directory=output) for path in derived],
        "sourceEvidence": sources,
    }
    if selection is not None:
        summary["candidateSelection"] = selection
    evidence.write_json(output / "summary.json", summary)
    return summary


_PLANS_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def parse_plans_argument(value: str) -> tuple[str, Path]:
    """NAME=FILE for --plans; the name becomes part of a file name in the evidence."""
    name, separator, path = value.partition("=")
    if not separator or not path or not _PLANS_NAME.match(name):
        raise argparse.ArgumentTypeError(
            f"expected NAME=FILE with a name of lowercase letters, digits and hyphens, got {value!r}"
        )
    return name, Path(path)


def candidate_argument(values: list[str]) -> tuple[str, str, Path]:
    """NAME STAGE DIR for --candidate; the name is written into the evidence."""
    name, stage, directory = values
    if not _PLANS_NAME.match(name) or not stage.strip():
        raise ValueError(
            "--candidate takes NAME STAGE DIR: a name of lowercase letters, digits and hyphens, the stage name of "
            f"the candidate's statement, and the directory of its plan diagnoses; got {values!r}"
        )
    return name, stage, Path(directory)


def candidate_source_files(directory: Path) -> list[Path]:
    """The files a candidate's times are read from, for each of its plan diagnoses."""
    return sorted(
        path for run_file in directory.glob("*/run.json")
        for path in (run_file, run_file.parent / "requests.jsonl")
    )


def source_files(run: dict) -> list[Path]:
    return sorted(path for path in run["directory"].iterdir() if path.is_file())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="directory holding the raw run directories")
    parser.add_argument("--diagnosis", type=Path, help="diagnosis.json written by diagnose_batch_functions.py")
    parser.add_argument("--after-stage", help="name of the stage that replaced the fixed one, if its name changed")
    parser.add_argument("--plans", type=parse_plans_argument, action="append", default=[],
                        help="NAME=FILE: a plans.txt written by diagnose_batch_plans.py; repeat for more")
    parser.add_argument("--candidate", nargs=3, action="append", default=[], metavar=("NAME", "STAGE", "DIR"),
                        help="a way to rewrite the statement to fix: its name, the stage name of its statement "
                             "and the directory holding its plan diagnoses; repeat for each candidate")
    parser.add_argument("--evidence-root", type=Path, default=evidence.EVIDENCE_ROOT)
    parser.add_argument("--recorded-at", default=date.today().isoformat())
    args = parser.parse_args()

    source = args.source.resolve()
    runs, discarded = load_runs(source)
    environment = json.loads((source / "environment.json").read_text())
    harness_commit = environment["harnessCommit"]
    sources = [evidence.file_record(source / "environment.json", root=evidence.ROOT)]
    for run in [*runs, *discarded]:
        sources += [evidence.file_record(path, root=evidence.ROOT) for path in source_files(run)]
    diagnosis = None
    if args.diagnosis is not None:
        diagnosis = json.loads(args.diagnosis.read_text())
        sources.append(evidence.file_record(args.diagnosis.resolve(), root=evidence.ROOT))

    plans = dict(args.plans)
    sources += [evidence.file_record(path.resolve(), root=evidence.ROOT) for path in plans.values()]

    candidates: list[dict] = []
    for values in args.candidate:
        name, stage, directory = candidate_argument(values)
        candidates += load_candidate(name, stage, directory.resolve())
        sources += [
            evidence.file_record(path, root=evidence.ROOT) for path in candidate_source_files(directory.resolve())
        ]

    summary = write_evidence(
        args.evidence_root / "experiments" / EXPERIMENT_ID,
        runs,
        invalid=discarded,
        environment=environment,
        recorded_at=args.recorded_at,
        harness_commit=harness_commit,
        code=evidence.code_records(MEASUREMENT_CODE, harness_commit),
        sources=sources,
        diagnosis=diagnosis,
        after_stage=args.after_stage,
        plans=plans,
        candidates=candidates,
    )
    evidence.update_index(args.evidence_root, summary, generated_at=args.recorded_at)

    print(f"status: {summary['status']}, discarded runs: {len(discarded)}")
    print(json.dumps(summary["decision"], indent=2))
    if "candidateSelection" in summary:
        print(json.dumps(summary["candidateSelection"], indent=2))
    for name, variant in summary["variants"].items():
        for size in variant["sizes"]:
            batch = size["batchSeconds"]["median"] if size["batchSeconds"] else "-"
            top = size["time"]["topStage"] if size["time"] else None
            stage = f"{top['request']} / {top['name']} ({top['shareOfBatch']['median']:.1%})" if top else "-"
            print(f"{name} {size['users']}: {size['outcomes']}, batch {batch} s, largest stage {stage}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
