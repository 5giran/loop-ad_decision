"""Turn raw connection-pool runs into the committed evidence.

Reads the run directories written by run_connection_pool.py and writes, into
the experiment's evidence directory:

  runs.csv             one row per cell of each valid run (a cell is one endpoint
                       at one number of virtual users)
  summary.json         the decision, per-cell aggregates, provenance and hashes
  superseded-runs.csv  only with --superseded: the table of an earlier
                       measurement that was replaced, kept for the record and
                       not used for the decision
  background-connections-diagnosis.txt
                       only with --diagnosis: a copy of what
                       diagnose_background_connections.py wrote, not used for
                       the decision
  duplicate-burst-check.csv
                       only with --burst-check: the burst of experiment 2
                       (the same run-create request sent many times at once),
                       repeated after this experiment; one row per burst, not
                       used for the decision
  pool-recovery-check.csv
                       only with --recovery-check: what check_pool_recovery.py
                       recorded, one row per trial in which every pool session
                       was dropped; not used for the decision

It also updates evidence/experiment-index.json.

The per-cell criteria, the discard rules and the rules that choose a pool
size, decide whether to adopt the pool at all and map the outcome to a status
were fixed before measuring (see the experiment report).

A run with a cell that breaks a discard rule must be moved to
<source>/invalid/ and repeated; the analysis refuses to aggregate it and
lists the moved ones in the summary.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import shutil
import statistics
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import analyze_duplicate_run_create as duplicate_runs
import evidence
import latency
from analyze_duplicate_run_create import K6_REQUEST_TIMEOUT

EXPERIMENT_ID = "connection-pool-v1"
EXPERIMENT_VERSION = "decision_api.connection-pool.v1"
HYPOTHESIS = (
    "Under sustained load the Decision API fails requests because every request opens its own "
    "PostgreSQL connection before it has a worker thread. Opening the connection on first use, "
    "from a fixed-size pool, removes the failures without lowering throughput."
)
LIMITATIONS = [
    "One local machine runs the API, PostgreSQL, ClickHouse and k6 together; throughput, latency and connection counts are not production numbers.",
    "Only the API container is limited (1 vCPU, 2048 MiB); PostgreSQL uses default settings, including max_connections = 100, and has the host's CPUs to itself.",
    "The load is a closed model with no think time: the number of virtual users is the number of requests in flight, not an estimate of real traffic.",
    "Each virtual user works on its own small promotion (300 users), so the requests do not contend for rows; contention between requests on the same rows was measured in concurrent-duplicate-runs-v1.",
    "A cell lasts 30 seconds; behaviour that needs longer to appear (connection ageing, database failover) was not measured.",
    "Connection counts are the largest value seen in 0.1 s samples, so short peaks can be missed.",
]
LEVELS = (10, 50, 100, 200)
ENDPOINTS = ("run_create", "evaluate")
REQUIRED_RUNS_PER_CELL = 5
DURATION_SECONDS = 30
REQUEST_TIMEOUT_SECONDS = 60
# The load balancer's health check gives up after this long (ALB default).
HEALTH_TIMEOUT_MS = 5000

BASELINE = "baseline"
EAGER_POOL = "eager-pool-10"
NO_POOL = "lazy-no-pool"
POOL_VARIANTS = {"pool-5": 5, "pool-10": 10, "pool-20": 20}
VARIANTS = (BASELINE, EAGER_POOL, NO_POOL, *POOL_VARIANTS)
# A median throughput within 5 % of another counts as the same.
CLOSE_ENOUGH = 0.95
CLEARLY_FASTER = 1.05

MEASUREMENT_CODE = [
    "compose.demo.yml",
    "scripts/demo/seed.py",
    "performance-tests/decision-api/compose.perf.yml",
    "performance-tests/decision-api/k6/prepare-runs.js",
    "performance-tests/decision-api/k6/sustained-load.js",
    "performance-tests/decision-api/tools/perf_stack.py",
    "performance-tests/decision-api/tools/run_connection_pool.py",
]
RUN_FILES = ("run.json", "seed.log", "prepare.log", "compose-up.log")
CELL_FILES = ("points-{name}.json.gz", "k6-{name}.log", "api-{name}.log", "connections-{name}.log")
SUPERSEDED_NAME = "superseded-runs.csv"
DIAGNOSIS_NAME = "background-connections-diagnosis.txt"
BURST_CHECK_NAME = "duplicate-burst-check.csv"
RECOVERY_CHECK_NAME = "pool-recovery-check.csv"

_LOG_PREFIX = re.compile(r"^[\w.-]+\s+\| ?")
_POOL_SAMPLE_LINE = re.compile(r"^\d+(\.\d+)?(,\d+){4}$")
STATUS_KEYS = ("200", "500", "503", "noResponse", "connectionError", "other")


def cell_key(endpoint: str, vus: int) -> str:
    return f"{endpoint}/{vus}"


CELL_KEYS = tuple(cell_key(endpoint, level) for endpoint in ENDPOINTS for level in LEVELS)


@dataclass(frozen=True)
class LoadRequest:
    """One request of the load. `status` is 0 when no response came; `error_code`
    is then k6's code, which tells a timeout from a closed connection."""

    status: int
    sent_at: float
    latency_ms: float
    error_code: int | None
    target: str | None


@dataclass(frozen=True)
class CellPoints:
    load: list[LoadRequest]
    health: list[latency.Request]
    dropped_health: int


def read_points(path: Path) -> CellPoints:
    """The load requests and /health probes of one cell, from k6's raw points."""
    load: list[LoadRequest] = []
    health: list[latency.Request] = []
    dropped = 0
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if '"http_req_duration"' not in line and '"dropped_iterations"' not in line:
                continue
            row = json.loads(line)
            if row.get("type") != "Point":
                continue
            data = row["data"]
            tags = data["tags"]
            if row["metric"] == "dropped_iterations":
                if tags.get("scenario") == "health":
                    dropped += int(data["value"])
                continue
            if row["metric"] != "http_req_duration":
                continue
            latency_ms = float(data["value"])
            sent_at = latency._epoch_seconds(data["time"]) - latency_ms / 1000
            status = int(tags.get("status", 0))
            if tags.get("name") == "load":
                code = tags.get("error_code")
                load.append(
                    LoadRequest(
                        status=status, sent_at=sent_at, latency_ms=latency_ms,
                        error_code=int(code) if code else None, target=tags.get("target"),
                    )
                )
            elif tags.get("name") == "health":
                health.append(latency.Request(name="health", status=status, sent_at=sent_at, latency_ms=latency_ms))
    load.sort(key=lambda request: request.sent_at)
    health.sort(key=lambda request: request.sent_at)
    return CellPoints(load=load, health=health, dropped_health=dropped)


def read_pool_samples(path: Path) -> list[tuple[float, int, int, int, int]]:
    """Samples of (epoch seconds, client connections, not idle, waiting on a lock, sessions of the pool)."""
    samples = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if _POOL_SAMPLE_LINE.match(line.strip()):
            moment, *counts = line.strip().split(",")
            total, busy, waiting, pooled = (int(count) for count in counts)
            samples.append((float(moment), total, busy, waiting, pooled))
    return samples


def summarize_api_log(path: Path) -> dict[str, int]:
    """Failed Decision responses the API logged, and connections PostgreSQL refused."""
    http_500 = http_503 = connection_limit = 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = _LOG_PREFIX.sub("", raw, count=1)
        if "too many clients" in text:
            connection_limit += 1
        if not text.startswith("{"):
            continue
        try:
            entry = json.loads(text)
        except ValueError:
            continue
        if entry.get("event") != "http_request_completed" or not str(entry.get("path", "")).startswith("/decision/"):
            continue
        if entry.get("statusCode") == 500:
            http_500 += 1
        elif entry.get("statusCode") == 503:
            http_503 += 1
    return {"http500": http_500, "http503": http_503, "connectionLimitErrors": connection_limit}


def _status_key(request: LoadRequest) -> str:
    if request.status in (200, 500, 503):
        return str(request.status)
    if request.status == 0:
        return "noResponse" if request.error_code == K6_REQUEST_TIMEOUT else "connectionError"
    return "other"


def analyze_cell(
    cell: dict,
    *,
    pool_size: int | None,
    duration_seconds: int,
    points: CellPoints,
    samples: list[tuple[float, int, int, int, int]],
    log: dict[str, int],
) -> dict:
    """What one cell measured, and whether it met the criteria."""
    counts = dict.fromkeys(STATUS_KEYS, 0)
    for request in points.load:
        counts[_status_key(request)] += 1
    requests = len(points.load)
    succeeded = [request for request in points.load if request.status == 200]
    window_end = min(request.sent_at for request in points.load) + duration_seconds if points.load else 0.0
    in_window = sum(request.sent_at + request.latency_ms / 1000 <= window_end for request in succeeded)

    health_latencies = [probe.latency_ms for probe in points.health]
    health_non_200 = sum(probe.status != 200 for probe in points.health)
    health = {"requests": len(points.health), "non200": health_non_200}
    if health_latencies:
        health |= {
            "p99Ms": round(latency.percentile(health_latencies, 0.99), 3),
            "maxMs": round(max(health_latencies), 3),
        }

    # The pool's sessions carry its application_name, so they are counted
    # apart from the connections other parts of the API open.
    peak_pooled = max((pooled for *_, pooled in samples), default=0)
    criteria = {
        "allAnswered200": requests > 0 and counts["200"] == requests,
        "connectionsWithinPool": peak_pooled <= pool_size if pool_size else None,
        "healthWithinTimeout": bool(health_latencies)
        and health_non_200 == 0
        and max(health_latencies) < HEALTH_TIMEOUT_MS,
    }
    return {
        "requests": requests,
        "statusCounts": counts,
        "errorRatePercent": round(100 * (requests - counts["200"]) / requests, 3) if requests else 0.0,
        "throughputPerSecond": round(in_window / duration_seconds, 3),
        "latency": latency.summarize([request.latency_ms for request in succeeded]),
        "health": health,
        "distinctTargets": len({request.target for request in points.load}),
        "peakConnections": max((total for _, total, *_ in samples), default=0),
        "peakBusyConnections": max((busy for _, _, busy, *_ in samples), default=0),
        "peakPoolConnections": peak_pooled,
        "peakOtherConnections": max((total - pooled for _, total, _, _, pooled in samples), default=0),
        "log": log,
        "criteria": criteria,
        "passed": all(value for value in criteria.values() if value is not None),
    }


def invalid_reasons(cell: dict, points: CellPoints | None) -> list[str]:
    """Why a cell cannot be used; empty when it can. These are the discard rules."""
    reasons = []
    if cell.get("k6ExitCode") != 0:
        reasons.append(f"k6 exited with code {cell.get('k6ExitCode')}")
    container = cell.get("apiContainer") or {}
    if container.get("restartCount"):
        reasons.append(f"the API container restarted {container['restartCount']} time(s)")
    if container.get("oomKilled"):
        reasons.append("the API container was killed for running out of memory")
    if container.get("status") != "running":
        reasons.append(f"the API container is {container.get('status')}")
    if not (cell.get("idleBefore") or {}).get("idle"):
        reasons.append("the stack was not idle when the cell started")
    if points is None or not points.load:
        reasons.append("no requests were recorded")
        return reasons
    if points.dropped_health:
        reasons.append(f"the /health probe fell below its rate ({points.dropped_health} arrivals dropped)")
    used = len({request.target for request in points.load})
    if used != cell["vus"]:
        reasons.append(f"{used} of {cell['vus']} promotions were used")
    return reasons


def _spread(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {
        "median": round(statistics.median(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def aggregate_cell(metrics: list[dict]) -> dict:
    """All runs of one variant in one cell."""

    def runs_where(name: str) -> int:
        return sum(bool(item["criteria"][name]) for item in metrics)

    def latencies(key: str) -> list[float]:
        return [item["latency"][key] for item in metrics if item["latency"]["count"]]

    bounded = metrics[0]["criteria"]["connectionsWithinPool"] is not None
    return {
        "runs": len(metrics),
        "passedRuns": sum(item["passed"] for item in metrics),
        "allAnswered200Runs": runs_where("allAnswered200"),
        "connectionsWithinPoolRuns": runs_where("connectionsWithinPool") if bounded else None,
        "healthWithinTimeoutRuns": runs_where("healthWithinTimeout"),
        "responses": {key: sum(item["statusCounts"][key] for item in metrics) for key in STATUS_KEYS},
        "connectionLimitErrors": sum(item["log"]["connectionLimitErrors"] for item in metrics),
        "throughputPerSecond": _spread([item["throughputPerSecond"] for item in metrics]),
        "errorRatePercent": _spread([item["errorRatePercent"] for item in metrics]),
        "latencyP50Ms": _spread(latencies("p50Ms")),
        "latencyP95Ms": _spread(latencies("p95Ms")),
        "latencyP99Ms": _spread(latencies("p99Ms")),
        "peakConnections": _spread([item["peakConnections"] for item in metrics]),
        "peakPoolConnections": _spread([item["peakPoolConnections"] for item in metrics]),
        "peakOtherConnections": _spread([item["peakOtherConnections"] for item in metrics]),
        "healthP99Ms": _spread([item["health"]["p99Ms"] for item in metrics]),
        "healthMaxMs": _spread([item["health"]["maxMs"] for item in metrics]),
    }


def decide(variants: dict[str, dict]) -> dict:
    """Apply the pre-registered rules to the per-cell aggregates."""
    missing = []
    for name in VARIANTS:
        for key in CELL_KEYS:
            runs = variants.get(name, {}).get("cells", {}).get(key, {}).get("runs", 0)
            if runs < REQUIRED_RUNS_PER_CELL:
                missing.append(f"{name} {key}: {runs} of {REQUIRED_RUNS_PER_CELL} runs")
    if missing:
        return {"status": "incomplete", "missing": missing}

    def cell(name: str, key: str) -> dict:
        return variants[name]["cells"][key]

    def meets_criteria(name: str) -> bool:
        return all(cell(name, key)["passedRuns"] == cell(name, key)["runs"] for key in CELL_KEYS)

    def throughput(name: str, key: str) -> float:
        return cell(name, key)["throughputPerSecond"]["median"]

    # 1. The smallest pool that meets the criteria and is as fast as the fastest pool.
    best = {key: max(throughput(name, key) for name in POOL_VARIANTS) for key in CELL_KEYS}
    chosen = next(
        (
            name
            for name in sorted(POOL_VARIANTS, key=POOL_VARIANTS.get)
            if meets_criteria(name)
            and all(throughput(name, key) >= CLOSE_ENOUGH * best[key] for key in CELL_KEYS)
        ),
        None,
    )
    # 2. The pool is adopted only if it is clearly faster than a connection per request.
    clearly_faster = 0
    adopted = False
    if chosen is not None:
        clearly_faster = sum(
            throughput(chosen, key) >= CLEARLY_FASTER * throughput(NO_POOL, key) for key in CELL_KEYS
        )
        never_slower = all(throughput(chosen, key) >= CLOSE_ENOUGH * throughput(NO_POOL, key) for key in CELL_KEYS)
        adopted = never_slower and clearly_faster * 2 >= len(CELL_KEYS)
    selected = chosen if adopted else NO_POOL
    # 3. The selected configuration against the old code.
    compared = [key for key in CELL_KEYS if cell(BASELINE, key)["allAnswered200Runs"] == cell(BASELINE, key)["runs"]]
    not_slower = all(throughput(selected, key) >= CLOSE_ENOUGH * throughput(BASELINE, key) for key in compared)
    baseline_ok = meets_criteria(BASELINE)
    selected_ok = meets_criteria(selected)
    if baseline_ok:
        status = "no_issue_found"
    elif selected_ok and not_slower:
        status = "passed"
    else:
        status = "fix_incomplete"
    return {
        "status": status,
        "baselineMeetsCriteria": baseline_ok,
        "poolSizeChosen": POOL_VARIANTS[chosen] if chosen else None,
        "cellsWherePoolIsClearlyFaster": clearly_faster,
        "poolAdopted": adopted,
        "selectedVariant": selected,
        "selectedMeetsCriteria": selected_ok,
        "cellsComparedWithBaseline": compared,
        "selectedNotSlowerThanBaseline": not_slower,
    }


# --- reading a measured set --------------------------------------------------


def load_run(run_file: Path) -> dict:
    """One run directory: its record and, per cell, the metrics or the reasons it is invalid."""
    directory = run_file.parent
    record = json.loads(run_file.read_text())
    duration = int(record["k6Env"]["DURATION_SECONDS"])
    cells = []
    for cell in record.get("cells", []):
        name = cell["name"]
        points_file = directory / f"points-{name}.json.gz"
        points = read_points(points_file) if points_file.exists() else None
        reasons = invalid_reasons(cell, points)
        metrics = None
        if not reasons:
            metrics = analyze_cell(
                cell,
                pool_size=record.get("poolSize"),
                duration_seconds=duration,
                points=points,
                samples=read_pool_samples(directory / f"connections-{name}.log"),
                log=summarize_api_log(directory / f"api-{name}.log"),
            )
        cells.append({"cell": cell, "metrics": metrics, "reasons": reasons})
    reasons = [f"{item['cell']['name']}: {reason}" for item in cells for reason in item["reasons"]]
    expected = len(ENDPOINTS) * len(LEVELS)
    if len(cells) != expected:
        reasons.append(f"{len(cells)} of {expected} cells were measured")
    if duration != DURATION_SECONDS:
        reasons.append(f"cells lasted {duration} s, not {DURATION_SECONDS} s")
    return {"name": directory.name, "directory": directory, "record": record, "cells": cells, "reasons": reasons}


def load_runs(source: Path) -> tuple[list[dict], list[dict]]:
    """The runs to aggregate and the discarded ones kept under <source>/invalid/."""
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


def _in_report_order(runs: list[dict]) -> list[dict]:
    order = {name: index for index, name in enumerate(VARIANTS)}
    return sorted(
        runs, key=lambda run: (order.get(run["record"]["variant"], len(order)), run["record"]["repetition"])
    )


def write_runs_csv(path: Path, runs: list[dict]) -> None:
    columns = [
        "run", "variant", "commit", "pool_size", "repetition", "endpoint", "vus", "requests",
        "status_200", "status_500", "status_503", "no_response", "connection_errors", "status_other",
        "error_rate_percent", "throughput_per_second",
        "latency_p50_ms", "latency_p95_ms", "latency_p99_ms", "latency_max_ms",
        "health_requests", "health_non_200", "health_p99_ms", "health_max_ms",
        "peak_connections", "peak_busy_connections", "peak_pool_connections", "peak_other_connections",
        "logged_http_500", "logged_http_503", "logged_connection_limit_errors",
        "all_answered_200", "connections_within_pool", "health_within_timeout", "passed",
    ]
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(columns)
        for run in runs:
            record = run["record"]
            for item in run["cells"]:
                cell, metrics = item["cell"], item["metrics"]
                counts, criteria, timing = metrics["statusCounts"], metrics["criteria"], metrics["latency"]
                pool_size = record.get("poolSize")
                writer.writerow(
                    [
                        run["name"], record["variant"], record["commit"][:12],
                        "" if pool_size is None else pool_size, record["repetition"],
                        cell["endpoint"], cell["vus"], metrics["requests"],
                        counts["200"], counts["500"], counts["503"], counts["noResponse"],
                        counts["connectionError"], counts["other"],
                        metrics["errorRatePercent"], metrics["throughputPerSecond"],
                        timing.get("p50Ms", ""), timing.get("p95Ms", ""), timing.get("p99Ms", ""),
                        timing.get("maxMs", ""),
                        metrics["health"]["requests"], metrics["health"]["non200"],
                        metrics["health"]["p99Ms"], metrics["health"]["maxMs"],
                        metrics["peakConnections"], metrics["peakBusyConnections"],
                        metrics["peakPoolConnections"], metrics["peakOtherConnections"],
                        metrics["log"]["http500"], metrics["log"]["http503"],
                        metrics["log"]["connectionLimitErrors"],
                        criteria["allAnswered200"],
                        "" if criteria["connectionsWithinPool"] is None else criteria["connectionsWithinPool"],
                        criteria["healthWithinTimeout"], metrics["passed"],
                    ]
                )


def summarize_burst_check(table: Path) -> dict[str, dict]:
    """Per variant, how many of the repeated bursts met the criteria of experiment 2."""
    with table.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    variants: dict[str, dict] = {}
    for row in rows:
        variant = variants.setdefault(
            row["variant"],
            {"commit": row["commit"], "concurrency": [], "bursts": 0, "passedBursts": 0,
             "requests": 0, "non200Responses": 0},
        )
        concurrency = int(row["concurrency"])
        if concurrency not in variant["concurrency"]:
            variant["concurrency"] = sorted([*variant["concurrency"], concurrency])
        variant["bursts"] += 1
        variant["passedBursts"] += row["passed"] == "True"
        variant["requests"] += int(row["requests"])
        variant["non200Responses"] += int(row["requests"]) - int(row["status_200"])
    return variants


def summarize_recovery_check(table: Path) -> dict[str, dict]:
    """Per variant, how the first request fared after every pool session was dropped."""
    with table.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    variants: dict[str, dict] = {}
    for name in dict.fromkeys(row["variant"] for row in rows):
        trials = [row for row in rows if row["variant"] == name]
        seconds = [float(row["first_seconds"]) for row in trials]
        variants[name] = {
            "commit": trials[0]["commit"],
            "trials": len(trials),
            "firstAnswered200": sum(row["first_status"] == "200" for row in trials),
            "firstSecondsMedian": round(statistics.median(seconds), 3),
            "firstSecondsMin": min(seconds),
            "firstSecondsMax": max(seconds),
            "nextAnswered200": sum(row["next_status"] == "200" for row in trials),
        }
    return variants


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
    superseded: dict | None = None,
    diagnosis: Path | None = None,
    burst_check: dict | None = None,
    recovery_check: dict | None = None,
) -> dict:
    """Write runs.csv and summary.json for one set of runs; return the summary.

    Three optional inputs are kept with the results and never enter the
    decision. superseded describes an earlier measurement that this one
    replaces: `directory`, holding the runs.csv and summary.json its analysis
    wrote, and `reason`. diagnosis is a captured background-connection
    diagnosis. burst_check describes bursts of experiment 2 repeated after
    this experiment: `table`, written by that experiment's analysis, and the
    `harnessCommit` they were measured at. recovery_check describes trials of
    check_pool_recovery.py: its `table` (trials.csv), the `harnessCommit` and
    the `poolSize` every trial had to drop.
    """
    ordered = _in_report_order(runs)
    output.mkdir(parents=True, exist_ok=True)
    runs_csv = output / "runs.csv"
    write_runs_csv(runs_csv, ordered)
    derived = [runs_csv]
    superseded_record = None
    if superseded is not None:
        kept = output / SUPERSEDED_NAME
        shutil.copyfile(superseded["directory"] / "runs.csv", kept)
        derived.append(kept)
        earlier = json.loads((superseded["directory"] / "summary.json").read_text())
        with kept.open(newline="") as handle:
            earlier_runs = {row["run"] for row in csv.DictReader(handle)}
        superseded_record = {
            "path": SUPERSEDED_NAME,
            "runs": len(earlier_runs),
            "harnessCommit": earlier["harnessCommit"],
            "status": earlier["status"],
            "criteria": earlier["criteria"],
            "decision": earlier["decision"],
            "reason": superseded["reason"],
        }
    if diagnosis is not None:
        shutil.copyfile(diagnosis, output / DIAGNOSIS_NAME)
        derived.append(output / DIAGNOSIS_NAME)
    burst_record = None
    if burst_check is not None:
        shutil.copyfile(burst_check["table"], output / BURST_CHECK_NAME)
        derived.append(output / BURST_CHECK_NAME)
        burst_record = {
            "path": BURST_CHECK_NAME,
            "harnessCommit": burst_check["harnessCommit"],
            "variants": summarize_burst_check(output / BURST_CHECK_NAME),
        }
    recovery_record = None
    if recovery_check is not None:
        shutil.copyfile(recovery_check["table"], output / RECOVERY_CHECK_NAME)
        derived.append(output / RECOVERY_CHECK_NAME)
        recovery_record = {
            "path": RECOVERY_CHECK_NAME,
            "harnessCommit": recovery_check["harnessCommit"],
            "poolSize": recovery_check["poolSize"],
            "variants": summarize_recovery_check(output / RECOVERY_CHECK_NAME),
        }

    grouped: dict[str, dict] = {}
    for run in ordered:
        record = run["record"]
        variant = grouped.setdefault(
            record["variant"], {"commit": record["commit"], "poolSize": record.get("poolSize"), "cells": {}}
        )
        for item in run["cells"]:
            key = cell_key(item["cell"]["endpoint"], item["cell"]["vus"])
            variant["cells"].setdefault(key, []).append(item["metrics"])
    variants = {
        name: {
            "commit": variant["commit"],
            "poolSize": variant["poolSize"],
            "cells": {key: aggregate_cell(metrics) for key, metrics in variant["cells"].items()},
        }
        for name, variant in grouped.items()
    }
    decision = decide(variants)
    first = ordered[0]["record"]
    summary = {
        "schemaVersion": 1,
        "id": EXPERIMENT_ID,
        "experimentVersion": EXPERIMENT_VERSION,
        "status": decision["status"],
        "recordedAt": recorded_at,
        "claimScope": evidence.CLAIM_SCOPE,
        "hypothesis": HYPOTHESIS,
        "scenario": {
            "endpoints": list(ENDPOINTS),
            "levels": list(LEVELS),
            "usersPerPromotion": first.get("usersPerPromotion"),
            "maxConnections": first["stackStarts"][0].get("maxConnections"),
            "healthProbesPerSecond": int(first["k6Env"]["HEALTH_RATE"]),
        },
        "criteria": {
            "durationSeconds": DURATION_SECONDS,
            "requestTimeoutSeconds": REQUEST_TIMEOUT_SECONDS,
            "healthTimeoutMs": HEALTH_TIMEOUT_MS,
            "requiredRunsPerCell": REQUIRED_RUNS_PER_CELL,
            "closeEnoughRatio": CLOSE_ENOUGH,
            "clearlyFasterRatio": CLEARLY_FASTER,
            "baselineVariant": BASELINE,
            "noPoolVariant": NO_POOL,
            "poolVariants": POOL_VARIANTS,
            "referenceVariants": [EAGER_POOL],
        },
        "decision": decision,
        "environment": environment,
        "variants": variants,
        "stackRestarts": [
            {"run": run["name"], "before": start["before"]}
            for run in ordered
            for start in run["record"]["stackStarts"][1:]
        ],
        "invalidRuns": [
            {"run": run["name"], "variant": run["record"].get("variant"), "reasons": run["reasons"]}
            for run in invalid
        ],
        **({"supersededMeasurement": superseded_record} if superseded_record else {}),
        **({"burstCheck": burst_record} if burst_record else {}),
        **({"recoveryCheck": recovery_record} if recovery_record else {}),
        "limitations": LIMITATIONS,
        "harnessCommit": harness_commit,
        "measurementCode": code,
        "derivedEvidence": [evidence.derived_record(path, directory=output) for path in derived],
        "sourceEvidence": sources,
    }
    evidence.write_json(output / "summary.json", summary)
    return summary


def source_files(run: dict) -> list[Path]:
    directory = run["directory"]
    names = list(RUN_FILES)
    for item in run["cells"]:
        names += [pattern.format(name=item["cell"]["name"]) for pattern in CELL_FILES]
    return [directory / name for name in names if (directory / name).exists()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="directory holding the raw run directories")
    parser.add_argument("--evidence-root", type=Path, default=evidence.EVIDENCE_ROOT)
    parser.add_argument("--recorded-at", default=date.today().isoformat())
    parser.add_argument("--superseded", type=Path,
                        help="directory with the runs.csv and summary.json of an earlier measurement this one replaces")
    parser.add_argument("--superseded-reason", help="why the earlier measurement was replaced")
    parser.add_argument("--diagnosis", type=Path,
                        help="background-connections.txt written by diagnose_background_connections.py")
    parser.add_argument("--burst-check", type=Path,
                        help="raw run directories of run_duplicate_run_create.py, repeated after this experiment")
    parser.add_argument("--recovery-check", type=Path,
                        help="output directory of check_pool_recovery.py, run after this experiment")
    args = parser.parse_args()
    if bool(args.superseded) != bool(args.superseded_reason):
        parser.error("--superseded and --superseded-reason go together")

    source = args.source.resolve()
    runs, discarded = load_runs(source)
    environment = json.loads((source / "environment.json").read_text())
    harness_commit = environment["harnessCommit"]
    sources = [evidence.file_record(source / "environment.json", root=evidence.ROOT)]
    for run in [*runs, *discarded]:
        sources += [evidence.file_record(path, root=evidence.ROOT) for path in source_files(run)]

    diagnosis = args.diagnosis.resolve() if args.diagnosis else None
    if diagnosis is not None:
        sources.append(evidence.file_record(diagnosis, root=evidence.ROOT))

    burst_check = None
    if args.burst_check:
        bursts, _ = duplicate_runs.load_bursts(args.burst_check.resolve())
        burst_environment = args.burst_check.resolve() / "environment.json"
        sources.append(evidence.file_record(burst_environment, root=evidence.ROOT))
        for burst in bursts:
            for name in duplicate_runs.RAW_FILES:
                raw = burst["directory"] / name
                if raw.exists():
                    sources.append(evidence.file_record(raw, root=evidence.ROOT))
        table = Path(tempfile.mkdtemp()) / BURST_CHECK_NAME
        duplicate_runs.write_runs_csv(table, bursts)
        burst_check = {"table": table, "harnessCommit": json.loads(burst_environment.read_text())["harnessCommit"]}

    recovery_check = None
    if args.recovery_check:
        recovery = args.recovery_check.resolve()
        for name in ("environment.json", "trials.csv", "result.json"):
            sources.append(evidence.file_record(recovery / name, root=evidence.ROOT))
        recovery_check = {
            "table": recovery / "trials.csv",
            "harnessCommit": json.loads((recovery / "environment.json").read_text())["harnessCommit"],
            "poolSize": json.loads((recovery / "result.json").read_text())["poolSize"],
        }

    summary = write_evidence(
        args.evidence_root / "experiments" / EXPERIMENT_ID,
        runs,
        invalid=discarded,
        environment=environment,
        recorded_at=args.recorded_at,
        harness_commit=harness_commit,
        code=evidence.code_records(MEASUREMENT_CODE, harness_commit),
        sources=sources,
        superseded=(
            {"directory": args.superseded.resolve(), "reason": args.superseded_reason} if args.superseded else None
        ),
        diagnosis=diagnosis,
        burst_check=burst_check,
        recovery_check=recovery_check,
    )
    evidence.update_index(args.evidence_root, summary, generated_at=args.recorded_at)

    print(f"status: {summary['status']}, discarded runs: {len(discarded)}")
    print(json.dumps(summary["decision"], indent=2))
    for name, variant in summary["variants"].items():
        for key, cell in variant["cells"].items():
            p95 = cell["latencyP95Ms"]["median"] if cell["latencyP95Ms"] else "-"
            print(
                f"{name} {key}: {cell['passedRuns']}/{cell['runs']} passed, "
                f"{cell['throughputPerSecond']['median']} req/s, p95 {p95} ms, "
                f"errors {cell['errorRatePercent']['median']} %, "
                f"peak connections {cell['peakConnections']['max']}, health max {cell['healthMaxMs']['max']} ms"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
