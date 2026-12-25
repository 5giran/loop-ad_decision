#!/usr/bin/env python3
"""Validate the committed Decision API load-experiment evidence.

For every experiment in evidence/experiment-index.json this checks that

  - the index, summary.json and report.md agree and the claim scope is the
    fixed local before/after scope;
  - the derived files (CSV, SVG) are the ones the summary was written with;
  - the pass criteria are the pre-registered ones, and every verdict and
    aggregate in the summary can be recomputed from the committed per-run table;
  - the measurement code existed, with the recorded content, at the commit the
    measurement ran at (skipped with a note when this clone lacks that commit).

With --verify-local-artifacts it also checks the ignored raw measurement files
against the sizes and hashes recorded in the summary.

The recomputation here is written independently of the analysis scripts on
purpose: it must not inherit their mistakes.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import statistics
import subprocess
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE_ROOT = ROOT / "performance-tests" / "decision-api" / "evidence"
INDEX_PATH = EVIDENCE_ROOT / "experiment-index.json"
CLAIM_SCOPE = "local_single_node_before_after_only"


def _load_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return payload


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _same(name: str, recorded: object, recomputed: object) -> None:
    _require(recorded == recomputed, f"{name}: summary says {recorded}, the runs give {recomputed}")


def _close(name: str, recorded: float, recomputed: float) -> None:
    _require(
        math.isclose(recorded, recomputed, abs_tol=0.0015),
        f"{name}: summary says {recorded}, the runs give {round(recomputed, 3)}",
    )


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


# --- event-loop-blocking-v1 --------------------------------------------------

# Fixed in the report before any measured run. Changing them here and in the
# summary at the same time is the only way to move them, which a review sees.
EVENT_LOOP_CRITERIA = {
    "healthMaxMsBelow": 5000.0,
    "healthP99MsAtMost": 100.0,
    "requiredRunsPerVariant": 5,
}
EVENT_LOOP_AGGREGATES = {
    "healthDuringMaxMs": "health_during_max_ms",
    "healthDuringP99Ms": "health_during_p99_ms",
    "batchTotalSeconds": "batch_total_s",
}


def _check_event_loop_blocking(summary: dict, directory: Path) -> None:
    _require(
        summary["criteria"] == EVENT_LOOP_CRITERIA,
        f"criteria differ from the pre-registered values: {summary['criteria']}",
    )
    rows = _read_csv(directory / "runs.csv")
    by_variant: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        meets = (
            float(row["health_during_max_ms"]) < EVENT_LOOP_CRITERIA["healthMaxMsBelow"]
            and float(row["health_during_p99_ms"]) <= EVENT_LOOP_CRITERIA["healthP99MsAtMost"]
        )
        _require(
            (row["passed"] == "True") == meets,
            f"{row['run']}: passed is {row['passed']} but its /health latencies say {meets}",
        )
        _require(row["dropped_probe_iterations"] == "0", f"{row['run']}: probe arrivals were dropped")
        by_variant.setdefault(row["variant"], []).append(row)

    variants = summary["variants"]
    _same("variants", sorted(variants), sorted(by_variant))
    for variant, items in by_variant.items():
        recorded = variants[variant]
        passed_runs = sum(row["passed"] == "True" for row in items)
        _same(f"{variant}.runs", recorded["runs"], len(items))
        _same(f"{variant}.passedRuns", recorded["passedRuns"], passed_runs)
        _same(f"{variant}.passed", recorded["passed"], passed_runs == len(items))
        _same(f"{variant}.commit", recorded["commit"][:12], items[0]["commit"])
        for key, column in EVENT_LOOP_AGGREGATES.items():
            values = [float(row[column]) for row in items]
            for statistic, function in (("median", statistics.median), ("min", min), ("max", max)):
                _close(f"{variant}.{key}.{statistic}", recorded[key][statistic], function(values))

    required = EVENT_LOOP_CRITERIA["requiredRunsPerVariant"]
    if any(len(by_variant.get(name, [])) < required for name in ("before", "after")):
        status = "incomplete"
    elif variants["before"]["passed"]:
        status = "no_issue_found"
    else:
        status = "passed" if variants["after"]["passed"] else "fix_incomplete"
    _same("status", summary["status"], status)
    _same(
        "decision",
        summary["decision"],
        {
            "blockingObservedBeforeFix": "before" in variants and not variants["before"]["passed"],
            "fixMeetsCriteria": "after" in variants and variants["after"]["passed"],
        },
    )

    # The plotted series must be the run the table calls representative.
    series = _read_csv(directory / "health-timeseries.csv")
    for variant, recorded in variants.items():
        run_name = recorded["representativeRun"]
        during = [
            float(row["latency_ms"])
            for row in series
            if row["variant"] == variant and row["request"] == "health" and row["phase"] == "batch"
        ]
        _require(bool(during), f"{variant}: no /health probes in the plotted batch window")
        _require(
            {row["run"] for row in series if row["variant"] == variant} == {run_name},
            f"{variant}: plotted series is not {run_name}",
        )
        table_row = next(row for row in rows if row["run"] == run_name)
        _close(f"{run_name}.health_during_max_ms", float(table_row["health_during_max_ms"]), max(during))
        _same(f"{run_name}.health_during_count", int(table_row["health_during_count"]), len(during))


# --- concurrent-duplicate-runs-v1 --------------------------------------------

DUPLICATE_RUN_CRITERIA = {
    "expectedRows": {"promotionRuns": 1, "adExperiments": 2, "runTargetBindings": 2},
    "requestTimeoutSeconds": 120,
    "healthProbeTimeoutSeconds": 5,
    "requiredRunsPerCell": 5,
    "judgedVariant": "after",
}
DUPLICATE_RUN_LEVELS = (1, 10, 50, 200)


def _duplicate_run_cause(row: dict[str, str]) -> str:
    if int(row["status_other"]):
        return "other"
    if int(row["no_response"]):
        return "no_response"
    if int(row["connection_errors"]):
        return "connection_error"
    failed = int(row["status_500"])
    if not failed:
        return "none"
    explained = (
        int(row["logged_http_500"]) == failed
        and int(row["logged_connection_limit_errors"]) == failed
        and int(row["logged_exceptions"]) == failed
    )
    return "connection_limit" if explained else "other"


def _check_concurrent_duplicate_runs(summary: dict, directory: Path) -> None:
    _require(
        summary["criteria"] == DUPLICATE_RUN_CRITERIA,
        f"criteria differ from the pre-registered values: {summary['criteria']}",
    )
    expected = DUPLICATE_RUN_CRITERIA["expectedRows"]
    rows = _read_csv(directory / "runs.csv")
    cells: dict[tuple[str, str], list[dict[str, str]]] = {}
    for row in rows:
        name = row["run"]
        counted = sum(
            int(row[column])
            for column in ("status_200", "status_500", "no_response", "connection_errors", "status_other")
        )
        _same(f"{name}.requests", int(row["requests"]), counted)
        answered = int(row["status_200"]) == int(row["concurrency"]) == int(row["requests"])
        _same(f"{name}.all_answered_200", row["all_answered_200"] == "True", answered)
        _same(f"{name}.same_run_id", row["same_run_id"] == "True", int(row["distinct_run_ids"]) <= 1)
        counts_match = (
            int(row["db_promotion_runs"]) == expected["promotionRuns"]
            and int(row["db_ad_experiments"]) == expected["adExperiments"]
            and int(row["db_run_target_bindings"]) == expected["runTargetBindings"]
        )
        # The table does not hold the stored run id, so only one direction can be
        # recomputed: rows cannot be complete unless the counts are the expected ones.
        _require(
            row["rows_complete"] != "True" or counts_match,
            f"{name}.rows_complete is True but the stored row counts are not the expected ones",
        )
        flags = [row[key] == "True" for key in ("all_answered_200", "same_run_id", "rows_complete", "alive_after_burst")]
        _same(f"{name}.passed", row["passed"] == "True", all(flags))
        _same(f"{name}.non_200_cause", row["non_200_cause"], _duplicate_run_cause(row))
        cells.setdefault((row["variant"], row["concurrency"]), []).append(row)

    variants = summary["variants"]
    _same("variants", sorted(variants), sorted({variant for variant, _ in cells}))
    recomputed: dict[str, dict[str, dict]] = {}
    for (variant, level), items in cells.items():
        label = f"{variant}.{level}"
        recorded = variants[variant]["levels"].get(level)
        _require(recorded is not None, f"{label} has measured bursts but is missing from the summary")

        def count(*columns: str, items: list[dict[str, str]] = items) -> int:
            return sum(all(row[column] == "True" for column in columns) for row in items)

        cell = {
            "runs": len(items),
            "passedRuns": count("passed"),
            "allAnswered200Runs": count("all_answered_200"),
            "sameRunIdRuns": count("same_run_id"),
            "rowsCompleteRuns": count("rows_complete"),
            "aliveAfterBurstRuns": count("alive_after_burst"),
            "convergedAndAliveRuns": count("same_run_id", "rows_complete", "alive_after_burst"),
            "responses": {
                key: sum(int(row[column]) for row in items)
                for key, column in (
                    ("200", "status_200"), ("500", "status_500"), ("noResponse", "no_response"),
                    ("connectionError", "connection_errors"), ("other", "status_other"),
                )
            },
            "non200Causes": sorted({row["non_200_cause"] for row in items}),
        }
        for key, value in cell.items():
            _same(f"{label}.{key}", recorded[key], value)
        for key, column in (
            ("latencyP50Ms", "latency_p50_ms"), ("latencyMaxMs", "latency_max_ms"),
            ("peakConnections", "peak_connections"), ("lostInsertRace", "lost_insert_race"),
        ):
            values = [float(row[column]) for row in items]
            for statistic, function in (("median", statistics.median), ("min", min), ("max", max)):
                _close(f"{label}.{key}.{statistic}", recorded[key][statistic], function(values))
        recomputed.setdefault(variant, {})[level] = cell
    for variant, details in variants.items():
        _same(f"{variant}.levels", sorted(details["levels"]), sorted(recomputed[variant]))
        _same(
            f"{variant}.passed",
            details["passed"],
            all(cell["passedRuns"] == cell["runs"] for cell in recomputed[variant].values()),
        )

    # The pre-registered outcome rule, applied to the judged variant only.
    judged = [recomputed.get("after", {}).get(str(level)) for level in DUPLICATE_RUN_LEVELS]
    if any(cell is None or cell["runs"] < DUPLICATE_RUN_CRITERIA["requiredRunsPerCell"] for cell in judged):
        status = "incomplete"
    elif all(cell["passedRuns"] == cell["runs"] for cell in judged):
        status = "no_issue_found"
    else:
        safe = all(cell["convergedAndAliveRuns"] == cell["runs"] for cell in judged)
        causes = {cause for cell in judged for cause in cell["non200Causes"]} - {"none"}
        status = "follow_up_required" if safe and causes <= {"connection_limit"} else "issue_found"
    _same("status", summary["status"], status)

    # An earlier pass kept for the record: its table must be hash-checked like
    # any other derived file, and the count quoted for it must be its row count.
    superseded = summary.get("supersededMeasurement")
    if superseded is not None:
        listed = {item["path"] for item in summary["derivedEvidence"]}
        _require(superseded["table"] in listed, "the superseded table has no recorded hash")
        _same("supersededMeasurement.runs", superseded["runs"], len(_read_csv(directory / superseded["table"])))


# --- connection-pool-v1 ------------------------------------------------------

CONNECTION_POOL_CRITERIA = {
    "durationSeconds": 30,
    "requestTimeoutSeconds": 60,
    "healthTimeoutMs": 5000,
    "requiredRunsPerCell": 5,
    "closeEnoughRatio": 0.95,
    "clearlyFasterRatio": 1.05,
    "baselineVariant": "baseline",
    "noPoolVariant": "lazy-no-pool",
    "poolVariants": {"pool-5": 5, "pool-10": 10, "pool-20": 20},
    "referenceVariants": ["eager-pool-10"],
}
CONNECTION_POOL_CELLS = tuple(
    f"{endpoint}/{level}" for endpoint in ("run_create", "evaluate") for level in (10, 50, 100, 200)
)
# Pool size column of each variant: no pool configured, pool turned off, or a size.
CONNECTION_POOL_SIZES = {"baseline": "", "eager-pool-10": "10", "lazy-no-pool": "0"} | {
    name: str(size) for name, size in CONNECTION_POOL_CRITERIA["poolVariants"].items()
}
CONNECTION_POOL_STATUS_COLUMNS = (
    ("200", "status_200"), ("500", "status_500"), ("503", "status_503"), ("noResponse", "no_response"),
    ("connectionError", "connection_errors"), ("other", "status_other"),
)
CONNECTION_POOL_AGGREGATES = (
    ("throughputPerSecond", "throughput_per_second"), ("errorRatePercent", "error_rate_percent"),
    ("latencyP50Ms", "latency_p50_ms"), ("latencyP95Ms", "latency_p95_ms"), ("latencyP99Ms", "latency_p99_ms"),
    ("peakConnections", "peak_connections"), ("peakPoolConnections", "peak_pool_connections"),
    ("peakOtherConnections", "peak_other_connections"),
    ("healthP99Ms", "health_p99_ms"), ("healthMaxMs", "health_max_ms"),
)


def _connection_pool_decision(cells: dict[str, dict[str, dict]]) -> dict:
    """The pre-registered rules, applied to the recomputed per-cell aggregates."""
    criteria = CONNECTION_POOL_CRITERIA
    pools = criteria["poolVariants"]
    baseline, no_pool = criteria["baselineVariant"], criteria["noPoolVariant"]
    required = [baseline, no_pool, *criteria["referenceVariants"], *pools]
    missing = []
    for name in sorted(required, key=list(CONNECTION_POOL_SIZES).index):
        for key in CONNECTION_POOL_CELLS:
            runs = cells.get(name, {}).get(key, {}).get("runs", 0)
            if runs < criteria["requiredRunsPerCell"]:
                missing.append(f"{name} {key}: {runs} of {criteria['requiredRunsPerCell']} runs")
    if missing:
        return {"status": "incomplete", "missing": missing}

    def all_runs(name: str, field: str = "passedRuns") -> list[str]:
        return [key for key in CONNECTION_POOL_CELLS if cells[name][key][field] == cells[name][key]["runs"]]

    def median(name: str, key: str) -> float:
        return cells[name][key]["throughputMedian"]

    everywhere = list(CONNECTION_POOL_CELLS)
    chosen = None
    for name in sorted(pools, key=pools.get):
        as_fast = all(
            median(name, key) >= criteria["closeEnoughRatio"] * max(median(other, key) for other in pools)
            for key in everywhere
        )
        if all_runs(name) == everywhere and as_fast:
            chosen = name
            break
    clearly_faster, adopted = 0, False
    if chosen is not None:
        clearly_faster = sum(
            median(chosen, key) >= criteria["clearlyFasterRatio"] * median(no_pool, key) for key in everywhere
        )
        never_slower = all(
            median(chosen, key) >= criteria["closeEnoughRatio"] * median(no_pool, key) for key in everywhere
        )
        adopted = never_slower and clearly_faster >= len(everywhere) / 2
    selected = chosen if adopted else no_pool
    compared = all_runs(baseline, "allAnswered200Runs")
    not_slower = all(
        median(selected, key) >= criteria["closeEnoughRatio"] * median(baseline, key) for key in compared
    )
    baseline_ok = all_runs(baseline) == everywhere
    selected_ok = all_runs(selected) == everywhere
    if baseline_ok:
        status = "no_issue_found"
    else:
        status = "passed" if selected_ok and not_slower else "fix_incomplete"
    return {
        "status": status,
        "baselineMeetsCriteria": baseline_ok,
        "poolSizeChosen": pools[chosen] if chosen else None,
        "cellsWherePoolIsClearlyFaster": clearly_faster,
        "poolAdopted": adopted,
        "selectedVariant": selected,
        "selectedMeetsCriteria": selected_ok,
        "cellsComparedWithBaseline": compared,
        "selectedNotSlowerThanBaseline": not_slower,
    }


def _check_connection_pool(summary: dict, directory: Path) -> None:
    criteria = CONNECTION_POOL_CRITERIA
    _require(
        summary["criteria"] == criteria,
        f"criteria differ from the pre-registered values: {summary['criteria']}",
    )
    rows = _read_csv(directory / "runs.csv")
    grouped: dict[str, dict[str, list[dict[str, str]]]] = {}
    per_run: dict[str, list[str]] = {}
    for row in rows:
        key = f"{row['endpoint']}/{row['vus']}"
        name = f"{row['run']} {key}"
        requests, succeeded = int(row["requests"]), int(row["status_200"])
        _same(f"{name}.requests", requests, sum(int(row[column]) for _, column in CONNECTION_POOL_STATUS_COLUMNS))
        _same(f"{name}.pool_size", row["pool_size"], CONNECTION_POOL_SIZES.get(row["variant"]))
        _same(f"{name}.all_answered_200", row["all_answered_200"] == "True", 0 < requests == succeeded)
        _close(f"{name}.error_rate_percent", float(row["error_rate_percent"]), 100 * (requests - succeeded) / requests)
        # Only responses that arrived within the duration count, so the table's
        # throughput can be lower than this bound but never higher.
        _require(
            float(row["throughput_per_second"]) <= succeeded / criteria["durationSeconds"] + 0.0015,
            f"{name}.throughput_per_second is more than its {succeeded} successful responses allow",
        )
        # The pool's own sessions are counted apart from every other connection.
        pooled, connections = int(row["peak_pool_connections"]), int(row["peak_connections"])
        _require(
            pooled <= connections,
            f"{name}.peak_pool_connections {pooled} is more than its {connections} connections",
        )
        within_pool = ""
        if row["pool_size"] not in ("", "0"):
            within_pool = str(pooled <= int(row["pool_size"]))
        else:
            _require(pooled == 0, f"{name}.peak_pool_connections {pooled} for a variant without a pool")
        _same(f"{name}.connections_within_pool", row["connections_within_pool"], within_pool)
        healthy = (
            int(row["health_requests"]) > 0
            and int(row["health_non_200"]) == 0
            and float(row["health_max_ms"]) < criteria["healthTimeoutMs"]
        )
        _same(f"{name}.health_within_timeout", row["health_within_timeout"] == "True", healthy)
        flags = [row[column] for column in ("all_answered_200", "connections_within_pool", "health_within_timeout")]
        _same(f"{name}.passed", row["passed"] == "True", all(flag == "True" for flag in flags if flag))
        grouped.setdefault(row["variant"], {}).setdefault(key, []).append(row)
        per_run.setdefault(row["run"], []).append(key)
    for run, keys in per_run.items():
        _require(sorted(keys) == sorted(CONNECTION_POOL_CELLS), f"{run} does not have every cell exactly once")

    variants = summary["variants"]
    _same("variants", sorted(variants), sorted(grouped))
    recomputed: dict[str, dict[str, dict]] = {}
    for variant, cells in grouped.items():
        _same(f"{variant}.cells", sorted(variants[variant]["cells"]), sorted(cells))
        for key, items in cells.items():
            label = f"{variant} {key}"
            recorded = variants[variant]["cells"][key]

            def count(column: str, items: list[dict[str, str]] = items) -> int:
                return sum(row[column] == "True" for row in items)

            bounded = items[0]["connections_within_pool"] != ""
            cell = {
                "runs": len(items),
                "passedRuns": count("passed"),
                "allAnswered200Runs": count("all_answered_200"),
                "connectionsWithinPoolRuns": count("connections_within_pool") if bounded else None,
                "healthWithinTimeoutRuns": count("health_within_timeout"),
                "responses": {
                    status: sum(int(row[column]) for row in items)
                    for status, column in CONNECTION_POOL_STATUS_COLUMNS
                },
                "connectionLimitErrors": sum(int(row["logged_connection_limit_errors"]) for row in items),
            }
            for field, value in cell.items():
                _same(f"{label}.{field}", recorded[field], value)
            for field, column in CONNECTION_POOL_AGGREGATES:
                values = [float(row[column]) for row in items if row[column] != ""]
                if not values:
                    _same(f"{label}.{field}", recorded[field], None)
                    continue
                _require(recorded[field] is not None, f"{label}.{field} is missing from the summary")
                for statistic, function in (("median", statistics.median), ("min", min), ("max", max)):
                    _close(f"{label}.{field}.{statistic}", recorded[field][statistic], function(values))
            cell["throughputMedian"] = statistics.median(float(row["throughput_per_second"]) for row in items)
            recomputed.setdefault(variant, {})[key] = cell

    decision = _connection_pool_decision(recomputed)
    _same("decision", summary["decision"], decision)
    _same("status", summary["status"], decision["status"])

    # Bursts of experiment 2 repeated afterwards, kept for the record: the
    # table must be hash-checked, each row must agree with itself, and the
    # counts quoted per variant must be the table's.
    check = summary.get("burstCheck")
    if check is not None:
        listed = {item["path"] for item in summary["derivedEvidence"]}
        _require(check["path"] in listed, "the burst check table has no recorded hash")
        counted: dict[str, dict] = {}
        for row in _read_csv(directory / check["path"]):
            label = row["run"]
            requests, answered = int(row["requests"]), int(row["status_200"])
            _same(f"{label}.all_answered_200", row["all_answered_200"] == "True", answered == requests)
            _same(
                f"{label}.passed",
                row["passed"] == "True",
                all(row[name] == "True" for name in
                    ("all_answered_200", "same_run_id", "rows_complete", "alive_after_burst")),
            )
            variant = counted.setdefault(
                row["variant"],
                {"commit": row["commit"], "concurrency": set(), "bursts": 0, "passedBursts": 0,
                 "requests": 0, "non200Responses": 0},
            )
            variant["concurrency"].add(int(row["concurrency"]))
            variant["bursts"] += 1
            variant["passedBursts"] += row["passed"] == "True"
            variant["requests"] += requests
            variant["non200Responses"] += requests - answered
        for variant in counted.values():
            variant["concurrency"] = sorted(variant["concurrency"])
        _same("burstCheck.variants", check["variants"], counted)

    # Trials of the pool's recovery after a full disconnect, also kept for the
    # record: every trial must have dropped the whole pool, and the counts and
    # times quoted per variant must be the table's.
    check = summary.get("recoveryCheck")
    if check is not None:
        listed = {item["path"] for item in summary["derivedEvidence"]}
        _require(check["path"] in listed, "the recovery check table has no recorded hash")
        trials: dict[str, list[dict[str, str]]] = {}
        for row in _read_csv(directory / check["path"]):
            _require(
                int(row["dropped_sessions"]) == check["poolSize"],
                f"{row['variant']} trial {row['trial']} dropped {row['dropped_sessions']} "
                f"of {check['poolSize']} pool sessions",
            )
            trials.setdefault(row["variant"], []).append(row)
        recounted = {}
        for name, rows in trials.items():
            seconds = [float(row["first_seconds"]) for row in rows]
            recounted[name] = {
                "commit": rows[0]["commit"],
                "trials": len(rows),
                "firstAnswered200": sum(row["first_status"] == "200" for row in rows),
                "firstSecondsMedian": round(statistics.median(seconds), 3),
                "firstSecondsMin": min(seconds),
                "firstSecondsMax": max(seconds),
                "nextAnswered200": sum(row["next_status"] == "200" for row in rows),
            }
        _same("recoveryCheck.variants", check["variants"], recounted)


# --- assignment-batch-profile-v1 ------------------------------------------------

BATCH_PROFILE_CRITERIA = {
    "requiredRunsPerSize": 5,
    "overHalfShare": 0.5,
    "proportionalExponent": [0.8, 1.2],
    "fixRuleHalf": 0.5,
    "fixedStageRatio": 0.5,
    "beforeVariant": "before",
    "afterVariant": "after",
}
# The rule for choosing between ways to rewrite the statement to fix, also
# fixed in the report before any measured run.
BATCH_PROFILE_CANDIDATE_RULE = {
    "sizes": [100_000, 500_000],
    "statistics": ["analyzed", "none"],
    "limitRatio": 0.5,
    "pickUsers": 500_000,
}
# A run whose memory samples, taken every half second, have a longer break than
# this was interrupted by the machine stopping and cannot count.
BATCH_PROFILE_SAMPLE_GAP_LIMIT_SECONDS = 30.0
BATCH_PROFILE_SIZES = (100_000, 500_000, 1_000_000)
BATCH_PROFILE_REQUESTS = ("run_create", "build")
BATCH_PROFILE_PYTHON_KINDS = ("service", "python", "framework")
BATCH_PROFILE_RESULT_COLUMNS = (
    ("adExperimentUnits", "experiment_units", int),
    ("userSegmentAssignments", "serving_assignments", int),
    ("adExperimentUnitsFingerprint", "experiment_units_fingerprint", str),
    ("userSegmentAssignmentsFingerprint", "serving_assignments_fingerprint", str),
)
_BATCH_WRITE = re.compile(r"^(INSERT|UPDATE|DELETE) ([\w.]+)$")
_BATCH_CALL = re.compile(r"^SELECT ([\w.]+)\(\)$")


def _spread_close(name: str, recorded: dict | None, values: list[float]) -> None:
    if not values:
        _same(name, recorded, None)
        return
    _require(recorded is not None, f"{name} is missing from the summary")
    for statistic, function in (("median", statistics.median), ("min", min), ("max", max)):
        _close(f"{name}.{statistic}", recorded[statistic], function(values))


def _exponents(points: list[tuple[int, float]]) -> list[tuple[int, int, float]]:
    growth = []
    for (small, low), (large, high) in zip(points, points[1:]):
        if low > 0 and high > 0:
            growth.append((small, large, math.log(high / low) / math.log(large / small)))
    return growth


def _exponents_close(name: str, recorded: list[dict], points: list[tuple[int, float]]) -> list[float]:
    recomputed = _exponents(points)
    _same(f"{name} sizes", [(item["fromUsers"], item["toUsers"]) for item in recorded],
          [(small, large) for small, large, _ in recomputed])
    for item, (_, _, exponent) in zip(recorded, recomputed):
        _close(f"{name} {item['fromUsers']}-{item['toUsers']}", item["exponent"], exponent)
    return [exponent for _, _, exponent in recomputed]


def _batch_schema_share(target: dict, diagnosis: dict) -> float | None:
    """The share of the stage's time inside the schema functions it runs, from the diagnosis file."""
    seconds = next(
        (
            stage["seconds"]
            for stage in diagnosis["stages"]
            if (stage["request"], stage["name"]) == (target["request"], target["stage"])
        ),
        0.0,
    )
    triggers = diagnosis["triggers"]
    label = target["stage"].rsplit(" #", 1)[0]
    if target["stage"] == "COMMIT":
        names = {trigger["function"] for trigger in triggers if trigger["deferred"]}
    elif _BATCH_CALL.match(label):
        names = {_BATCH_CALL.match(label).group(1)}
    elif _BATCH_WRITE.match(label):
        verb, table = _BATCH_WRITE.match(label).groups()
        names = {
            trigger["function"]
            for trigger in triggers
            if trigger["table"] == table.rsplit(".", 1)[-1] and verb in trigger["events"] and not trigger["deferred"]
        }
    else:
        names = set()
    inside = sum(item["totalSeconds"] for item in diagnosis["functions"] if item["function"] in names)
    return inside / seconds if seconds else None


def _batch_profile_decision(sizes: dict[str, dict[int, dict]], diagnosis: dict | None, after_stage: str | None) -> dict:
    """The pre-registered rules, applied to what the tables give for each variant and size."""
    criteria = BATCH_PROFILE_CRITERIA
    required = criteria["requiredRunsPerSize"]

    def missing(variant: str) -> list[str]:
        have = {users: size["runs"] for users, size in sizes.get(variant, {}).items()}
        return [
            f"{variant} {users} users: {have.get(users, 0)} of {required} runs"
            for users in BATCH_PROFILE_SIZES
            if have.get(users, 0) < required
        ]

    def complete(variant: str) -> dict[int, dict]:
        return {
            users: size
            for users, size in sizes.get(variant, {}).items()
            if size["runs"] >= required and size["outcomes"].get("completed", 0) == size["runs"]
        }

    before = criteria["beforeVariant"]
    lacking = missing(before)
    if lacking:
        return {"status": "incomplete", "missing": lacking}
    measured = complete(before)
    if not measured:
        return {"status": "incomplete", "missing": ["a size at which every run completed"]}
    users = max(measured)
    top = measured[users]["top"]
    target = {"users": users, "request": top["request"], "stage": top["name"], "kind": top["kind"],
              "seconds": top["seconds"], "shareOfBatch": top["shareOfBatch"],
              "cpuShare": top["cpuShare"], "waitShare": top["waitShare"]}
    share = _batch_schema_share(target, diagnosis) if diagnosis is not None else None
    half = criteria["fixRuleHalf"]
    if target["kind"] in BATCH_PROFILE_PYTHON_KINDS:
        rule = "python"
    elif target["kind"] == "commit":
        rule = "contract_schema"
    elif target["cpuShare"] is not None and target["cpuShare"] >= half:
        rule = "python"
    elif share is None:
        # Only a stage that can run schema functions needs the diagnosis:
        # a write (triggers) or a function call. COMMIT was ruled on above.
        label = target["stage"].rsplit(" #", 1)[0]
        rule = None if _BATCH_CALL.match(label) or _BATCH_WRITE.match(label) else "statement"
    else:
        rule = "contract_schema" if share >= half else "statement"
    decision = {"fixTarget": target, "schemaFunctionShare": share, "fixRule": rule}
    if rule is None:
        return decision | {
            "status": "incomplete",
            "missing": ["the share of the largest stage's time spent in schema functions"],
        }
    if rule == "contract_schema":
        return decision | {"status": "follow_up_required"}
    after = criteria["afterVariant"]
    lacking = missing(after)
    if lacking:
        return decision | {"status": "incomplete", "missing": lacking}
    after_stage = after_stage or target["stage"]
    fixed = complete(after)
    comparison = []
    for size_users in sorted(measured):
        if size_users not in fixed:
            continue
        was = measured[size_users]["stageSeconds"].get((target["request"], target["stage"]), 0.0)
        now = fixed[size_users]["stageSeconds"].get((target["request"], after_stage), 0.0)
        ratio = now / was if was else None
        same = len(measured[size_users]["results"]) == 1 and measured[size_users]["results"] == fixed[size_users]["results"]
        comparison.append(
            {
                "users": size_users, "beforeSeconds": was, "afterSeconds": now, "ratio": ratio,
                "sameResult": same,
                "passed": same and ratio is not None and ratio <= criteria["fixedStageRatio"],
            }
        )
    passed = bool(comparison) and all(item["passed"] for item in comparison)
    return decision | {
        "afterStage": after_stage,
        "comparison": comparison,
        "status": "passed" if passed else "fix_incomplete",
    }


def _same_decision(recorded: dict, recomputed: dict) -> None:
    """Compare two decisions: exactly where they are words and counts, closely where they are measured."""
    _same("decision fields", sorted(recorded), sorted(recomputed))
    for field in ("status", "missing", "fixRule", "afterStage"):
        _same(f"decision.{field}", recorded.get(field), recomputed.get(field))
    if "fixTarget" in recomputed:
        was, now = recorded["fixTarget"], recomputed["fixTarget"]
        for field in ("users", "request", "stage", "kind"):
            _same(f"decision.fixTarget.{field}", was[field], now[field])
        for field in ("seconds", "shareOfBatch", "cpuShare", "waitShare"):
            if now[field] is None or was[field] is None:
                _same(f"decision.fixTarget.{field}", was[field], now[field])
            else:
                _close(f"decision.fixTarget.{field}", was[field], now[field])
        if recomputed["schemaFunctionShare"] is None or recorded["schemaFunctionShare"] is None:
            _same("decision.schemaFunctionShare", recorded["schemaFunctionShare"], recomputed["schemaFunctionShare"])
        else:
            _close("decision.schemaFunctionShare", recorded["schemaFunctionShare"], recomputed["schemaFunctionShare"])
    if "comparison" in recomputed:
        _same("decision.comparison sizes", [item["users"] for item in recorded["comparison"]],
              [item["users"] for item in recomputed["comparison"]])
        for was, now in zip(recorded["comparison"], recomputed["comparison"]):
            label = f"decision.comparison {now['users']}"
            for field in ("sameResult", "passed"):
                _same(f"{label}.{field}", was[field], now[field])
            for field in ("beforeSeconds", "afterSeconds", "ratio"):
                if now[field] is None or was[field] is None:
                    _same(f"{label}.{field}", was[field], now[field])
                else:
                    _close(f"{label}.{field}", was[field], now[field])


def _check_candidate_selection(
    selection: dict,
    table: list[dict[str, str]],
    *,
    before: dict[int, dict],
    decision: dict,
    fix_commits: list[str],
    listed: set[str],
) -> None:
    """Choose between the candidates again from candidates.csv and the times of the runs before.

    before maps a size to what the runs of the code as it is gave there;
    fix_commits are the commits of the runs of the fix, if it was measured.
    """
    rule = BATCH_PROFILE_CANDIDATE_RULE
    _require(
        selection["rule"] == rule,
        f"candidateSelection.rule differs from the pre-registered values: {selection['rule']}",
    )
    _require(selection["path"] in listed, f"{selection['path']} has no recorded hash")
    target = decision.get("fixTarget")
    _require(target is not None, "candidates were chosen between although there is no stage to fix")
    _same("candidateSelection.targetStage", selection["targetStage"], target["stage"])
    recorded = {item["name"]: item for item in selection["candidates"]}
    names = list(dict.fromkeys(row["candidate"] for row in table))
    _same("candidateSelection candidates", list(recorded), names)

    found: dict[str, dict] = {}
    for name in names:
        own = [row for row in table if row["candidate"] == name]
        judged: list[tuple[dict[str, str], bool]] = []
        for users in rule["sizes"]:
            _require(users in before, f"the runs before have no times at {users} users to hold {name} against")
            medians = before[users]["stageSeconds"]
            for state in rule["statistics"]:
                for request in BATCH_PROFILE_REQUESTS:
                    was = medians.get((request, target["stage"]), 0.0)
                    if was <= 0:
                        continue  # this request did not run the statement before
                    match = [
                        row for row in own
                        if (int(row["users"]), row["statistics"], row["request"]) == (users, state, request)
                    ]
                    _require(
                        len(match) == 1,
                        f"{name} has {len(match)} times for {request} at {users} users, statistics {state}",
                    )
                    row = match[0]
                    label = f"{name} {users} {state} {request}"
                    limit = was * rule["limitRatio"]
                    _close(f"{label}.before_median_seconds", float(row["before_median_seconds"]), was)
                    _close(f"{label}.limit_seconds", float(row["limit_seconds"]), limit)
                    within = float(row["seconds"]) <= limit
                    _same(f"{label}.within_limit", row["within_limit"], str(within))
                    judged.append((row, within))
        _same(f"{name}: rows in candidates.csv", len(own), len(judged))
        for field in ("commit", "stage"):
            values = sorted({row[field] for row, _ in judged})
            _same(f"candidateSelection.{name}.{field}", [recorded[name][field]], values)
        discarded = not all(within for _, within in judged)
        _same(f"candidateSelection.{name}.discarded", recorded[name]["discarded"], discarded)
        longest = max(float(row["seconds"]) for row, _ in judged if int(row["users"]) == rule["pickUsers"])
        _close(f"candidateSelection.{name}.longestSecondsAtPickUsers",
               recorded[name]["longestSecondsAtPickUsers"], longest)
        found[name] = {"discarded": discarded, "longest": longest, "commit": judged[0][0]["commit"],
                       "stage": judged[0][0]["stage"]}

    remaining = sorted((item["longest"], name) for name, item in found.items() if not item["discarded"])
    chosen = remaining[0][1] if remaining else None
    _same("candidateSelection.chosen", selection["chosen"], chosen)
    if fix_commits:
        _require(chosen is not None, "a fix was measured although the rule chose no candidate")
        # runs.csv keeps the first 12 characters of a commit.
        _require(
            [commit[:12] for commit in fix_commits] == [found[chosen]["commit"][:12]],
            f"the measured fix is commit {fix_commits[0][:12]}, "
            f"the chosen candidate {chosen} is commit {found[chosen]['commit'][:12]}",
        )
        # Until every run of the fix is in, nothing is compared yet and there is no stage to check.
        if "comparison" in decision:
            _same("decision.afterStage against the chosen candidate", decision["afterStage"], found[chosen]["stage"])


def _check_assignment_batch_profile(summary: dict, directory: Path) -> None:
    criteria = BATCH_PROFILE_CRITERIA
    _require(
        summary["criteria"] == criteria,
        f"criteria differ from the pre-registered values: {summary['criteria']}",
    )
    rows = _read_csv(directory / "runs.csv")
    stages_of: dict[str, list[dict[str, str]]] = {}
    for stage in _read_csv(directory / "stages.csv"):
        stages_of.setdefault(stage["run"], []).append(stage)

    cells: dict[str, dict[int, list[dict[str, str]]]] = {}
    for row in rows:
        name = row["run"]
        _require(row["outcome"] in ("completed", "out_of_memory"), f"{name}.outcome {row['outcome']} is not a result")
        gap = row.get("longest_sample_gap_seconds")
        _require(
            not gap or float(gap) <= BATCH_PROFILE_SAMPLE_GAP_LIMIT_SECONDS,
            f"{name} counts although the machine stopped during it: {gap} s between two memory samples",
        )
        timed = row["timers"] == "True"
        measured = row["outcome"] == "completed" and timed
        cells.setdefault(row["variant"], {}).setdefault(int(row["users"]), []).append(row)
        if row["outcome"] == "completed":
            for column in ("experiment_units", "serving_assignments"):
                if timed:
                    _same(f"{name}.{column}", int(row[column]), int(row["targeted_users"]))
        if not measured:
            _require(row["batch_seconds"] == "", f"{name}.batch_seconds is stated for a run that was not profiled")
            _require(name not in stages_of, f"{name} has stages although it was not profiled")
            continue
        _close(
            f"{name}.batch_seconds", float(row["batch_seconds"]),
            sum(float(row[f"{request}_seconds"]) for request in BATCH_PROFILE_REQUESTS),
        )
        _same(
            f"{name}.memory_growth_bytes", int(row["memory_growth_bytes"]),
            int(row["memory_peak_bytes"]) - int(row["memory_baseline_bytes"]),
        )
        _require(name in stages_of, f"{name} has no stages in stages.csv")
        for request in BATCH_PROFILE_REQUESTS:
            added = sum(float(stage["seconds"]) for stage in stages_of[name] if stage["request"] == request)
            _require(
                math.isclose(added, float(row[f"{request}_seconds"]), abs_tol=0.002),
                f"{name}: the {request} stages add up to {round(added, 3)} s, the request took {row[f'{request}_seconds']} s",
            )

    variants = summary["variants"]
    _same("variants", sorted(variants), sorted(cells))
    recomputed: dict[str, dict[int, dict]] = {}
    for variant, by_size in cells.items():
        recorded_sizes = {size["users"]: size for size in variants[variant]["sizes"]}
        _same(f"{variant} sizes", sorted(recorded_sizes), sorted(by_size))
        growth_points: list[tuple[int, float]] = []
        time_points: list[tuple[int, float]] = []
        transactions = {item["users"]: item for item in variants[variant]["transactions"]}
        memory_sizes = {item["users"]: item for item in variants[variant]["memory"]["sizes"]}
        for users in sorted(by_size):
            items = by_size[users]
            label = f"{variant} {users}"
            recorded = recorded_sizes[users]
            outcomes: dict[str, int] = {}
            for row in items:
                outcomes[row["outcome"]] = outcomes.get(row["outcome"], 0) + 1
            _same(f"{label}.runs", recorded["runs"], len(items))
            _same(f"{label}.outcomes", recorded["outcomes"], outcomes)
            results = sorted(
                {
                    tuple(convert(row[column]) for _, column, convert in BATCH_PROFILE_RESULT_COLUMNS)
                    for row in items
                    if row["outcome"] == "completed" and row["experiment_units"] != ""
                },
                key=str,
            )
            profiled = [row for row in items if row["outcome"] == "completed" and row["batch_seconds"] != ""]
            if profiled:
                _same(
                    f"{label}.results",
                    [tuple(result[field] for field, _, _ in BATCH_PROFILE_RESULT_COLUMNS) for result in recorded["results"]],
                    results,
                )
            cell = {"runs": len(items), "outcomes": outcomes, "results": results}
            recomputed.setdefault(variant, {})[users] = cell
            _spread_close(f"{label}.batchSeconds", recorded["batchSeconds"],
                          [float(row["batch_seconds"]) for row in profiled])
            if not profiled:
                _same(f"{label}.time", recorded["time"], None)
                continue

            # Every stage over the runs of this size; a stage a run did not have took no time in it.
            seconds: dict[tuple[str, str], list[float]] = {}
            shares: dict[tuple[str, str], list[float]] = {}
            detail: dict[tuple[str, str], dict[str, list[float] | str]] = {}
            for index, row in enumerate(profiled):
                for stage in stages_of[row["run"]]:
                    key = (stage["request"], stage["stage"])
                    seconds.setdefault(key, [0.0] * len(profiled))[index] = float(stage["seconds"])
                    shares.setdefault(key, [0.0] * len(profiled))[index] = float(stage["share_of_batch"])
                    kept = detail.setdefault(key, {"kind": stage["kind"], "cpu": [], "wait": []})
                    for field, column in (("cpu", "cpu_seconds"), ("wait", "wait_seconds")):
                        if stage[column] != "":
                            kept[field].append(float(stage[column]))
            medians = {key: statistics.median(values) for key, values in seconds.items()}
            top_key = max(medians, key=medians.get)
            top = recorded["time"]["topStage"]
            _same(f"{label}.topStage", (top["request"], top["name"]), top_key)
            _close(f"{label}.topStage.seconds.median", top["seconds"]["median"], medians[top_key])
            top_share = statistics.median(shares[top_key])
            _close(f"{label}.topStage.shareOfBatch.median", top["shareOfBatch"]["median"], top_share)
            _same(f"{label}.overHalf", recorded["time"]["overHalf"], top_share >= criteria["overHalfShare"])

            def share_of(field: str, key: tuple[str, str] = top_key) -> float | None:
                values = detail[key][field]
                return statistics.median(values) / medians[key] if values and medians[key] else None

            cell |= {
                "stageSeconds": medians,
                "top": {
                    "request": top_key[0], "name": top_key[1], "kind": detail[top_key]["kind"],
                    "seconds": medians[top_key], "shareOfBatch": top_share,
                    "cpuShare": share_of("cpu"), "waitShare": share_of("wait"),
                },
            }
            time_points.append((users, statistics.median(float(row["batch_seconds"]) for row in profiled)))
            growth = [int(row["memory_growth_bytes"]) for row in profiled]
            growth_points.append((users, statistics.median(growth)))
            _require(users in memory_sizes, f"{label}: memory is missing from the summary")
            _spread_close(f"{label}.memory.growthBytes", memory_sizes[users]["growthBytes"], growth)
            _spread_close(f"{label}.memory.peakBytes", memory_sizes[users]["peakBytes"],
                          [int(row["memory_peak_bytes"]) for row in profiled])
            _require(users in transactions, f"{label}: transactions are missing from the summary")
            for request in BATCH_PROFILE_REQUESTS:
                stated = transactions[users]["requests"][request]
                for field, column in (
                    ("transactionSeconds", "transaction_seconds"),
                    ("commitSeconds", "commit_seconds"),
                    ("responseSeconds", "response_seconds"),
                ):
                    _spread_close(
                        f"{label}.{request}.{field}", stated[field],
                        [float(row[f"{request}_{column}"]) for row in profiled if row[f"{request}_{column}"] != ""],
                    )
                _same(
                    f"{label}.{request}.commitAfterResponse",
                    sorted(str(value) for value in stated["commitAfterResponse"]),
                    sorted({row[f"{request}_commit_after_response"] or "None" for row in profiled}),
                )
        _same(f"{variant} memory sizes", sorted(memory_sizes), [users for users, _ in growth_points])
        _same(f"{variant} transaction sizes", sorted(transactions), [users for users, _ in growth_points])
        _exponents_close(f"{variant} timeGrowth", variants[variant]["timeGrowth"], time_points)
        exponents = _exponents_close(f"{variant} memory exponents", variants[variant]["memory"]["exponents"], growth_points)
        low, high = criteria["proportionalExponent"]
        _same(
            f"{variant} memory.proportional", variants[variant]["memory"]["proportional"],
            all(low <= exponent <= high for exponent in exponents) if exponents else None,
        )

    # What the timers cost: the response times k6 saw, with and without them.
    plain = [row for row in rows if row["timers"] != "True" and row["outcome"] == "completed"]
    overhead = summary["timerOverhead"]
    if not plain:
        _same("timerOverhead", overhead, None)
    else:
        sizes = {int(row["users"]) for row in plain}
        _same("timerOverhead.users", [overhead["users"]] if overhead else None, sorted(sizes))
        timed = [
            row for row in rows
            if row["variant"] == criteria["beforeVariant"] and row["outcome"] == "completed"
            and int(row["users"]) == overhead["users"]
        ]
        _same("timerOverhead.runs", overhead["runs"], {"withTimers": len(timed), "withoutTimers": len(plain)})
        for request in BATCH_PROFILE_REQUESTS:
            column = f"k6_{request}_seconds"
            slow = statistics.median(float(row[column]) for row in timed)
            fast = statistics.median(float(row[column]) for row in plain)
            _close(f"timerOverhead.{request}.ratio", overhead["requests"][request]["ratio"], slow / fast)

    # The plan diagnoses are quoted in the report, not used for any answer:
    # each must be one of the files whose hash is recorded.
    listed = {item["path"] for item in summary["derivedEvidence"]}
    for plans in summary.get("planDiagnoses", []):
        _require(plans["path"] in listed, f"the plan diagnosis {plans['path']} has no recorded hash")

    diagnosis_path = directory / "function-diagnosis.json"
    diagnosis = _load_json(diagnosis_path) if diagnosis_path.is_file() else None
    decision = _batch_profile_decision(recomputed, diagnosis, summary["decision"].get("afterStage"))
    _same_decision(summary["decision"], decision)
    _same("status", summary["status"], decision["status"])

    # How the statement to fix was chosen among its candidate rewrites.
    selection = summary.get("candidateSelection")
    candidates_path = directory / "candidates.csv"
    if selection is None:
        _require(not candidates_path.is_file(), "candidates.csv is not explained by the summary")
    else:
        _check_candidate_selection(
            selection,
            _read_csv(directory / selection["path"]),
            before=recomputed.get(criteria["beforeVariant"], {}),
            decision=decision,
            fix_commits=sorted({row["commit"] for row in rows if row["variant"] == criteria["afterVariant"]}),
            listed=listed,
        )


CHECKS: dict[str, Callable[[dict, Path], None]] = {
    "event-loop-blocking-v1": _check_event_loop_blocking,
    "concurrent-duplicate-runs-v1": _check_concurrent_duplicate_runs,
    "connection-pool-v1": _check_connection_pool,
    "assignment-batch-profile-v1": _check_assignment_batch_profile,
}


# --- checks shared by every experiment ---------------------------------------


def _check_measurement_code(summary: dict, repository_root: Path) -> str | None:
    """Verify the recorded code against git; return a note when it cannot be checked."""
    commit = summary.get("harnessCommit")
    records = summary.get("measurementCode", [])
    if not commit or not records:
        return None
    known = subprocess.run(
        ["git", "-C", str(repository_root), "cat-file", "-e", f"{commit}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if known.returncode != 0:
        return f"{summary['id']}: measurement code not checked, commit {commit[:12]} is not in this clone"
    for record in records:
        shown = subprocess.run(
            ["git", "-C", str(repository_root), "show", f"{commit}:{record['path']}"],
            capture_output=True,
            check=False,
        )
        _require(shown.returncode == 0, f"{record['path']} does not exist at {commit[:12]}")
        _require(
            hashlib.sha256(shown.stdout).hexdigest() == record["sha256AtMeasurement"],
            f"measurement code hash mismatch at {commit[:12]}: {record['path']}",
        )
    return None


def validate(
    *,
    evidence_root: Path = EVIDENCE_ROOT,
    repository_root: Path = ROOT,
    verify_local_artifacts: bool = False,
) -> list[str]:
    index = _load_json(evidence_root / "experiment-index.json")
    experiments = index.get("experiments")
    _require(isinstance(experiments, list), "index.experiments must be an array")
    _require(index.get("experimentCount") == len(experiments), "index experimentCount does not match its entries")
    counts: dict[str, int] = {}
    for entry in experiments:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    _require(index.get("statusCounts") == counts, "index statusCounts do not match its entries")

    messages: list[str] = []
    for entry in experiments:
        summary_path = evidence_root / str(entry["summary"])
        report_path = evidence_root / str(entry["report"])
        _require(summary_path.is_file(), f"missing summary: {summary_path}")
        _require(report_path.is_file(), f"missing report: {report_path}")
        directory = summary_path.parent

        summary = _load_json(summary_path)
        _require(summary["claimScope"] == CLAIM_SCOPE, f"claim scope was widened: {summary['claimScope']}")
        for field in ("id", "experimentVersion", "status", "claimScope"):
            _require(summary[field] == entry[field], f"index {field} does not match the summary of {entry['id']}")

        for derived in summary["derivedEvidence"]:
            derived_path = directory / derived["path"]
            _require(derived_path.is_file(), f"missing derived evidence: {derived['path']}")
            _require(
                _sha256(derived_path) == derived["sha256"],
                f"derived evidence changed after the summary was written: {derived['path']}",
            )

        check = CHECKS.get(entry["id"])
        _require(check is not None, f"no validation is defined for {entry['id']}")
        check(summary, directory)

        note = _check_measurement_code(summary, repository_root)
        if note:
            messages.append(note)

        if verify_local_artifacts:
            for source in summary["sourceEvidence"]:
                source_path = repository_root / source["path"]
                _require(source_path.is_file(), f"missing local raw file: {source['path']}")
                _require(source_path.stat().st_size == source["bytes"], f"size mismatch: {source['path']}")
                _require(_sha256(source_path) == source["sha256"], f"hash mismatch: {source['path']}")

        messages.append(f"validated {entry['id']} ({entry['status']})")

    return messages


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--verify-local-artifacts",
        action="store_true",
        help="also verify the ignored local raw files by size and SHA-256",
    )
    args = parser.parse_args()
    for message in validate(verify_local_artifacts=args.verify_local_artifacts):
        print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
