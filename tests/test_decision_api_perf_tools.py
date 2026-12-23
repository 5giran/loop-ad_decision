"""The load-experiment analysis must compute what the reports claim it computes."""
from __future__ import annotations

import json

import pytest

from tests.decision_api_perf_support import blocked_run as _blocked_run
from tests.decision_api_perf_support import health as _health
from tests.decision_api_perf_support import run_record as _record

import latency  # noqa: E402  (the support module puts the tools directory on sys.path)


def _point(metric: str, time: str, value: float, **tags: str) -> str:
    return json.dumps(
        {"metric": metric, "type": "Point", "data": {"time": time, "value": value, "tags": tags}}
    )


def test_read_requests_keeps_only_request_durations_and_derives_send_time(tmp_path):
    points = tmp_path / "points.json"
    points.write_text(
        "\n".join(
            [
                json.dumps({"type": "Metric", "metric": "http_req_duration", "data": {}}),
                _point("http_reqs", "2026-12-23T06:00:10.000000000Z", 1, name="health", status="200"),
                # Arrived at :12.5 after 2,500 ms, so it was sent at :10.0.
                _point("http_req_duration", "2026-12-23T06:00:12.500000000Z", 2500.0, name="health", status="200"),
                _point("http_req_duration", "2026-12-23T06:00:09.001500123Z", 1.5, name="batch_build", status="409"),
            ]
        )
        + "\n"
    )

    requests = latency.read_requests(points)

    assert [request.name for request in requests] == ["batch_build", "health"]
    assert requests[0].status == 409
    assert requests[1].latency_ms == 2500.0
    assert requests[1].sent_at == pytest.approx(requests[0].sent_at + 1.0, abs=1e-6)
    assert requests[1].finished_at == pytest.approx(requests[1].sent_at + 2.5)


def test_read_dropped_iterations_counts_per_scenario(tmp_path):
    points = tmp_path / "points.json"
    points.write_text(
        "\n".join(
            [
                _point("dropped_iterations", "2026-12-23T06:00:10Z", 1, scenario="health"),
                _point("dropped_iterations", "2026-12-23T06:00:11Z", 3, scenario="health"),
                _point("dropped_iterations", "2026-12-23T06:00:11Z", 1, scenario="probe_run_create"),
                _point("http_req_duration", "2026-12-23T06:00:12Z", 2.0, name="health", status="200"),
            ]
        )
        + "\n"
    )

    assert latency.read_dropped_iterations(points) == {"health": 4, "probe_run_create": 1}


def test_read_dropped_iterations_is_empty_when_the_probe_kept_its_rate(tmp_path):
    points = tmp_path / "points.json"
    points.write_text(_point("http_req_duration", "2026-12-23T06:00:12Z", 2.0, name="health", status="200") + "\n")

    assert latency.read_dropped_iterations(points) == {}


def test_percentile_is_nearest_rank():
    values = [float(value) for value in range(1, 101)]

    assert latency.percentile(values, 0.50) == 50.0
    assert latency.percentile(values, 0.99) == 99.0
    assert latency.percentile(values, 1.0) == 100.0
    assert latency.percentile([7.0], 0.99) == 7.0
    # 200 samples: the 99th percentile is the 198th value, not the maximum.
    assert latency.percentile([float(value) for value in range(1, 201)], 0.99) == 198.0


def test_percentile_of_nothing_is_an_error():
    with pytest.raises(ValueError):
        latency.percentile([], 0.5)


def test_summarize_reports_count_and_tail():
    summary = latency.summarize([1.0] * 98 + [50.0, 900.0])

    assert summary == {"count": 100, "p50Ms": 1.0, "p95Ms": 1.0, "p99Ms": 50.0, "maxMs": 900.0}
    assert latency.summarize([]) == {"count": 0}


def _requests(latencies_ms: list[float], *, interval: float = 0.1) -> list[latency.Request]:
    return [
        latency.Request(name="health", status=200, sent_at=1000 + index * interval, latency_ms=value)
        for index, value in enumerate(latencies_ms)
    ]


def test_longest_slow_stretch_spans_first_to_last_slow_send_time():
    # Ten requests 0.1 s apart; requests 2..6 are slow, then 8 alone is slow.
    requests = _requests([1, 1, 9000, 8900, 8800, 8700, 8600, 1, 6000, 1])

    assert latency.longest_slow_stretch_seconds(requests, 5000) == pytest.approx(0.4)


def test_longest_slow_stretch_is_zero_when_nothing_is_slow():
    assert latency.longest_slow_stretch_seconds(_requests([1, 2, 3]), 5000) == 0.0
    # Exactly at the threshold is not over it.
    assert latency.longest_slow_stretch_seconds(_requests([5000, 5000]), 5000) == 0.0


# --- event-loop blocking analysis -------------------------------------------

import analyze_event_loop_blocking as elb  # noqa: E402


def test_analyze_run_separates_baseline_from_the_batch_window():
    result = elb.analyze_run(_blocked_run(20))

    assert result["batch"]["runCreateMs"] == 10_000
    assert result["batch"]["buildMs"] == 10_000
    assert result["batch"]["totalSeconds"] == pytest.approx(20.0)
    assert result["healthBaseline"]["count"] == 100
    assert result["healthBaseline"]["maxMs"] == 1.0
    # 200 probes were sent inside the 20 s window plus the one at its closing edge.
    assert result["healthDuringBatch"]["count"] == 201
    assert result["healthDuringBatch"]["maxMs"] == 20_000.0


def test_analyze_run_fails_the_criteria_when_health_stalls_past_the_alb_timeout():
    result = elb.analyze_run(_blocked_run(20))

    assert result["criteria"] == {"maxBelowAlbTimeout": False, "p99WithinLimit": False}
    assert result["passed"] is False
    # Probes sent in the first 15 s of the block waited more than 5 s.
    assert result["healthDuringBatch"]["overTimeoutCount"] == 150
    assert result["healthDuringBatch"]["longestTimeoutStretchSeconds"] == pytest.approx(14.9)


def test_analyze_run_passes_when_health_stays_fast():
    requests = [_health(tick / 10, 2.0) for tick in range(600)]
    requests.append(latency.Request(name="batch_run_create", status=200, sent_at=1010, latency_ms=10_000))
    requests.append(latency.Request(name="batch_build", status=200, sent_at=1020, latency_ms=10_000))

    result = elb.analyze_run(sorted(requests, key=lambda request: request.sent_at))

    assert result["criteria"] == {"maxBelowAlbTimeout": True, "p99WithinLimit": True}
    assert result["passed"] is True
    assert result["albSimulation"]["unhealthyPhaseFraction"] == 0.0


def test_analyze_run_counts_failed_batch_and_probe_responses():
    requests = _blocked_run(1)
    requests.append(latency.Request(name="probe_run_create", status=500, sent_at=1010.5, latency_ms=3.0))
    requests.append(latency.Request(name="probe_run_create", status=200, sent_at=1010.7, latency_ms=3.0))

    result = elb.analyze_run(sorted(requests, key=lambda request: request.sent_at))

    assert result["probeRunCreateDuringBatch"]["count"] == 2
    assert result["probeRunCreateDuringBatch"]["non200Count"] == 1


def test_alb_simulation_needs_two_consecutive_failed_checks():
    # Checks every 30 s with a 5 s timeout fail only while the remaining block exceeds 5 s.
    # A 20 s block has a 15 s failing stretch: no start time fits two checks 30 s apart.
    assert elb.unhealthy_phase_fraction([r for r in _blocked_run(20) if r.name == "health"]) == 0.0
    # A 70 s block has a 65 s failing stretch: every start time puts two checks inside it.
    assert elb.unhealthy_phase_fraction([r for r in _blocked_run(70) if r.name == "health"]) == 1.0
    # A 50 s block has a 45 s failing stretch: half of the start times fit two checks.
    partial = elb.unhealthy_phase_fraction([r for r in _blocked_run(50) if r.name == "health"])
    assert partial == pytest.approx(0.5, abs=0.02)


def test_aggregate_reports_median_and_range_and_skips_missing_values():
    def run(max_ms: float, probe: dict) -> dict:
        metrics = elb.analyze_run(_blocked_run(max_ms / 1000))
        metrics["probeRunCreateDuringBatch"] = probe
        return {"metrics": metrics}

    summary = elb.aggregate(
        [
            run(20_000, {"count": 0, "non200Count": 0}),
            run(30_000, {"count": 3, "p50Ms": 4.0, "p99Ms": 9.0, "maxMs": 9.0, "non200Count": 0}),
            run(10_000, {"count": 2, "p50Ms": 6.0, "p99Ms": 7.0, "maxMs": 7.0, "non200Count": 0}),
        ]
    )

    assert summary["runs"] == 3
    assert summary["passedRuns"] == 0
    assert summary["healthDuringMaxMs"] == {"median": 20_000.0, "min": 10_000.0, "max": 30_000.0}
    # The run with no probe request inside its batch window contributes nothing.
    assert summary["probeRunCreateP50Ms"] == {"median": 5.0, "min": 4.0, "max": 6.0}
    assert elb.aggregate([run(20_000, {"count": 0, "non200Count": 0})])["probeRunCreateP50Ms"] is None


# --- pre-registered invalid-run rules and the experiment verdict -------------


def _metrics(block_seconds: float = 20, *, dropped: dict | None = None) -> dict:
    metrics = elb.analyze_run(_blocked_run(block_seconds))
    metrics["droppedProbeIterations"] = dropped or {}
    return metrics


def test_expected_assigned_users_is_two_of_three_even_segments():
    # 100,000 users split 33,334 / 33,333 / 33,333; the batch run uses the first two.
    assert elb.expected_assigned_users(100_000) == 66_667
    assert elb.expected_assigned_users(3_000) == 2_000
    assert elb.expected_assigned_users(5) == 4


def test_a_clean_run_has_no_invalid_reason():
    assert elb.invalid_reasons(_record(), _metrics()) == []


def test_dropped_probe_arrivals_invalidate_a_run():
    reasons = elb.invalid_reasons(_record(), _metrics(dropped={"health": 426}))

    assert reasons == ["k6 dropped 426 probe arrivals"]


def test_a_failed_batch_request_invalidates_a_run():
    metrics = _metrics()
    metrics["batch"]["buildStatus"] = 500

    assert elb.invalid_reasons(_record(), metrics) == ["batch responses were 200/500, expected 200/200"]


def test_unexpected_row_counts_invalidate_a_run():
    record = _record(
        database={"promotionRuns": 2, "adExperimentUnits": 66_667, "userSegmentAssignments": 0}
    )

    assert elb.invalid_reasons(record, _metrics()) == [
        "database holds 66667 units and 0 assignments, expected 66667 of each"
    ]


def test_an_api_restart_or_oom_kill_invalidates_a_run():
    record = _record(apiContainer={"status": "running", "oomKilled": True, "restartCount": 1})

    assert elb.invalid_reasons(record, _metrics()) == ["API container restarted 1 time(s), OOM killed: True"]


def test_a_run_that_never_recorded_its_result_is_invalid():
    record = _record()
    del record["database"]

    assert elb.invalid_reasons(record, None) == ["the run did not complete"]


def _variant(runs: int, passed: int) -> dict:
    return {"runs": runs, "passedRuns": passed}


def test_status_is_passed_when_the_fix_meets_the_criteria_the_old_code_missed():
    assert elb.experiment_status({"before": _variant(5, 0), "after": _variant(5, 5)}) == "passed"


def test_status_is_no_issue_found_when_the_old_code_already_met_the_criteria():
    assert elb.experiment_status({"before": _variant(5, 5), "after": _variant(5, 5)}) == "no_issue_found"


def test_status_is_fix_incomplete_when_any_run_after_the_fix_misses_the_criteria():
    assert elb.experiment_status({"before": _variant(5, 0), "after": _variant(5, 4)}) == "fix_incomplete"


def test_status_is_incomplete_until_every_variant_has_the_required_valid_runs():
    assert elb.experiment_status({"before": _variant(5, 0), "after": _variant(4, 4)}) == "incomplete"
    assert elb.experiment_status({"before": _variant(5, 0)}) == "incomplete"


# --- chart -------------------------------------------------------------------

import xml.etree.ElementTree as ElementTree  # noqa: E402

import chart_event_loop_blocking as chart  # noqa: E402
from tests.decision_api_perf_support import responsive_run as _responsive_run  # noqa: E402


def _plotted(tmp_path, runs: dict[str, list[latency.Request]]) -> str:
    timeseries = tmp_path / "health-timeseries.csv"
    elb.write_timeseries_csv(
        timeseries,
        {variant: {"name": f"{variant}-01", "requests": requests} for variant, requests in runs.items()},
    )
    output = tmp_path / "health-latency.svg"
    chart.write_chart(timeseries, output, subtitle="subtitle <with> markup")
    return output.read_text(encoding="utf-8")


def test_timeseries_marks_each_probe_with_its_phase(tmp_path):
    timeseries = tmp_path / "health-timeseries.csv"
    elb.write_timeseries_csv(timeseries, {"before": {"name": "before-01", "requests": _blocked_run(20)}})

    lines = timeseries.read_text().splitlines()
    health = [line.split(",") for line in lines[1:] if ",health," in line]

    assert lines[0] == "variant,run,request,phase,sent_offset_s,latency_ms,status"
    # 10 s of baseline, the 20 s batch window with both edges, then the 40 s tail.
    assert [sum(row[3] == phase for row in health) for phase in ("baseline", "batch", "after")] == [100, 201, 399]
    assert health[100] == ["before", "before-01", "health", "batch", "0.000", "20000.000", "200"]


def test_chart_legend_states_the_slowest_response_and_batch_time_of_each_series(tmp_path):
    svg = _plotted(tmp_path, {"before": _blocked_run(20), "after": _responsive_run(20, health_ms=2.0)})

    assert "수정 전: /health 최대 20.0초 (배치 20초)" in svg
    assert "수정 후: /health 최대 2.0ms (배치 20초)" in svg
    assert "ALB 헬스체크 타임아웃 5초" in svg
    assert "nan" not in svg and "inf" not in svg


def test_chart_is_well_formed_svg_even_when_the_subtitle_has_markup_characters(tmp_path):
    svg = _plotted(tmp_path, {"before": _blocked_run(20)})

    root = ElementTree.fromstring(svg)

    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert "subtitle &lt;with&gt; markup" in svg
