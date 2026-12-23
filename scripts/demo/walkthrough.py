"""Walk one promotion through the Decision API on the local demo stack.

Steps: health check, run creation (twice, to show the retry returns the same
run), assignment build (twice, plus one conflicting request), evaluation
before and after response events exist, and a final look at the rows the API
wrote. Every step checks what it got; the first mismatch ends the script with
exit code 1, so the walkthrough doubles as a smoke test.

Run `make demo-up` and `make demo-seed` first.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

from seed import ANALYSIS, GENERATION, PROMOTION, SEGMENTS
from simulate_events import existing_event_count, simulate

from app.config import load_settings
from app.db import create_clickhouse_client, create_postgres_connection

API_URL = os.environ.get("DEMO_API_URL", "http://localhost:8082").rstrip("/")
TARGET_SEGMENTS = list(SEGMENTS[:2])


class WalkthroughError(Exception):
    pass


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        API_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def step(title: str) -> None:
    print(f"\n== {title}")


def show(method: str, path: str, body: dict | None, status: int) -> None:
    payload = "" if body is None else " " + json.dumps(body, ensure_ascii=False)
    print(f"   {method} {path}{payload}")
    print(f"   -> HTTP {status}")


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise WalkthroughError(message)
    print(f"   ok: {message}")


def count_rows(connection, promotion_run_id: str) -> dict[str, int]:
    counts = {}
    # Table names are the fixed literals below, never input.
    for table in (
        "promotion_runs",
        "ad_experiments",
        "segment_assignment_executions",
        "user_segment_assignments",
        "promotion_evaluations",
    ):
        row = connection.execute(
            f"SELECT count(*) FROM {table} WHERE promotion_run_id = %s",
            (promotion_run_id,),
        ).fetchone()
        counts[table] = int(row[0])
    return counts


def main() -> int:
    settings = load_settings()

    step("1. Health check")
    status, body = call("GET", "/health")
    show("GET", "/health", None, status)
    expect(status == 200 and body.get("status") == "ok", "the API is up")

    step("2. Create a promotion run")
    run_path = f"/decision/v1/promotions/{PROMOTION}/runs"
    run_request = {
        "analysis_id": ANALYSIS,
        "generation_id": GENERATION,
        "segment_ids": TARGET_SEGMENTS,
        "loop_count": 1,
    }
    status, run = call("POST", run_path, run_request)
    show("POST", run_path, run_request, status)
    expect(status == 200, "run creation returned 200")
    run_id = run["promotion_run_id"]
    experiment_ids = sorted(e["ad_experiment_id"] for e in run["ad_experiments"])
    print(f"   promotion_run_id: {run_id}")
    for experiment in run["ad_experiments"]:
        print(f"   ad experiment for {experiment['segment_id']}: {experiment['ad_experiment_id']}")
    expect(
        sorted(e["segment_id"] for e in run["ad_experiments"]) == TARGET_SEGMENTS,
        "one ad experiment per requested segment",
    )

    step("3. Send the same run request again, with the segments reordered and one repeated")
    retry_request = run_request | {"segment_ids": [*reversed(TARGET_SEGMENTS), TARGET_SEGMENTS[1]]}
    status, retry = call("POST", run_path, retry_request)
    show("POST", run_path, retry_request, status)
    expect(status == 200, "the retry returned 200")
    expect(retry["promotion_run_id"] == run_id, "the retry returned the same run, not a second one")
    expect(
        sorted(e["ad_experiment_id"] for e in retry["ad_experiments"]) == experiment_ids,
        "the retry returned the same ad experiments",
    )

    step("4. Build segment assignments")
    build_path = f"/decision/v1/promotion-runs/{run_id}/segment-assignments/build"
    status, build = call("POST", build_path, {})
    show("POST", build_path, {}, status)
    expect(status == 200 and build.get("status") == "completed", "assignment build completed")
    print(f"   assignment_mode: {build['assignment_mode']}, input_stability: {build['input_stability']}")
    print(f"   segment_assignment_counts: {build['segment_assignment_counts']}")
    expect(
        build["assignment_count"] == sum(build["segment_assignment_counts"].values()) > 0,
        f"{build['assignment_count']} users assigned across the two segments",
    )

    step("5. Repeat the build, then ask for a different experiment design")
    status, rebuild = call("POST", build_path, {})
    show("POST", build_path, {}, status)
    expect(
        status == 200
        and rebuild["segment_assignment_execution_id"] == build["segment_assignment_execution_id"],
        "the repeat returned the same execution",
    )
    conflicting = {"experiment_design": {"mode": "randomized_holdout", "treatment_ratio": 0.8}}
    status, conflict = call("POST", build_path, conflicting)
    show("POST", build_path, conflicting, status)
    expect(
        status == 409 and conflict.get("detail", {}).get("code") == "experiment_design_conflict",
        "a different design for an already assigned run is rejected with 409",
    )

    evaluate_path = f"/decision/v1/promotion-runs/{run_id}/evaluate"
    clickhouse = create_clickhouse_client(settings)
    try:
        events_exist = existing_event_count(clickhouse, run_id) > 0
    finally:
        clickhouse.close()

    step("6. Evaluate before any response event exists")
    if events_exist:
        print("   skipped: this run already has events from an earlier walkthrough")
    else:
        status, early = call("POST", evaluate_path, {})
        show("POST", evaluate_path, {}, status)
        expect(
            status == 200 and early.get("status") == "insufficient_data",
            "with no events the evaluation reports insufficient_data instead of a verdict",
        )

    step("7. Insert synthetic response events (stands in for the SDK and event collector)")
    summary = simulate(run_id)
    inserted = summary.pop("_meta")["inserted_rows"]
    print(f"   raw_events rows inserted into ClickHouse: {inserted}")
    for segment, counts in summary.items():
        print(f"   {segment}: {counts}")

    step("8. Evaluate the run")
    status, evaluation = call("POST", evaluate_path, {})
    show("POST", evaluate_path, {}, status)
    expect(status == 200, "evaluation returned 200")
    for result in evaluation["ad_experiment_results"]:
        print(
            f"   {result['segment_id']}: {result['numerator_count']}/{result['denominator_count']}"
            f" = {result['actual_value']} against target {result['target_value']} -> {result['status']}"
        )
    by_segment = {r["segment_id"]: r for r in evaluation["ad_experiment_results"]}
    for segment, counts in summary.items():
        expect(
            by_segment[segment]["denominator_count"] == counts["clicked"]
            and by_segment[segment]["numerator_count"] == counts["booked"],
            f"{segment} counts match the inserted events",
        )
    expect(
        by_segment[TARGET_SEGMENTS[0]]["status"] == "goal_met"
        and by_segment[TARGET_SEGMENTS[1]]["status"] == "goal_not_met",
        "the first segment met the goal and the second did not",
    )
    print(f"   run status: {evaluation['status']}, next_loop_required: {evaluation['next_loop_required']}")
    expect(
        evaluation["status"] == "partial_goal_met"
        and evaluation["next_loop_required"] is True
        and evaluation["failed_segment_ids"] == [TARGET_SEGMENTS[1]],
        "the run is partial_goal_met and asks for a next loop for the failed segment",
    )

    step("9. Rows the API wrote for this run (PostgreSQL)")
    connection = create_postgres_connection(settings)
    try:
        counts = count_rows(connection, run_id)
    finally:
        connection.close()
    for table, count in counts.items():
        print(f"   {table}: {count}")
    expect(counts["promotion_runs"] == 1, "exactly one promotion run despite two create requests")
    expect(
        counts["ad_experiments"] == len(TARGET_SEGMENTS),
        "exactly one ad experiment per segment",
    )
    expect(
        counts["segment_assignment_executions"] == 1
        and counts["user_segment_assignments"] == build["assignment_count"],
        "one assignment execution and one assignment row per user despite three build requests",
    )

    print("\nWalkthrough finished: every check passed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except WalkthroughError as error:
        print(f"   FAILED: {error}")
        sys.exit(1)
