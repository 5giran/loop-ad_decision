"""The duplicate-request analysis must apply the criteria the report pre-registered."""
from __future__ import annotations

import json

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import analyze_duplicate_run_create as dup  # noqa: E402

RUN_ID = "prun_demo_promotion_loop_1_aaaa"


def _point(metric: str, value: float, time: str = "2026-12-23T08:00:10Z", **tags: str) -> str:
    return json.dumps({"metric": metric, "type": "Point", "data": {"time": time, "value": value, "tags": tags}})


def _record(concurrency: int = 10, **overrides) -> dict:
    record = {
        "variant": "after",
        "commit": "b" * 40,
        "concurrency": concurrency,
        "repetition": 1,
        "seedSeconds": 1.6,
        "maxConnections": 100,
        "healthAfterBurst": True,
        "sessionsAfterBurst": {},
        "database": {"promotionRunIds": [RUN_ID], "adExperiments": 2, "runTargetBindings": 2},
        "apiContainer": {"status": "running", "oomKilled": False, "restartCount": 0},
    }
    return record | overrides


def _outcomes(
    ok: int = 0, failed: int = 0, unanswered: int = 0, closed: int = 0, run_id: str = RUN_ID
) -> list[dup.Outcome]:
    """`unanswered` requests ran into the client timeout; `closed` ones lost their connection."""
    return (
        [dup.Outcome(status=200, run_id=run_id, latency_ms=100.0 + index) for index in range(ok)]
        + [dup.Outcome(status=500, run_id=None, latency_ms=50.0, error_code=1500) for _ in range(failed)]
        + [dup.Outcome(status=0, run_id=None, latency_ms=120_000.0, error_code=1050) for _ in range(unanswered)]
        + [dup.Outcome(status=0, run_id=None, latency_ms=0.6, error_code=1000) for _ in range(closed)]
    )


def _log(prepared: int = 1, created: int = 1, http_500: int = 0, limit_errors: int = 0, other_errors: int = 0) -> dict:
    return {
        "prepared": prepared,
        "created": created,
        "reused": 0,
        "http500": http_500,
        "connectionLimitErrors": limit_errors,
        "exceptions": (
            ({"psycopg.OperationalError": limit_errors} if limit_errors else {})
            | ({"psycopg.errors.DeadlockDetected": other_errors} if other_errors else {})
        ),
    }


# --- reading the raw files ---------------------------------------------------


def test_read_outcomes_pairs_each_request_with_its_status_run_id_and_latency(tmp_path):
    points = tmp_path / "points.json"
    points.write_text(
        "\n".join(
            [
                _point("http_req_duration", 3.0, name="warmup", status="200"),
                _point("http_req_duration", 210.5, name="run_create", status="200", segment_list="a_b"),
                _point("run_create_outcome", 1, status="200", run_id=RUN_ID, segment_list="a_b"),
                _point("http_req_duration", 40.0, name="run_create", status="500", error_code="1500", segment_list="b_a"),
                _point("run_create_outcome", 1, status="500", run_id="none", segment_list="b_a"),
                _point(
                    "http_req_duration", 120000.0, name="run_create", status="0", error_code="1050",
                    error="request timeout", segment_list="a_b_a",
                ),
                _point("run_create_outcome", 1, status="0", run_id="none", segment_list="a_b_a"),
            ]
        )
        + "\n"
    )

    outcomes = dup.read_outcomes(points)

    assert sorted(outcomes, key=lambda outcome: outcome.status) == [
        dup.Outcome(status=0, run_id=None, latency_ms=120000.0, error_code=1050),
        dup.Outcome(status=200, run_id=RUN_ID, latency_ms=210.5, error_code=None),
        dup.Outcome(status=500, run_id=None, latency_ms=40.0, error_code=1500),
    ]


def test_read_connection_samples_keeps_only_sample_lines(tmp_path):
    log = tmp_path / "connections.log"
    log.write_text(
        "Timing is on.\n"
        "1798011697.069,50,2,1\n"
        "\n"
        "Wed Dec 23 08:00:00 2026 (every 0.1s)\n"
        "1798011697.169,49,0,0\n"
        "1798011697.2\n"
    )

    assert dup.read_connection_samples(log) == [
        (1798011697.069, 50, 2, 1),
        (1798011697.169, 49, 0, 0),
    ]


def test_summarize_api_log_counts_run_events_and_names_the_exceptions(tmp_path):
    log = tmp_path / "api.log"
    prefix = "decision-api-1  | "
    log.write_text(
        "\n".join(
            [
                prefix + json.dumps({"event": "promotion_run_prepared", "path": "/decision/v1/promotions/p/runs"}),
                prefix + json.dumps({"event": "promotion_run_prepared", "path": "/decision/v1/promotions/p/runs"}),
                prefix + json.dumps({"event": "promotion_run_created"}),
                prefix + json.dumps({"event": "promotion_run_reused"}),
                prefix + json.dumps({"event": "http_request_completed", "statusCode": 200, "path": "/health"}),
                prefix + json.dumps({"event": "http_request_completed", "statusCode": 500, "path": "/decision/v1/promotions/p/runs"}),
                prefix + "Traceback (most recent call last):",
                prefix + '  File "/app/app/db.py", line 11, in create_postgres_connection',
                prefix + 'psycopg.OperationalError: connection failed: connection to server at "172.29.0.2", '
                "port 5432 failed: FATAL:  sorry, too many clients already",
                prefix + "Traceback (most recent call last):",
                prefix + '  File "/app/app/decision/repositories.py", line 1264, in insert_if_absent',
                prefix + "psycopg.errors.DeadlockDetected: deadlock detected",
                # Not part of a traceback: must not be counted as an exception.
                prefix + "INFO:     172.29.0.5:40000 - \"GET /health HTTP/1.1\" 200 OK",
            ]
        )
        + "\n"
    )

    assert dup.summarize_api_log(log) == {
        "prepared": 2,
        "created": 1,
        "reused": 1,
        "http500": 1,
        "connectionLimitErrors": 1,
        "exceptions": {"psycopg.OperationalError": 1, "psycopg.errors.DeadlockDetected": 1},
    }


# --- one burst ---------------------------------------------------------------


def test_a_burst_where_every_caller_gets_the_one_run_passes():
    burst = dup.analyze_burst(_record(10), _outcomes(ok=10), samples=[], log=_log(prepared=4, created=1))

    assert burst["criteria"] == {
        "allAnswered200": True, "sameRunId": True, "rowsComplete": True, "aliveAfterBurst": True,
    }
    assert burst["passed"] is True
    assert burst["statusCounts"] == {"200": 10, "500": 0, "noResponse": 0, "connectionError": 0, "other": 0}
    assert burst["lostInsertRace"] == 3
    assert burst["non200Cause"] == "none"


def test_latency_is_summarized_over_every_request_of_the_burst():
    burst = dup.analyze_burst(_record(10), _outcomes(ok=10), samples=[], log=_log())

    # 100..109 ms: nearest-rank median is the 5th value.
    assert burst["latency"] == {"p50Ms": 104.0, "maxMs": 109.0}


def test_two_runs_for_one_scope_fail_the_row_criterion():
    record = _record(database={"promotionRunIds": [RUN_ID, RUN_ID + "_2"], "adExperiments": 4, "runTargetBindings": 4})

    burst = dup.analyze_burst(record, _outcomes(ok=10), samples=[], log=_log())

    assert burst["criteria"]["rowsComplete"] is False
    assert burst["passed"] is False


def test_a_run_without_all_of_its_rows_fails_the_row_criterion():
    record = _record(database={"promotionRunIds": [RUN_ID], "adExperiments": 1, "runTargetBindings": 2})

    assert dup.analyze_burst(record, _outcomes(ok=10), samples=[], log=_log())["criteria"]["rowsComplete"] is False


def test_a_stored_run_that_is_not_the_one_callers_were_given_fails_the_row_criterion():
    burst = dup.analyze_burst(_record(10), _outcomes(ok=10, run_id="prun_other"), samples=[], log=_log())

    assert burst["criteria"]["sameRunId"] is True
    assert burst["criteria"]["rowsComplete"] is False


def test_callers_given_different_runs_fail_the_convergence_criterion():
    outcomes = _outcomes(ok=9) + [dup.Outcome(status=200, run_id="prun_other", latency_ms=1.0)]

    burst = dup.analyze_burst(_record(10), outcomes, samples=[], log=_log())

    assert burst["distinctRunIds"] == 2
    assert burst["criteria"]["sameRunId"] is False


def test_connection_limit_failures_fail_only_the_response_criterion():
    burst = dup.analyze_burst(
        _record(200), _outcomes(ok=99, failed=101), samples=[], log=_log(http_500=101, limit_errors=101)
    )

    assert burst["criteria"] == {
        "allAnswered200": False, "sameRunId": True, "rowsComplete": True, "aliveAfterBurst": True,
    }
    assert burst["non200Cause"] == "connection_limit"
    assert burst["statusCounts"] == {"200": 99, "500": 101, "noResponse": 0, "connectionError": 0, "other": 0}


def test_a_500_the_connection_limit_does_not_explain_is_not_attributed_to_it():
    burst = dup.analyze_burst(
        _record(200), _outcomes(ok=99, failed=101), samples=[],
        log=_log(http_500=101, limit_errors=100, other_errors=1),
    )

    assert burst["non200Cause"] == "other"


def test_an_api_that_stops_answering_fails_every_criterion_but_convergence():
    record = _record(
        50,
        healthAfterBurst=False,
        sessionsAfterBurst={"active/Lock": 1, "idle in transaction/Client": 1, "idle/Client": 48},
        database={"promotionRunIds": [], "adExperiments": 0, "runTargetBindings": 0},
    )

    burst = dup.analyze_burst(record, _outcomes(unanswered=50), samples=[], log=_log(prepared=2, created=1))

    assert burst["criteria"] == {
        "allAnswered200": False, "sameRunId": True, "rowsComplete": False, "aliveAfterBurst": False,
    }
    assert burst["non200Cause"] == "no_response"
    assert burst["statusCounts"]["noResponse"] == 50


def test_a_request_whose_connection_was_closed_is_counted_apart_from_a_timeout():
    burst = dup.analyze_burst(
        _record(200), _outcomes(ok=190, unanswered=7, closed=3), samples=[], log=_log()
    )

    assert burst["statusCounts"] == {"200": 190, "500": 0, "noResponse": 7, "connectionError": 3, "other": 0}


def test_a_closed_connection_fails_the_response_criterion_and_is_not_blamed_on_the_limit():
    burst = dup.analyze_burst(
        _record(200), _outcomes(ok=99, failed=100, closed=1), samples=[], log=_log(http_500=100, limit_errors=100)
    )

    assert burst["criteria"]["allAnswered200"] is False
    assert burst["non200Cause"] == "connection_error"


def test_a_status_that_is_neither_200_nor_500_is_counted_as_other():
    outcomes = _outcomes(ok=9) + [dup.Outcome(status=409, run_id=None, latency_ms=30.0, error_code=1409)]

    burst = dup.analyze_burst(_record(10), outcomes, samples=[], log=_log())

    assert burst["statusCounts"]["other"] == 1
    assert burst["non200Cause"] == "other"


def test_peak_connections_is_the_largest_sample_taken_during_the_run():
    samples = [(1.0, 0, 0, 0), (2.0, 37, 20, 3), (3.0, 99, 51, 6), (4.0, 2, 0, 0)]

    burst = dup.analyze_burst(_record(200), _outcomes(ok=200), samples=samples, log=_log())

    assert burst["peakConnections"] == 99
    assert burst["peakLockWaiters"] == 6


# --- discard rules -----------------------------------------------------------


def test_a_clean_burst_has_no_invalid_reason():
    assert dup.invalid_reasons(_record(10), _outcomes(ok=10)) == []


def test_a_burst_that_did_not_send_every_request_is_invalid():
    assert dup.invalid_reasons(_record(10), _outcomes(ok=9)) == ["k6 recorded 9 run-creation requests, expected 10"]


def test_an_api_restart_invalidates_a_burst():
    record = _record(apiContainer={"status": "running", "oomKilled": True, "restartCount": 2})

    assert dup.invalid_reasons(record, _outcomes(ok=10)) == ["API container restarted 2 time(s), OOM killed: True"]


def test_a_burst_whose_stack_never_got_seeded_is_invalid():
    record = _record()
    del record["seedSeconds"], record["database"], record["apiContainer"]

    assert dup.invalid_reasons(record, []) == ["the run did not complete"]


def test_an_unresponsive_api_is_a_result_not_an_invalid_run():
    record = _record(50, healthAfterBurst=False, database={"promotionRunIds": [], "adExperiments": 0, "runTargetBindings": 0})

    assert dup.invalid_reasons(record, _outcomes(unanswered=50)) == []


# --- verdict -----------------------------------------------------------------


def _cell(runs: int = 5, passed: int = 5, *, safe: int | None = None, causes: tuple[str, ...] = ("none",)) -> dict:
    return {
        "runs": runs,
        "passedRuns": passed,
        "convergedAndAliveRuns": runs if safe is None else safe,
        "non200Causes": list(causes),
    }


def _levels(**overrides) -> dict:
    return {str(level): _cell() for level in dup.LEVELS} | overrides


def test_status_is_no_issue_found_when_every_burst_of_the_current_code_passes():
    assert dup.experiment_status({"after": {"levels": _levels()}}) == "no_issue_found"


def test_status_is_follow_up_required_when_only_the_connection_limit_costs_responses():
    levels = _levels(**{"200": _cell(passed=0, causes=("connection_limit",))})

    assert dup.experiment_status({"after": {"levels": levels}}) == "follow_up_required"


def test_status_is_issue_found_when_a_burst_does_not_converge():
    levels = _levels(**{"50": _cell(passed=4, safe=4, causes=("none",))})

    assert dup.experiment_status({"after": {"levels": levels}}) == "issue_found"


@pytest.mark.parametrize("cause", ["other", "connection_error", "no_response"])
def test_status_is_issue_found_when_a_failure_has_another_cause(cause: str):
    levels = _levels(**{"200": _cell(passed=0, causes=("connection_limit", cause))})

    assert dup.experiment_status({"after": {"levels": levels}}) == "issue_found"


def test_status_is_incomplete_until_every_cell_of_the_current_code_has_five_bursts():
    levels = _levels(**{"10": _cell(runs=4, passed=4)})

    assert dup.experiment_status({"after": {"levels": levels}}) == "incomplete"
    assert dup.experiment_status({"before": {"levels": _levels()}}) == "incomplete"


def test_the_reference_variant_does_not_change_the_status():
    variants = {
        "after": {"levels": _levels()},
        "before": {"levels": _levels(**{"50": _cell(passed=0, safe=0, causes=("no_response",))})},
    }

    assert dup.experiment_status(variants) == "no_issue_found"
