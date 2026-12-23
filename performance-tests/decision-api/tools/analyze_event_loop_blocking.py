"""Turn raw event-loop blocking runs into the committed evidence.

Reads the run directories written by run_event_loop_blocking.py and writes,
into the experiment's evidence directory:

  runs.csv                 one row per valid run
  health-timeseries.csv    every /health probe of one representative run per variant
  health-latency.svg       the chart drawn from health-timeseries.csv
  summary.json             verdict, per-variant aggregates, provenance and hashes

It also updates evidence/experiment-index.json.

The pass criteria and the rules for discarding a run were fixed before
measuring (see the experiment report): during the batch, the slowest /health
response must stay under the ALB health check timeout and the 99th
percentile must stay at or under 100 ms, in every run of a variant.

Runs that break a discard rule must be moved to <source>/invalid/ and repeated;
the analysis refuses to aggregate them and lists the moved ones in the summary.
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from bisect import bisect_left
from datetime import date
from pathlib import Path

import chart_event_loop_blocking
import evidence
import latency

EXPERIMENT_ID = "event-loop-blocking-v1"
EXPERIMENT_VERSION = "decision_api.event-loop-blocking.v1"
HYPOTHESIS = (
    "The decision endpoints call blocking service methods directly on the single event loop, "
    "so one long batch stops the process from answering any other request, including /health."
)
LIMITATIONS = [
    "One local machine runs the API, PostgreSQL, ClickHouse and k6 together; absolute times are not production numbers.",
    "Only the API container is limited (1 vCPU, 2048 MiB) to match the dev task size; PostgreSQL uses default settings.",
    "The audience is synthetic and seeded with --fast-load.",
    "The load balancer verdict is a simulation that applies the documented ALB defaults to measured /health latencies.",
    "Why the batch itself takes this long is outside this experiment.",
]
# Files that produced the raw measurements, recorded at the commit they ran at.
MEASUREMENT_CODE = [
    "compose.demo.yml",
    "scripts/demo/seed.py",
    "performance-tests/decision-api/compose.perf.yml",
    "performance-tests/decision-api/k6/event-loop-blocking.js",
    "performance-tests/decision-api/tools/perf_stack.py",
    "performance-tests/decision-api/tools/run_event_loop_blocking.py",
]
RAW_FILES = ("run.json", "points.json", "k6.log", "api.log", "seed.log")

# AWS defaults for an Application Load Balancer target group with ip/instance
# targets; the team's infrastructure sets only the path and the success code.
ALB_TIMEOUT_MS = 5_000.0
ALB_INTERVAL_SECONDS = 30.0
ALB_UNHEALTHY_THRESHOLD = 2
P99_LIMIT_MS = 100.0
SIMULATION_STEP_SECONDS = 0.1
REQUIRED_RUNS_PER_VARIANT = 5
# The seed splits users evenly over three segments and the batch run targets two.
SEEDED_SEGMENTS, BATCH_SEGMENTS = 3, 2


def unhealthy_phase_fraction(
    health: list[latency.Request],
    *,
    interval_seconds: float = ALB_INTERVAL_SECONDS,
    timeout_ms: float = ALB_TIMEOUT_MS,
    threshold: int = ALB_UNHEALTHY_THRESHOLD,
) -> float:
    """Share of possible check start times at which the target would be marked unhealthy.

    A checker that probes every interval_seconds can start anywhere within one
    interval. For each start time the measured /health probes stand in for
    its checks: a check fails when the probe sent at that moment took longer
    than the timeout. The target is unhealthy once `threshold` checks in a row
    fail. This applies the documented defaults to measured latencies; it is
    not a measurement taken behind a real load balancer.
    """
    if not health:
        return 0.0
    sent = [request.sent_at for request in health]
    first, last = sent[0], sent[-1]
    phases = round(interval_seconds / SIMULATION_STEP_SECONDS)
    unhealthy = 0
    for phase in range(phases):
        moment = first + phase * SIMULATION_STEP_SECONDS
        consecutive = 0
        while moment <= last:
            probe = health[min(bisect_left(sent, moment), len(health) - 1)]
            consecutive = consecutive + 1 if probe.latency_ms > timeout_ms else 0
            if consecutive >= threshold:
                unhealthy += 1
                break
            moment += interval_seconds
    return round(unhealthy / phases, 4)


def _only(requests: list[latency.Request], name: str) -> latency.Request:
    matches = [request for request in requests if request.name == name]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one {name} request, found {len(matches)}")
    return matches[0]


def analyze_run(requests: list[latency.Request]) -> dict:
    """Metrics for one run. `requests` must be sorted by send time."""
    run_create = _only(requests, "batch_run_create")
    build = _only(requests, "batch_build")
    window_start, window_end = run_create.sent_at, build.finished_at

    health = [request for request in requests if request.name == "health"]
    baseline = [request for request in health if request.sent_at < window_start]
    during = [request for request in health if window_start <= request.sent_at <= window_end]
    probes = [
        request
        for request in requests
        if request.name == "probe_run_create" and window_start <= request.sent_at <= window_end
    ]

    during_summary = latency.summarize([request.latency_ms for request in during])
    during_summary |= {
        "non200Count": sum(request.status != 200 for request in during),
        "overTimeoutCount": sum(request.latency_ms > ALB_TIMEOUT_MS for request in during),
        "longestTimeoutStretchSeconds": latency.longest_slow_stretch_seconds(during, ALB_TIMEOUT_MS),
    }
    probe_summary = latency.summarize([request.latency_ms for request in probes])
    probe_summary |= {"non200Count": sum(request.status != 200 for request in probes)}

    criteria = {
        "maxBelowAlbTimeout": bool(during) and during_summary["maxMs"] < ALB_TIMEOUT_MS,
        "p99WithinLimit": bool(during) and during_summary["p99Ms"] <= P99_LIMIT_MS,
    }
    return {
        "batch": {
            "runCreateMs": round(run_create.latency_ms, 3),
            "runCreateStatus": run_create.status,
            "buildMs": round(build.latency_ms, 3),
            "buildStatus": build.status,
            "totalSeconds": round(window_end - window_start, 3),
        },
        "healthBaseline": latency.summarize([request.latency_ms for request in baseline]),
        "healthDuringBatch": during_summary,
        "probeRunCreateDuringBatch": probe_summary,
        "albSimulation": {
            "intervalSeconds": ALB_INTERVAL_SECONDS,
            "timeoutMs": ALB_TIMEOUT_MS,
            "unhealthyThreshold": ALB_UNHEALTHY_THRESHOLD,
            "unhealthyPhaseFraction": unhealthy_phase_fraction(health),
        },
        "criteria": criteria,
        "passed": all(criteria.values()),
    }


def expected_assigned_users(users: int) -> int:
    """How many users the batch run assigns: the first two of three even segments."""
    base, remainder = divmod(users, SEEDED_SEGMENTS)
    return BATCH_SEGMENTS * base + min(remainder, BATCH_SEGMENTS)


def invalid_reasons(record: dict, metrics: dict | None) -> list[str]:
    """Why a run cannot be used, by the rules fixed in the report before measuring."""
    if metrics is None or "database" not in record or "apiContainer" not in record:
        return ["the run did not complete"]
    reasons = []
    dropped = sum(metrics["droppedProbeIterations"].values())
    if dropped:
        reasons.append(f"k6 dropped {dropped} probe arrivals")
    batch = metrics["batch"]
    if (batch["runCreateStatus"], batch["buildStatus"]) != (200, 200):
        reasons.append(
            f"batch responses were {batch['runCreateStatus']}/{batch['buildStatus']}, expected 200/200"
        )
    expected = expected_assigned_users(record["users"])
    units = record["database"]["adExperimentUnits"]
    assignments = record["database"]["userSegmentAssignments"]
    if (units, assignments) != (expected, expected):
        reasons.append(
            f"database holds {units} units and {assignments} assignments, expected {expected} of each"
        )
    container = record["apiContainer"]
    if container["restartCount"] or container["oomKilled"]:
        reasons.append(
            f"API container restarted {container['restartCount']} time(s), "
            f"OOM killed: {container['oomKilled']}"
        )
    return reasons


def experiment_status(variants: dict[str, dict]) -> str:
    """The verdict the report states, derived only from per-variant pass counts.

    A variant meets the criteria when every one of its runs does.
    """
    complete = all(
        variants.get(name, {}).get("runs", 0) >= REQUIRED_RUNS_PER_VARIANT
        for name in ("before", "after")
    )
    if not complete:
        return "incomplete"
    before, after = variants["before"], variants["after"]
    if before["passedRuns"] == before["runs"]:
        return "no_issue_found"
    return "passed" if after["passedRuns"] == after["runs"] else "fix_incomplete"


def _spread(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {
        "median": round(statistics.median(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


AGGREGATED = {
    "batchRunCreateMs": ("batch", "runCreateMs"),
    "batchBuildMs": ("batch", "buildMs"),
    "batchTotalSeconds": ("batch", "totalSeconds"),
    "healthBaselineP99Ms": ("healthBaseline", "p99Ms"),
    "healthDuringP50Ms": ("healthDuringBatch", "p50Ms"),
    "healthDuringP95Ms": ("healthDuringBatch", "p95Ms"),
    "healthDuringP99Ms": ("healthDuringBatch", "p99Ms"),
    "healthDuringMaxMs": ("healthDuringBatch", "maxMs"),
    "healthLongestTimeoutStretchSeconds": ("healthDuringBatch", "longestTimeoutStretchSeconds"),
    "probeRunCreateP50Ms": ("probeRunCreateDuringBatch", "p50Ms"),
    "probeRunCreateP99Ms": ("probeRunCreateDuringBatch", "p99Ms"),
    "probeRunCreateMaxMs": ("probeRunCreateDuringBatch", "maxMs"),
    "albUnhealthyPhaseFraction": ("albSimulation", "unhealthyPhaseFraction"),
}


def aggregate(runs: list[dict]) -> dict:
    """Median and range across the repetitions of one variant."""
    summary: dict[str, object] = {
        "runs": len(runs),
        "passedRuns": sum(run["metrics"]["passed"] for run in runs),
    }
    for key, (section, field) in AGGREGATED.items():
        summary[key] = _spread(
            [run["metrics"][section][field] for run in runs if field in run["metrics"][section]]
        )
    return summary


def load_run(run_file: Path) -> dict:
    record = json.loads(run_file.read_text())
    points = run_file.parent / "points.json"
    requests: list[latency.Request] = []
    metrics = None
    if points.exists():
        requests = latency.read_requests(points)
        try:
            metrics = analyze_run(requests)
        except ValueError:
            metrics = None  # the batch requests never completed
        else:
            # A probe that fell behind its arrival rate under-samples the stall.
            metrics["droppedProbeIterations"] = latency.read_dropped_iterations(points)
    return {
        "name": run_file.parent.name,
        "directory": run_file.parent,
        "record": record,
        "metrics": metrics,
        "requests": requests,
        "reasons": invalid_reasons(record, metrics),
    }


def load_runs(source: Path) -> tuple[list[dict], list[dict]]:
    """The runs to aggregate and the discarded runs kept under <source>/invalid/."""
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


def representative(runs: list[dict]) -> dict:
    """The run whose worst /health latency is the median of its variant."""
    ordered = sorted(runs, key=lambda run: run["metrics"]["healthDuringBatch"]["maxMs"])
    return ordered[(len(ordered) - 1) // 2]


def write_runs_csv(path: Path, runs: list[dict]) -> None:
    columns = [
        "run", "variant", "commit", "users", "batch_run_create_ms", "batch_build_ms", "batch_total_s",
        "health_baseline_p99_ms", "health_during_count", "health_during_p50_ms",
        "health_during_p95_ms", "health_during_p99_ms", "health_during_max_ms",
        "health_over_5s_count", "health_longest_over_5s_stretch_s", "health_non_200",
        "probe_run_create_count", "probe_run_create_p50_ms", "probe_run_create_p99_ms",
        "probe_run_create_max_ms", "probe_run_create_non_200", "dropped_probe_iterations",
        "alb_unhealthy_phase_fraction",
        "units_written", "assignments_written", "api_restarts", "api_oom_killed", "passed",
    ]
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(columns)
        for run in runs:
            metrics, record = run["metrics"], run["record"]
            during, probe = metrics["healthDuringBatch"], metrics["probeRunCreateDuringBatch"]
            writer.writerow(
                [
                    run["name"], record["variant"], record["commit"][:12], record["users"],
                    metrics["batch"]["runCreateMs"], metrics["batch"]["buildMs"],
                    metrics["batch"]["totalSeconds"],
                    metrics["healthBaseline"]["p99Ms"], during["count"], during["p50Ms"],
                    during["p95Ms"], during["p99Ms"], during["maxMs"], during["overTimeoutCount"],
                    during["longestTimeoutStretchSeconds"], during["non200Count"],
                    probe["count"], probe.get("p50Ms"), probe.get("p99Ms"), probe.get("maxMs"),
                    probe["non200Count"], sum(metrics["droppedProbeIterations"].values()),
                    metrics["albSimulation"]["unhealthyPhaseFraction"],
                    record["database"]["adExperimentUnits"],
                    record["database"]["userSegmentAssignments"],
                    record["apiContainer"]["restartCount"], record["apiContainer"]["oomKilled"],
                    metrics["passed"],
                ]
            )


def write_timeseries_csv(path: Path, chosen: dict[str, dict]) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["variant", "run", "request", "phase", "sent_offset_s", "latency_ms", "status"])
        for variant, run in chosen.items():
            start = next(r for r in run["requests"] if r.name == "batch_run_create").sent_at
            end = next(r for r in run["requests"] if r.name == "batch_build").finished_at
            for request in run["requests"]:
                if request.name not in ("health", "batch_run_create", "batch_build"):
                    continue
                # Decided on the unrounded send time, exactly as the metrics are.
                if request.sent_at < start:
                    phase = "baseline"
                elif request.sent_at <= end:
                    phase = "batch"
                else:
                    phase = "after"
                writer.writerow(
                    [
                        variant, run["name"], request.name, phase,
                        f"{request.sent_at - start:.3f}", f"{request.latency_ms:.3f}",
                        request.status,
                    ]
                )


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
) -> dict:
    """Write the derived files and summary.json for one set of runs; return the summary."""
    grouped: dict[str, list[dict]] = {}
    for run in runs:
        grouped.setdefault(run["record"]["variant"], []).append(run)
    # Fixed order, so the chart and tables always read before -> after.
    variants = {name: grouped[name] for name in ("before", "after") if name in grouped}
    variants |= {name: items for name, items in grouped.items() if name not in variants}
    chosen = {variant: representative(items) for variant, items in variants.items()}

    output.mkdir(parents=True, exist_ok=True)
    runs_csv = output / "runs.csv"
    timeseries_csv = output / "health-timeseries.csv"
    chart = output / "health-latency.svg"
    write_runs_csv(runs_csv, [run for items in variants.values() for run in items])
    write_timeseries_csv(timeseries_csv, chosen)

    first = runs[0]["record"]
    k6_env = first.get("k6Env", {})
    health_rate = int(k6_env.get("HEALTH_RATE", 10))
    chart_event_loop_blocking.write_chart(
        timeseries_csv,
        chart,
        subtitle=(
            f"사용자 {first['users']:,}명 대상 배치 1건이 도는 동안 /health를 초당 {health_rate}회 호출. "
            "변형별 대표 실행 1회, 로컬 단일 노드, 세로축은 로그 눈금"
        ),
    )

    summarized = {}
    for variant, items in variants.items():
        totals = aggregate(items)
        summarized[variant] = {
            "commit": items[0]["record"]["commit"],
            "representativeRun": chosen[variant]["name"],
            "passed": totals["passedRuns"] == totals["runs"],
            **totals,
        }
    status = experiment_status(summarized)
    summary = {
        "schemaVersion": 1,
        "id": EXPERIMENT_ID,
        "experimentVersion": EXPERIMENT_VERSION,
        "status": status,
        "recordedAt": recorded_at,
        "claimScope": evidence.CLAIM_SCOPE,
        "hypothesis": HYPOTHESIS,
        "scenario": {
            "users": first["users"],
            "assignedUsers": expected_assigned_users(first["users"]),
            "healthProbesPerSecond": health_rate,
            "runCreateProbesPerSecond": int(k6_env.get("PROBE_RATE", 1)),
            "baselineSeconds": int(k6_env.get("BASELINE_SECONDS", 15)),
            "tailSeconds": int(k6_env.get("TAIL_SECONDS", 15)),
        },
        "criteria": {
            "healthMaxMsBelow": ALB_TIMEOUT_MS,
            "healthP99MsAtMost": P99_LIMIT_MS,
            "requiredRunsPerVariant": REQUIRED_RUNS_PER_VARIANT,
        },
        "albDefaults": {
            "timeoutSeconds": ALB_TIMEOUT_MS / 1000,
            "intervalSeconds": ALB_INTERVAL_SECONDS,
            "unhealthyThresholdCount": ALB_UNHEALTHY_THRESHOLD,
        },
        "environment": environment,
        "variants": summarized,
        "invalidRuns": [
            {"run": run["name"], "variant": run["record"].get("variant"), "reasons": run["reasons"]}
            for run in invalid
        ],
        "decision": {
            "blockingObservedBeforeFix": "before" in summarized and not summarized["before"]["passed"],
            "fixMeetsCriteria": "after" in summarized and summarized["after"]["passed"],
        },
        "limitations": LIMITATIONS,
        "harnessCommit": harness_commit,
        "measurementCode": code,
        "derivedEvidence": [
            evidence.derived_record(path, directory=output) for path in (runs_csv, timeseries_csv, chart)
        ],
        "sourceEvidence": sources,
    }
    evidence.write_json(output / "summary.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="directory holding the raw run directories")
    parser.add_argument("--harness-commit", required=True,
                        help="commit the working tree was at when the measurement ran")
    parser.add_argument("--evidence-root", type=Path, default=evidence.EVIDENCE_ROOT)
    parser.add_argument("--recorded-at", default=date.today().isoformat())
    args = parser.parse_args()

    source = args.source.resolve()
    runs, discarded = load_runs(source)
    environment_file = source / "environment.json"
    sources = [evidence.file_record(environment_file, root=evidence.ROOT)] if environment_file.exists() else []
    for run in [*runs, *discarded]:
        for name in RAW_FILES:
            raw = run["directory"] / name
            if raw.exists():
                sources.append(evidence.file_record(raw, root=evidence.ROOT))

    summary = write_evidence(
        args.evidence_root / "experiments" / EXPERIMENT_ID,
        runs,
        invalid=discarded,
        environment=json.loads(environment_file.read_text()) if environment_file.exists() else None,
        recorded_at=args.recorded_at,
        harness_commit=args.harness_commit,
        code=evidence.code_records(MEASUREMENT_CODE, args.harness_commit),
        sources=sources,
    )
    evidence.update_index(args.evidence_root, summary, generated_at=args.recorded_at)

    print(f"status: {summary['status']}, discarded runs: {len(discarded)}")
    for variant, details in summary["variants"].items():
        print(
            f"{variant}: {details['passedRuns']}/{details['runs']} runs passed, "
            f"health max median {details['healthDuringMaxMs']['median']} ms, "
            f"p99 median {details['healthDuringP99Ms']['median']} ms"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
