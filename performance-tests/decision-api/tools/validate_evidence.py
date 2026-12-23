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


CHECKS: dict[str, Callable[[dict, Path], None]] = {
    "event-loop-blocking-v1": _check_event_loop_blocking,
    "concurrent-duplicate-runs-v1": _check_concurrent_duplicate_runs,
    "connection-pool-v1": _check_connection_pool,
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
