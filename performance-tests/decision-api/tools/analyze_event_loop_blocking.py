"""Turn raw event-loop blocking runs into per-run metrics and evidence files.

Reads the run directories written by run_event_loop_blocking.py and writes,
into the output directory:

  runs.csv                 one row per run
  health-timeseries.csv    every /health probe of one representative run per variant
  analysis.json            per-run metrics, per-variant aggregates, environment

The pass criteria were fixed before measuring (see the experiment report):
during the batch, the slowest /health response must stay under the ALB health
check timeout and the 99th percentile must stay at or under 100 ms.
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from bisect import bisect_left
from pathlib import Path

import latency

# AWS defaults for an Application Load Balancer target group with ip/instance
# targets; the team's infrastructure sets only the path and the success code.
ALB_TIMEOUT_MS = 5_000.0
ALB_INTERVAL_SECONDS = 30.0
ALB_UNHEALTHY_THRESHOLD = 2
P99_LIMIT_MS = 100.0
SIMULATION_STEP_SECONDS = 0.1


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


def load_runs(source: Path) -> list[dict]:
    runs = []
    for run_file in sorted(source.glob("*/run.json")):
        record = json.loads(run_file.read_text())
        points = run_file.parent / "points.json"
        requests = latency.read_requests(points)
        metrics = analyze_run(requests)
        # A probe that fell behind its arrival rate under-samples the stall.
        metrics["droppedProbeIterations"] = latency.read_dropped_iterations(points)
        runs.append(
            {
                "name": run_file.parent.name,
                "record": record,
                "metrics": metrics,
                "requests": requests,
            }
        )
    if not runs:
        raise SystemExit(f"no runs found under {source}")
    return runs


def representative(runs: list[dict]) -> dict:
    """The run whose worst /health latency is the median of its variant."""
    ordered = sorted(runs, key=lambda run: run["metrics"]["healthDuringBatch"]["maxMs"])
    return ordered[(len(ordered) - 1) // 2]


def write_runs_csv(path: Path, runs: list[dict]) -> None:
    columns = [
        "run", "variant", "commit", "users", "batch_run_create_ms", "batch_build_ms",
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
        writer.writerow(["variant", "run", "request", "sent_offset_s", "latency_ms", "status"])
        for variant, run in chosen.items():
            start = next(r for r in run["requests"] if r.name == "batch_run_create").sent_at
            for request in run["requests"]:
                if request.name in ("health", "batch_run_create", "batch_build"):
                    writer.writerow(
                        [
                            variant, run["name"], request.name,
                            f"{request.sent_at - start:.3f}", f"{request.latency_ms:.3f}",
                            request.status,
                        ]
                    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="directory holding the raw run directories")
    parser.add_argument("output", type=Path, help="evidence directory to write into")
    args = parser.parse_args()

    runs = load_runs(args.source)
    variants: dict[str, list[dict]] = {}
    for run in runs:
        variants.setdefault(run["record"]["variant"], []).append(run)
    chosen = {variant: representative(items) for variant, items in variants.items()}

    args.output.mkdir(parents=True, exist_ok=True)
    write_runs_csv(args.output / "runs.csv", runs)
    write_timeseries_csv(args.output / "health-timeseries.csv", chosen)
    environment_file = args.source / "environment.json"
    analysis = {
        "environment": json.loads(environment_file.read_text()) if environment_file.exists() else None,
        "variants": {
            variant: {
                "commit": items[0]["record"]["commit"],
                "users": items[0]["record"]["users"],
                "representativeRun": chosen[variant]["name"],
                "aggregate": aggregate(items),
            }
            for variant, items in variants.items()
        },
        "runs": [
            {"run": run["name"], "record": run["record"], "metrics": run["metrics"]} for run in runs
        ],
    }
    (args.output / "analysis.json").write_text(json.dumps(analysis, indent=2) + "\n")
    for variant, details in analysis["variants"].items():
        aggregate_ = details["aggregate"]
        print(
            f"{variant}: {aggregate_['passedRuns']}/{aggregate_['runs']} runs passed, "
            f"health max median {aggregate_['healthDuringMaxMs']['median']} ms, "
            f"p99 median {aggregate_['healthDuringP99Ms']['median']} ms"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
