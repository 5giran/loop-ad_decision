"""Analysis of the connection-pool experiment: per-cell metrics and the decision rules."""
from __future__ import annotations

import gzip
import json

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import analyze_connection_pool as pool  # noqa: E402
import latency  # noqa: E402

START = 1_800_000_000.0


def _point(metric: str, finished: float, value: float, **tags: str) -> str:
    from datetime import UTC, datetime

    moment = datetime.fromtimestamp(finished, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"
    return json.dumps({"type": "Point", "metric": metric, "data": {"time": moment, "value": value, "tags": tags}})


def _load(offset: float, latency_ms: float = 20.0, *, status: int = 200, target: str = "1",
          error_code: int | None = None) -> pool.LoadRequest:
    return pool.LoadRequest(
        status=status, sent_at=START + offset, latency_ms=latency_ms, error_code=error_code, target=target
    )


def _health(offset: float, latency_ms: float = 2.0, *, status: int = 200) -> latency.Request:
    return latency.Request(name="health", status=status, sent_at=START + offset, latency_ms=latency_ms)


def _points(load=None, health=None, dropped: int = 0) -> pool.CellPoints:
    return pool.CellPoints(
        load=[_load(0.0, target="1"), _load(0.5, target="2")] if load is None else load,
        health=[_health(0.1), _health(0.2)] if health is None else health,
        dropped_health=dropped,
    )


LOG = {"http500": 0, "http503": 0, "connectionLimitErrors": 0}


def _analyze(points: pool.CellPoints, *, pool_size: int | None = None, samples=None, log=None, vus: int = 2) -> dict:
    return pool.analyze_cell(
        {"endpoint": "run_create", "vus": vus},
        pool_size=pool_size,
        duration_seconds=30,
        points=points,
        samples=[(START, 3, 1, 0)] if samples is None else samples,
        log=LOG if log is None else log,
    )


# --- reading the raw points --------------------------------------------------


def _write_points(path, lines: list[str]) -> None:
    text = "\n".join(lines) + "\n"
    if path.suffix == ".gz":
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            handle.write(text)
    else:
        path.write_text(text)


@pytest.mark.parametrize("name", ["points.json", "points.json.gz"])
def test_points_are_split_into_load_requests_and_health_probes(tmp_path, name: str):
    path = tmp_path / name
    _write_points(
        path,
        [
            json.dumps({"type": "Metric", "metric": "http_req_duration", "data": {}}),
            _point("http_req_duration", START + 1.0, 250.0, name="load", status="200", target="7", scenario="load"),
            _point("http_req_duration", START + 61.0, 60000.0, name="load", status="0", target="8",
                   error_code="1050", error="request timeout"),
            _point("http_req_duration", START + 2.0, 3.0, name="health", status="200"),
            _point("http_req_duration", START + 0.5, 9.0, name="setup", status="200", target="7"),
            _point("http_reqs", START + 1.0, 1.0, name="load", status="200"),
            _point("dropped_iterations", START + 3.0, 4.0, scenario="health"),
            _point("dropped_iterations", START + 3.0, 2.0, scenario="load"),
        ],
    )

    points = pool.read_points(path)

    assert points.load == [
        pool.LoadRequest(status=200, sent_at=pytest.approx(START + 0.75), latency_ms=250.0, error_code=None, target="7"),
        pool.LoadRequest(status=0, sent_at=pytest.approx(START + 1.0), latency_ms=60000.0, error_code=1050, target="8"),
    ]
    assert [(probe.status, probe.latency_ms) for probe in points.health] == [(200, 3.0)]
    assert points.dropped_health == 4


def test_the_api_log_is_counted_by_response_status_and_connection_refusals(tmp_path):
    def completed(status: int, path: str) -> str:
        return "decision-api-1  | " + json.dumps(
            {"event": "http_request_completed", "statusCode": status, "path": path, "method": "POST"}
        )

    log = tmp_path / "api.log"
    log.write_text(
        "\n".join(
            [
                completed(200, "/decision/v1/promotions/demo_promotion/runs"),
                completed(500, "/decision/v1/promotions/demo_promotion/runs"),
                completed(500, "/decision/v1/promotion-runs/prun_1/evaluate"),
                completed(503, "/decision/v1/promotions/demo_promotion/runs"),
                completed(200, "/health"),
                "decision-api-1  | Traceback (most recent call last):",
                'decision-api-1  | psycopg.OperationalError: connection failed: FATAL:  sorry, too many clients already',
                "decision-api-1  | not json at all",
            ]
        )
        + "\n"
    )

    assert pool.summarize_api_log(log) == {"http500": 2, "http503": 1, "connectionLimitErrors": 1}


# --- one cell ----------------------------------------------------------------


def test_responses_are_counted_by_what_the_caller_got():
    load = [
        _load(0.0), _load(0.1, status=500), _load(0.2, status=503), _load(0.3, status=404),
        _load(0.4, 60000.0, status=0, error_code=1050), _load(0.5, status=0, error_code=1220, target="2"),
    ]

    metrics = _analyze(_points(load=load))

    assert metrics["requests"] == 6
    assert metrics["statusCounts"] == {
        "200": 1, "500": 1, "503": 1, "noResponse": 1, "connectionError": 1, "other": 1,
    }
    assert metrics["errorRatePercent"] == pytest.approx(83.333)
    assert metrics["criteria"]["allAnswered200"] is False
    assert metrics["passed"] is False


def test_throughput_counts_successful_responses_that_arrived_within_the_duration():
    # The window is the 30 s after the first request was sent. A response that
    # arrives later, or that is not a 200, is not throughput.
    load = [
        _load(0.0, 1000.0), _load(10.0, 1000.0), _load(28.0, 1900.0),  # arrive at 1.0, 11.0, 29.9
        _load(29.5, 1000.0),  # sent in time, arrives at 30.5
        _load(5.0, 10.0, status=500),
    ]

    metrics = _analyze(_points(load=load))

    assert metrics["throughputPerSecond"] == pytest.approx(3 / 30)


def test_latency_is_reported_for_successful_responses_only():
    load = [_load(0.0, 10.0), _load(0.1, 30.0, target="2"), _load(0.2, 9000.0, status=500)]

    metrics = _analyze(_points(load=load))

    assert metrics["latency"] == {"count": 2, "p50Ms": 10.0, "p95Ms": 30.0, "p99Ms": 30.0, "maxMs": 30.0}


def test_a_cell_without_any_successful_response_has_no_latency():
    metrics = _analyze(_points(load=[_load(0.0, status=500), _load(0.0, status=500, target="2")]))

    assert metrics["latency"] == {"count": 0}
    assert metrics["throughputPerSecond"] == 0


def test_a_clean_cell_meets_the_criteria():
    metrics = _analyze(_points())

    assert metrics["criteria"] == {
        "allAnswered200": True, "connectionsWithinPool": None, "healthWithinTimeout": True,
    }
    assert metrics["passed"] is True
    assert metrics["distinctTargets"] == 2


def test_health_must_answer_200_within_the_load_balancer_timeout():
    slow = _analyze(_points(health=[_health(0.1), _health(0.2, 5000.0)]))
    failed = _analyze(_points(health=[_health(0.1), _health(0.2, status=503)]))
    fast = _analyze(_points(health=[_health(0.1), _health(0.2, 4999.9)]))

    assert slow["criteria"]["healthWithinTimeout"] is False
    assert failed["criteria"]["healthWithinTimeout"] is False
    assert fast["criteria"]["healthWithinTimeout"] is True
    assert slow["health"] == {"requests": 2, "non200": 0, "p99Ms": 5000.0, "maxMs": 5000.0}
    assert failed["health"]["non200"] == 1


def test_a_pool_may_use_its_size_plus_the_background_coordinator_connection():
    def peak(connections: int) -> dict:
        return _analyze(_points(), pool_size=10, samples=[(START, 4, 1, 0), (START + 1, connections, 9, 0)])

    assert peak(11)["criteria"]["connectionsWithinPool"] is True
    assert peak(12)["criteria"]["connectionsWithinPool"] is False
    assert peak(12)["passed"] is False
    assert peak(12)["peakConnections"] == 12
    assert peak(12)["peakBusyConnections"] == 9


@pytest.mark.parametrize("pool_size", [None, 0])
def test_without_a_pool_there_is_no_connection_bound_to_meet(pool_size):
    metrics = _analyze(_points(), pool_size=pool_size, samples=[(START, 97, 90, 0)])

    assert metrics["criteria"]["connectionsWithinPool"] is None
    assert metrics["passed"] is True
    assert metrics["peakConnections"] == 97


# --- discard rules -----------------------------------------------------------


def _cell(**overrides) -> dict:
    cell = {
        "endpoint": "run_create", "vus": 2, "name": "run_create-c002", "k6ExitCode": 0,
        "apiContainer": {"status": "running", "oomKilled": False, "restartCount": 0},
        "idleBefore": {"idle": True, "waitedSeconds": 0.4},
    }
    return cell | overrides


def test_a_clean_cell_has_no_invalid_reason():
    assert pool.invalid_reasons(_cell(), _points()) == []


def test_a_cell_k6_did_not_finish_is_invalid():
    assert pool.invalid_reasons(_cell(k6ExitCode=108), _points()) == ["k6 exited with code 108"]


def test_an_api_restart_or_oom_kill_invalidates_a_cell():
    restarted = _cell(apiContainer={"status": "running", "oomKilled": False, "restartCount": 1})
    killed = _cell(apiContainer={"status": "exited", "oomKilled": True, "restartCount": 0})

    assert pool.invalid_reasons(restarted, _points()) == ["the API container restarted 1 time(s)"]
    assert pool.invalid_reasons(killed, _points()) == [
        "the API container was killed for running out of memory", "the API container is exited",
    ]


def test_a_cell_that_started_on_a_busy_stack_is_invalid():
    busy = _cell(idleBefore={"idle": False, "waitedSeconds": 60.0, "afterRestart": True})

    assert pool.invalid_reasons(busy, _points()) == ["the stack was not idle when the cell started"]


def test_a_health_probe_that_fell_below_its_rate_invalidates_a_cell():
    assert pool.invalid_reasons(_cell(), _points(dropped=3)) == [
        "the /health probe fell below its rate (3 arrivals dropped)"
    ]


def test_virtual_users_that_shared_a_promotion_invalidate_a_cell():
    shared = _points(load=[_load(0.0, target="1"), _load(0.1, target="1")])

    assert pool.invalid_reasons(_cell(), shared) == ["1 of 2 promotions were used"]


def test_a_cell_without_recorded_requests_is_invalid():
    assert pool.invalid_reasons(_cell(), None) == ["no requests were recorded"]


# --- one cell across repetitions ---------------------------------------------


def _metrics(throughput: float, *, passed: bool = True, pool_size: int | None = None, p50: float | None = 20.0,
             status_500: int = 0, peak: int = 5, health_max: float = 10.0) -> dict:
    ok = int(throughput * 30)
    return {
        "requests": ok + status_500,
        "statusCounts": {"200": ok, "500": status_500, "503": 0, "noResponse": 0, "connectionError": 0, "other": 0},
        "errorRatePercent": round(100 * status_500 / (ok + status_500), 3) if ok + status_500 else 0.0,
        "throughputPerSecond": throughput,
        "latency": {"count": 0} if p50 is None else {
            "count": ok, "p50Ms": p50, "p95Ms": p50 * 2, "p99Ms": p50 * 3, "maxMs": p50 * 4,
        },
        "health": {"requests": 300, "non200": 0, "p99Ms": health_max / 2, "maxMs": health_max},
        "distinctTargets": 10,
        "peakConnections": peak,
        "peakBusyConnections": peak,
        "log": {"http500": status_500, "http503": 0, "connectionLimitErrors": status_500},
        "criteria": {
            "allAnswered200": status_500 == 0,
            "connectionsWithinPool": None if not pool_size else peak <= pool_size + 1,
            "healthWithinTimeout": health_max < 5000,
        },
        "passed": passed,
    }


def test_a_cell_is_summarized_by_median_and_range_over_its_runs():
    cell = pool.aggregate_cell(
        [_metrics(100.0, p50=10.0), _metrics(80.0, p50=30.0), _metrics(90.0, p50=20.0, status_500=3, passed=False)]
    )

    assert cell["runs"] == 3
    assert cell["passedRuns"] == 2
    assert cell["allAnswered200Runs"] == 2
    assert cell["healthWithinTimeoutRuns"] == 3
    assert cell["connectionsWithinPoolRuns"] is None
    assert cell["responses"] == {
        "200": 8100, "500": 3, "503": 0, "noResponse": 0, "connectionError": 0, "other": 0,
    }
    assert cell["throughputPerSecond"] == {"median": 90.0, "min": 80.0, "max": 100.0}
    assert cell["latencyP50Ms"] == {"median": 20.0, "min": 10.0, "max": 30.0}
    assert cell["latencyP95Ms"] == {"median": 40.0, "min": 20.0, "max": 60.0}
    assert cell["latencyP99Ms"] == {"median": 60.0, "min": 30.0, "max": 90.0}
    assert cell["peakConnections"] == {"median": 5, "min": 5, "max": 5}
    assert cell["healthMaxMs"] == {"median": 10.0, "min": 10.0, "max": 10.0}
    assert cell["connectionLimitErrors"] == 3


def test_latency_is_summarized_over_the_runs_that_had_successful_responses():
    some = pool.aggregate_cell([_metrics(100.0, p50=10.0), _metrics(0.0, p50=None, passed=False)])
    none = pool.aggregate_cell([_metrics(0.0, p50=None, passed=False)])

    assert some["latencyP50Ms"] == {"median": 10.0, "min": 10.0, "max": 10.0}
    assert none["latencyP50Ms"] is None


def test_pool_variants_count_the_runs_that_stayed_within_the_pool():
    cell = pool.aggregate_cell(
        [_metrics(100.0, pool_size=10, peak=11), _metrics(100.0, pool_size=10, peak=14, passed=False)]
    )

    assert cell["connectionsWithinPoolRuns"] == 1


# --- the decision ------------------------------------------------------------

CELLS = [f"{endpoint}/{level}" for endpoint in pool.ENDPOINTS for level in pool.LEVELS]


def _variant(throughput: float | dict, *, pool_size: int | None = None, runs: int = 5, failing: tuple[str, ...] = ()) -> dict:
    cells = {}
    for cell in CELLS:
        value = throughput[cell] if isinstance(throughput, dict) else throughput
        ok = cell not in failing
        cells[cell] = pool.aggregate_cell(
            [_metrics(value, pool_size=pool_size, passed=ok, status_500=0 if ok else 7) for _ in range(runs)]
        )
    return {"commit": "c" * 40, "poolSize": pool_size, "cells": cells}


def _variants(**overrides) -> dict:
    variants = {
        "baseline": _variant(100.0, failing=("run_create/200", "evaluate/200")),
        "eager-pool-10": _variant(5.0, pool_size=10, failing=tuple(CELLS)),
        "lazy-no-pool": _variant(100.0, pool_size=0),
        "pool-5": _variant(118.0, pool_size=5),
        "pool-10": _variant(120.0, pool_size=10),
        "pool-20": _variant(121.0, pool_size=20),
    }
    return variants | overrides


def test_the_smallest_pool_within_five_percent_of_the_best_is_chosen():
    decision = pool.decide(_variants())

    assert decision["poolSizeChosen"] == 5
    assert decision["poolAdopted"] is True
    assert decision["selectedVariant"] == "pool-5"
    assert decision["status"] == "passed"


def test_a_pool_more_than_five_percent_behind_the_best_in_any_cell_is_not_chosen():
    slow_in_one = {cell: 118.0 for cell in CELLS} | {"evaluate/100": 114.0}  # best there is 121

    decision = pool.decide(_variants(**{"pool-5": _variant(slow_in_one, pool_size=5)}))

    assert decision["poolSizeChosen"] == 10


def test_a_pool_that_misses_a_criterion_in_any_run_is_not_chosen():
    decision = pool.decide(_variants(**{"pool-5": _variant(118.0, pool_size=5, failing=("run_create/200",))}))

    assert decision["poolSizeChosen"] == 10


def test_the_pool_is_not_adopted_unless_it_is_clearly_faster_than_one_connection_per_request():
    # 3 % faster everywhere: within noise of opening a connection per request.
    decision = pool.decide(
        _variants(**{name: _variant(103.0, pool_size=size) for name, size in pool.POOL_VARIANTS.items()})
    )

    assert decision["poolSizeChosen"] == 5
    assert decision["poolAdopted"] is False
    assert decision["selectedVariant"] == "lazy-no-pool"
    assert decision["cellsWherePoolIsClearlyFaster"] == 0
    assert decision["status"] == "passed"


def test_the_pool_is_adopted_when_it_is_clearly_faster_in_half_of_the_cells():
    half = {cell: (106.0 if index < 4 else 100.0) for index, cell in enumerate(CELLS)}

    decision = pool.decide(
        _variants(**{name: _variant(half, pool_size=size) for name, size in pool.POOL_VARIANTS.items()})
    )

    assert decision["cellsWherePoolIsClearlyFaster"] == 4
    assert decision["poolAdopted"] is True


def test_the_pool_is_not_adopted_when_it_is_slower_in_any_cell():
    mixed = {cell: 120.0 for cell in CELLS} | {"evaluate/10": 94.0}

    decision = pool.decide(
        _variants(**{name: _variant(mixed, pool_size=size) for name, size in pool.POOL_VARIANTS.items()})
    )

    assert decision["poolAdopted"] is False


def test_no_pool_is_chosen_when_none_meets_the_criteria():
    failing = {name: _variant(120.0, pool_size=size, failing=("evaluate/200",)) for name, size in pool.POOL_VARIANTS.items()}

    decision = pool.decide(_variants(**failing))

    assert decision["poolSizeChosen"] is None
    assert decision["poolAdopted"] is False
    assert decision["selectedVariant"] == "lazy-no-pool"


def test_it_is_no_issue_when_the_old_code_already_met_the_criteria():
    decision = pool.decide(_variants(baseline=_variant(100.0)))

    assert decision["baselineMeetsCriteria"] is True
    assert decision["status"] == "no_issue_found"


def test_the_fix_is_incomplete_when_the_selected_configuration_misses_a_criterion():
    failing = {name: _variant(120.0, pool_size=size, failing=("evaluate/200",)) for name, size in pool.POOL_VARIANTS.items()}

    decision = pool.decide(_variants(**failing, **{"lazy-no-pool": _variant(100.0, pool_size=0, failing=("evaluate/200",))}))

    assert decision["selectedMeetsCriteria"] is False
    assert decision["status"] == "fix_incomplete"


def test_the_fix_is_incomplete_when_it_is_slower_than_the_old_code_where_the_old_code_worked():
    # The old code answered every request in every cell except the two at 200.
    slow = {name: _variant(94.0, pool_size=size) for name, size in pool.POOL_VARIANTS.items()}

    decision = pool.decide(_variants(**slow, **{"lazy-no-pool": _variant(94.0, pool_size=0)}))

    assert decision["selectedNotSlowerThanBaseline"] is False
    assert decision["status"] == "fix_incomplete"
    assert decision["cellsComparedWithBaseline"] == [cell for cell in CELLS if not cell.endswith("/200")]


def test_cells_where_the_old_code_failed_requests_are_not_compared_for_speed():
    # Slower only where the old code was failing requests: nothing to compare.
    slow_at_200 = {cell: (50.0 if cell.endswith("/200") else 100.0) for cell in CELLS}

    decision = pool.decide(
        _variants(
            **{name: _variant(slow_at_200, pool_size=size) for name, size in pool.POOL_VARIANTS.items()},
            **{"lazy-no-pool": _variant(slow_at_200, pool_size=0)},
        )
    )

    assert decision["selectedNotSlowerThanBaseline"] is True
    assert decision["status"] == "passed"


def test_it_is_incomplete_until_every_variant_has_five_runs_of_every_cell():
    short = pool.decide(_variants(**{"pool-20": _variant(121.0, pool_size=20, runs=4)}))
    missing = _variants()
    del missing["eager-pool-10"]

    assert short == {"status": "incomplete", "missing": [f"pool-20 {cell}: 4 of 5 runs" for cell in CELLS]}
    assert pool.decide(missing)["status"] == "incomplete"
    assert pool.decide(missing)["missing"][0] == "eager-pool-10 run_create/10: 0 of 5 runs"
