"""Turn raw duplicate run-creation bursts into the committed evidence.

Reads the run directories written by run_duplicate_run_create.py and writes,
into the experiment's evidence directory:

  runs.csv            one row per valid burst
  summary.json        verdict, per-cell aggregates, provenance and hashes
  hang-diagnosis.txt  only with --diagnosis: a copy of what
                      diagnose_run_create_hang.py captured
  superseded-runs.csv only with --superseded: the bursts of an earlier pass
                      that was measured and then replaced

It also updates evidence/experiment-index.json.

The per-burst criteria, the discard rules and the rule that maps the outcome
to a status were fixed before measuring (see the experiment report). A burst
passes when every caller got HTTP 200 with the same run id, the promotion
holds exactly one run with all of its rows, and the API still answers /health.

Bursts that break a discard rule must be moved to <source>/invalid/ and
repeated; the analysis refuses to aggregate them and lists the moved ones in
the summary.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import statistics
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import evidence
import latency

EXPERIMENT_ID = "concurrent-duplicate-runs-v1"
EXPERIMENT_VERSION = "decision_api.concurrent-duplicate-runs.v1"
HYPOTHESIS = (
    "After the event-loop fix, N identical run-creation requests sent at the same instant "
    "converge on one run, and every caller gets that run back with HTTP 200."
)
LIMITATIONS = [
    "One local machine runs the API, PostgreSQL, ClickHouse and k6 together; response times and connection counts are not production numbers.",
    "Only the API container is limited (1 vCPU, 2048 MiB); PostgreSQL uses default settings, including max_connections = 100.",
    "The audience is synthetic (300 users) so that one run creation is short; a long run creation was not raced.",
    "200 concurrent requests is not an estimate of real traffic; it was chosen to exceed the connection limit.",
    "Connection counts are the largest value seen in 0.1 s samples, so short peaks can be missed.",
]
LEVELS = (1, 10, 50, 200)
REQUIRED_RUNS_PER_CELL = 5
EXPECTED_ROWS = {"promotionRuns": 1, "adExperiments": 2, "runTargetBindings": 2}
REQUEST_TIMEOUT_SECONDS = 120
HEALTH_PROBE_TIMEOUT_SECONDS = 5
MEASUREMENT_CODE = [
    "compose.demo.yml",
    "scripts/demo/seed.py",
    "performance-tests/decision-api/compose.perf.yml",
    "performance-tests/decision-api/k6/duplicate-run-create.js",
    "performance-tests/decision-api/tools/perf_stack.py",
    "performance-tests/decision-api/tools/run_duplicate_run_create.py",
]
RAW_FILES = ("run.json", "points.json", "k6.log", "api.log", "connections.log", "seed.log")
DIAGNOSIS_NAME = "hang-diagnosis.txt"
SUPERSEDED_NAME = "superseded-runs.csv"

_SAMPLE_LINE = re.compile(r"^\d+(\.\d+)?,\d+,\d+,\d+$")
_LOG_PREFIX = re.compile(r"^[\w.-]+\s+\| ?")


# k6's error code for a request that ran into the client timeout.
K6_REQUEST_TIMEOUT = 1050


@dataclass(frozen=True)
class Outcome:
    """What one caller got.

    `status` is the HTTP status, or 0 when no response came. `error_code` is
    k6's code for a failed request: it tells a request that waited for the
    whole client timeout from one whose connection was closed under it.
    """

    status: int
    run_id: str | None
    latency_ms: float
    error_code: int | None = None


def read_outcomes(points: Path) -> list[Outcome]:
    """One Outcome per run-creation request.

    k6 writes the status and run id (run_create_outcome) and the duration with
    the error code (http_req_duration) as separate points without a request
    id. Both carry the status, so durations are paired with outcomes of the
    same status. Outcomes of one status differ only in their run id, and only
    when the status is 200, where there is no error code to mix up.
    """
    results: list[tuple[int, str | None]] = []
    durations: dict[int, list[tuple[float, int | None]]] = {}
    with points.open(encoding="utf-8") as handle:
        for line in handle:
            if '"run_create' not in line:
                continue
            row = json.loads(line)
            if row.get("type") != "Point":
                continue
            tags = row["data"]["tags"]
            if row["metric"] == "run_create_outcome":
                run_id = tags.get("run_id")
                results.append((int(tags["status"]), None if run_id in (None, "none") else run_id))
            elif row["metric"] == "http_req_duration" and tags.get("name") == "run_create":
                code = tags.get("error_code")
                durations.setdefault(int(tags.get("status", 0)), []).append(
                    (float(row["data"]["value"]), int(code) if code else None)
                )
    outcomes = []
    for status, run_id in results:
        remaining = durations.get(status)
        if not remaining:
            raise ValueError(f"{points}: an outcome with status {status} has no recorded duration")
        duration, code = remaining.pop(0)
        outcomes.append(Outcome(status=status, run_id=run_id, latency_ms=duration, error_code=code))
    if any(durations.values()):
        raise ValueError(f"{points}: more run-creation durations than outcomes")
    return outcomes


def read_connection_samples(path: Path) -> list[tuple[float, int, int, int]]:
    """Samples of (epoch seconds, client connections, not idle, waiting on a lock)."""
    samples = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if _SAMPLE_LINE.match(line.strip()):
            moment, total, busy, waiting = line.strip().split(",")
            samples.append((float(moment), int(total), int(busy), int(waiting)))
    return samples


def summarize_api_log(path: Path) -> dict[str, object]:
    """Run-creation events, failed requests and the exceptions behind them.

    `prepared` counts requests that found no existing run and built one;
    `created` counts those whose insert won. The difference lost the insert
    race to a concurrent request.
    """
    events: Counter[str] = Counter()
    exceptions: Counter[str] = Counter()
    http_500 = connection_limit = 0
    in_traceback = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = _LOG_PREFIX.sub("", raw, count=1)
        if "too many clients" in text:
            connection_limit += 1
        if text.startswith("{"):
            in_traceback = False
            try:
                entry = json.loads(text)
            except ValueError:
                continue
            events[str(entry.get("event"))] += 1
            if (
                entry.get("event") == "http_request_completed"
                and entry.get("statusCode") == 500
                and str(entry.get("path", "")).endswith("/runs")
            ):
                http_500 += 1
        elif text.startswith("Traceback"):
            in_traceback = True
        elif in_traceback and text and not text[0].isspace():
            exceptions[text.partition(":")[0].strip()] += 1
            in_traceback = False
    return {
        "prepared": events["promotion_run_prepared"],
        "created": events["promotion_run_created"],
        "reused": events["promotion_run_reused"],
        "http500": http_500,
        "connectionLimitErrors": connection_limit,
        "exceptions": dict(sorted(exceptions.items())),
    }


def _non_200_cause(status_counts: dict[str, int], log: dict) -> str:
    """One label for why a burst had responses other than 200."""
    if status_counts["other"]:
        return "other"
    if status_counts["noResponse"]:
        return "no_response"
    if status_counts["connectionError"]:
        return "connection_error"
    failed = status_counts["500"]
    if not failed:
        return "none"
    explained = (
        log["http500"] == failed
        and log["connectionLimitErrors"] == failed
        and sum(log["exceptions"].values()) == failed
    )
    return "connection_limit" if explained else "other"


def analyze_burst(
    record: dict, outcomes: list[Outcome], *, samples: list[tuple[float, int, int, int]], log: dict
) -> dict:
    """Metrics and the pre-registered criteria for one burst."""
    statuses = Counter(outcome.status for outcome in outcomes)
    timed_out = sum(outcome.status == 0 and outcome.error_code == K6_REQUEST_TIMEOUT for outcome in outcomes)
    status_counts = {
        "200": statuses[200],
        "500": statuses[500],
        # No response within the client timeout.
        "noResponse": timed_out,
        # The connection was closed before a response came.
        "connectionError": statuses[0] - timed_out,
    }
    status_counts["other"] = len(outcomes) - sum(status_counts.values())
    run_ids = {outcome.run_id for outcome in outcomes if outcome.status == 200}
    database = record["database"]
    stored = database["promotionRunIds"]
    rows_complete = (
        len(stored) == EXPECTED_ROWS["promotionRuns"]
        and database["adExperiments"] == EXPECTED_ROWS["adExperiments"]
        and database["runTargetBindings"] == EXPECTED_ROWS["runTargetBindings"]
        and (not run_ids or run_ids == set(stored))
    )
    criteria = {
        "allAnswered200": status_counts["200"] == record["concurrency"] == len(outcomes),
        "sameRunId": len(run_ids) <= 1,
        "rowsComplete": rows_complete,
        "aliveAfterBurst": record["healthAfterBurst"] is True,
    }
    durations = [outcome.latency_ms for outcome in outcomes]
    return {
        "requests": len(outcomes),
        "statusCounts": status_counts,
        "distinctRunIds": len(run_ids),
        "latency": {
            "p50Ms": round(latency.percentile(durations, 0.50), 3),
            "maxMs": round(max(durations), 3),
        },
        "rows": {
            "promotionRuns": len(stored),
            "adExperiments": database["adExperiments"],
            "runTargetBindings": database["runTargetBindings"],
        },
        "peakConnections": max((sample[1] for sample in samples), default=0),
        "peakLockWaiters": max((sample[3] for sample in samples), default=0),
        "lostInsertRace": max(log["prepared"] - log["created"], 0),
        "non200Cause": _non_200_cause(status_counts, log),
        "sessionsAfterBurst": record.get("sessionsAfterBurst", {}),
        "log": log,
        "criteria": criteria,
        "passed": all(criteria.values()),
    }


def invalid_reasons(record: dict, outcomes: list[Outcome]) -> list[str]:
    """Why a burst cannot be used, by the rules fixed in the report before measuring.

    An API that stopped answering is a result, not a reason to discard.
    """
    if any(key not in record for key in ("seedSeconds", "database", "apiContainer")):
        return ["the run did not complete"]
    reasons = []
    if len(outcomes) != record["concurrency"]:
        reasons.append(
            f"k6 recorded {len(outcomes)} run-creation requests, expected {record['concurrency']}"
        )
    container = record["apiContainer"]
    if container["restartCount"] or container["oomKilled"]:
        reasons.append(
            f"API container restarted {container['restartCount']} time(s), "
            f"OOM killed: {container['oomKilled']}"
        )
    return reasons


def experiment_status(variants: dict[str, dict]) -> str:
    """The status the pre-registered outcome rule gives. Only `after` is judged."""
    cells = [variants.get("after", {}).get("levels", {}).get(str(level)) for level in LEVELS]
    if any(cell is None or cell["runs"] < REQUIRED_RUNS_PER_CELL for cell in cells):
        return "incomplete"
    if all(cell["passedRuns"] == cell["runs"] for cell in cells):
        return "no_issue_found"
    converged_and_alive = all(cell["convergedAndAliveRuns"] == cell["runs"] for cell in cells)
    causes = {cause for cell in cells for cause in cell["non200Causes"]} - {"none"}
    if converged_and_alive and causes <= {"connection_limit"}:
        return "follow_up_required"
    return "issue_found"


def _spread(values: list[float]) -> dict[str, float]:
    return {
        "median": round(statistics.median(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def aggregate_cell(bursts: list[dict]) -> dict:
    """All bursts of one variant at one concurrency level."""
    metrics = [burst["metrics"] for burst in bursts]

    def runs_where(*names: str) -> int:
        return sum(all(metric["criteria"][name] for name in names) for metric in metrics)

    return {
        "runs": len(metrics),
        "passedRuns": sum(metric["passed"] for metric in metrics),
        "allAnswered200Runs": runs_where("allAnswered200"),
        "sameRunIdRuns": runs_where("sameRunId"),
        "rowsCompleteRuns": runs_where("rowsComplete"),
        "aliveAfterBurstRuns": runs_where("aliveAfterBurst"),
        "convergedAndAliveRuns": runs_where("sameRunId", "rowsComplete", "aliveAfterBurst"),
        "responses": {
            key: sum(metric["statusCounts"][key] for metric in metrics)
            for key in ("200", "500", "noResponse", "connectionError", "other")
        },
        "non200Causes": sorted({metric["non200Cause"] for metric in metrics}),
        "latencyP50Ms": _spread([metric["latency"]["p50Ms"] for metric in metrics]),
        "latencyMaxMs": _spread([metric["latency"]["maxMs"] for metric in metrics]),
        "peakConnections": _spread([metric["peakConnections"] for metric in metrics]),
        "lostInsertRace": _spread([metric["lostInsertRace"] for metric in metrics]),
    }


def load_burst(run_file: Path) -> dict:
    directory = run_file.parent
    record = json.loads(run_file.read_text())
    points = directory / "points.json"
    outcomes = read_outcomes(points) if points.exists() else []
    reasons = invalid_reasons(record, outcomes)
    metrics = None
    if not reasons:
        samples_file, log_file = directory / "connections.log", directory / "api.log"
        metrics = analyze_burst(
            record,
            outcomes,
            samples=read_connection_samples(samples_file) if samples_file.exists() else [],
            log=summarize_api_log(log_file),
        )
    return {"name": directory.name, "directory": directory, "record": record, "metrics": metrics, "reasons": reasons}


def load_bursts(source: Path) -> tuple[list[dict], list[dict]]:
    """The bursts to aggregate and the discarded ones kept under <source>/invalid/."""
    bursts = [load_burst(run_file) for run_file in sorted(source.glob("*/run.json"))]
    discarded = [load_burst(run_file) for run_file in sorted(source.glob("invalid/*/run.json"))]
    if not bursts:
        raise SystemExit(f"no runs found under {source}")
    broken = [burst for burst in bursts if burst["reasons"]]
    if broken:
        lines = "\n".join(f"  {burst['name']}: {'; '.join(burst['reasons'])}" for burst in broken)
        raise SystemExit(
            f"these runs break a pre-registered discard rule:\n{lines}\n"
            f"move each to {source / 'invalid'} and repeat it with --first-repetition"
        )
    return bursts, discarded


def write_runs_csv(path: Path, bursts: list[dict]) -> None:
    columns = [
        "run", "variant", "commit", "concurrency", "repetition", "requests",
        "status_200", "status_500", "no_response", "connection_errors", "status_other", "distinct_run_ids",
        "db_promotion_runs", "db_ad_experiments", "db_run_target_bindings",
        "latency_p50_ms", "latency_max_ms", "peak_connections", "peak_lock_waiters",
        "lost_insert_race", "logged_http_500", "logged_connection_limit_errors", "logged_exceptions",
        "non_200_cause",
        "sessions_after_burst", "all_answered_200", "same_run_id", "rows_complete",
        "alive_after_burst", "passed",
    ]
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(columns)
        for burst in bursts:
            record, metrics = burst["record"], burst["metrics"]
            counts, criteria = metrics["statusCounts"], metrics["criteria"]
            sessions = ";".join(f"{state}={count}" for state, count in sorted(metrics["sessionsAfterBurst"].items()))
            writer.writerow(
                [
                    burst["name"], record["variant"], record["commit"][:12], record["concurrency"],
                    record["repetition"], metrics["requests"],
                    counts["200"], counts["500"], counts["noResponse"], counts["connectionError"], counts["other"],
                    metrics["distinctRunIds"], metrics["rows"]["promotionRuns"],
                    metrics["rows"]["adExperiments"], metrics["rows"]["runTargetBindings"],
                    metrics["latency"]["p50Ms"], metrics["latency"]["maxMs"],
                    metrics["peakConnections"], metrics["peakLockWaiters"], metrics["lostInsertRace"],
                    metrics["log"]["http500"], metrics["log"]["connectionLimitErrors"],
                    sum(metrics["log"]["exceptions"].values()), metrics["non200Cause"], sessions,
                    criteria["allAnswered200"], criteria["sameRunId"], criteria["rowsComplete"],
                    criteria["aliveAfterBurst"], metrics["passed"],
                ]
            )


def _in_report_order(bursts: list[dict]) -> list[dict]:
    """The old code first, then by concurrency and repetition."""
    return sorted(
        bursts,
        key=lambda burst: (
            burst["record"]["variant"] != "before",
            burst["record"]["variant"],
            burst["record"]["concurrency"],
            burst["record"]["repetition"],
        ),
    )


def write_evidence(
    output: Path,
    bursts: list[dict],
    *,
    invalid: list[dict],
    environment: dict | None,
    recorded_at: str,
    harness_commit: str | None,
    code: list[dict],
    sources: list[dict],
    diagnosis: Path | None = None,
    superseded: dict | None = None,
) -> dict:
    """Write runs.csv and summary.json for one set of bursts; return the summary.

    Two things can be kept next to the results without taking part in the
    verdict: `diagnosis`, a captured hang diagnosis, and `superseded`, an
    earlier pass that was replaced (its `bursts`, `harnessCommit` and the
    `reason` it was replaced).
    """
    ordered = _in_report_order(bursts)
    output.mkdir(parents=True, exist_ok=True)
    runs_csv = output / "runs.csv"
    write_runs_csv(runs_csv, ordered)
    derived = [runs_csv]
    if diagnosis is not None:
        shutil.copyfile(diagnosis, output / DIAGNOSIS_NAME)
        derived.append(output / DIAGNOSIS_NAME)
    superseded_record = None
    if superseded is not None:
        write_runs_csv(output / SUPERSEDED_NAME, _in_report_order(superseded["bursts"]))
        derived.append(output / SUPERSEDED_NAME)
        superseded_record = {
            "table": SUPERSEDED_NAME,
            "runs": len(superseded["bursts"]),
            "harnessCommit": superseded["harnessCommit"],
            "reason": superseded["reason"],
        }

    variants: dict[str, dict] = {}
    for burst in ordered:
        record = burst["record"]
        variant = variants.setdefault(record["variant"], {"commit": record["commit"], "cells": {}})
        variant["cells"].setdefault(str(record["concurrency"]), []).append(burst)
    summarized = {}
    for name, variant in variants.items():
        levels = {level: aggregate_cell(cell) for level, cell in variant["cells"].items()}
        summarized[name] = {
            "commit": variant["commit"],
            "passed": all(cell["passedRuns"] == cell["runs"] for cell in levels.values()),
            "levels": levels,
        }
    status = experiment_status(summarized)
    first = ordered[0]["record"]
    summary = {
        "schemaVersion": 1,
        "id": EXPERIMENT_ID,
        "experimentVersion": EXPERIMENT_VERSION,
        "status": status,
        "recordedAt": recorded_at,
        "claimScope": evidence.CLAIM_SCOPE,
        "hypothesis": HYPOTHESIS,
        "scenario": {
            "levels": list(LEVELS),
            "usersPerPromotion": first.get("users"),
            "maxConnections": first.get("maxConnections"),
            "segmentListVariants": ["a_b", "b_a", "a_b_a", "b_b_a"],
        },
        "criteria": {
            "expectedRows": EXPECTED_ROWS,
            "requestTimeoutSeconds": REQUEST_TIMEOUT_SECONDS,
            "healthProbeTimeoutSeconds": HEALTH_PROBE_TIMEOUT_SECONDS,
            "requiredRunsPerCell": REQUIRED_RUNS_PER_CELL,
            "judgedVariant": "after",
        },
        "environment": environment,
        "variants": summarized,
        "invalidRuns": [
            {"run": burst["name"], "variant": burst["record"].get("variant"), "reasons": burst["reasons"]}
            for burst in invalid
        ],
        "limitations": LIMITATIONS,
        **({"supersededMeasurement": superseded_record} if superseded_record else {}),
        "harnessCommit": harness_commit,
        "measurementCode": code,
        "derivedEvidence": [evidence.derived_record(path, directory=output) for path in derived],
        "sourceEvidence": sources,
    }
    evidence.write_json(output / "summary.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="directory holding the raw run directories")
    parser.add_argument("--evidence-root", type=Path, default=evidence.EVIDENCE_ROOT)
    parser.add_argument("--recorded-at", default=date.today().isoformat())
    parser.add_argument("--diagnosis", type=Path,
                        help="hang-diagnosis.txt written by diagnose_run_create_hang.py, to keep with the results")
    parser.add_argument("--superseded", type=Path,
                        help="raw run directories of an earlier pass that this one replaces")
    parser.add_argument("--superseded-reason", help="why the earlier pass was replaced")
    args = parser.parse_args()
    if args.superseded and not args.superseded_reason:
        parser.error("--superseded needs --superseded-reason")

    source = args.source.resolve()
    bursts, discarded = load_bursts(source)
    environment = json.loads((source / "environment.json").read_text())
    harness_commit = environment["harnessCommit"]
    sources = [evidence.file_record(source / "environment.json", root=evidence.ROOT)]
    for burst in [*bursts, *discarded]:
        for name in RAW_FILES:
            raw = burst["directory"] / name
            if raw.exists():
                sources.append(evidence.file_record(raw, root=evidence.ROOT))
    diagnosis = args.diagnosis.resolve() if args.diagnosis else None
    if diagnosis is not None:
        sources.append(evidence.file_record(diagnosis, root=evidence.ROOT))
    superseded = None
    if args.superseded:
        earlier = args.superseded.resolve()
        earlier_bursts, _ = load_bursts(earlier)
        earlier_environment = earlier / "environment.json"
        sources.append(evidence.file_record(earlier_environment, root=evidence.ROOT))
        for burst in earlier_bursts:
            for name in RAW_FILES:
                raw = burst["directory"] / name
                if raw.exists():
                    sources.append(evidence.file_record(raw, root=evidence.ROOT))
        superseded = {
            "bursts": earlier_bursts,
            "harnessCommit": json.loads(earlier_environment.read_text())["harnessCommit"],
            "reason": args.superseded_reason,
        }

    summary = write_evidence(
        args.evidence_root / "experiments" / EXPERIMENT_ID,
        bursts,
        invalid=discarded,
        environment=environment,
        recorded_at=args.recorded_at,
        harness_commit=harness_commit,
        code=evidence.code_records(MEASUREMENT_CODE, harness_commit),
        sources=sources,
        diagnosis=diagnosis,
        superseded=superseded,
    )
    evidence.update_index(args.evidence_root, summary, generated_at=args.recorded_at)

    print(f"status: {summary['status']}, discarded runs: {len(discarded)}")
    for variant, details in summary["variants"].items():
        for level, cell in details["levels"].items():
            print(
                f"{variant} c={level}: {cell['passedRuns']}/{cell['runs']} passed, "
                f"responses {cell['responses']}, causes {cell['non200Causes']}, "
                f"peak connections {cell['peakConnections']['max']}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
