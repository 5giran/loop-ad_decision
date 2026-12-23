"""The load-experiment analysis must compute what the reports claim it computes."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "performance-tests" / "decision-api" / "tools"
sys.path.insert(0, str(TOOLS))

import latency  # noqa: E402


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


def _health(sent_offset: float, latency_ms: float) -> latency.Request:
    return latency.Request(name="health", status=200, sent_at=1000 + sent_offset, latency_ms=latency_ms)


def _blocked_run(block_seconds: float, *, tail: float = 40.0) -> list[latency.Request]:
    """A 10/s health probe around one batch that blocks the server for block_seconds.

    Baseline runs for 10 s, the batch starts at offset 10, and every probe sent
    while the server is blocked is answered the moment the block ends.
    """
    requests = []
    ticks = int((10 + block_seconds + tail) * 10)
    for tick in range(ticks):
        offset = tick / 10
        blocked_for = 10 + block_seconds - offset
        waiting = 10 <= offset < 10 + block_seconds
        requests.append(_health(offset, blocked_for * 1000 if waiting else 1.0))
    requests.append(
        latency.Request(name="batch_run_create", status=200, sent_at=1010, latency_ms=block_seconds * 500)
    )
    requests.append(
        latency.Request(
            name="batch_build", status=200, sent_at=1010 + block_seconds / 2, latency_ms=block_seconds * 500
        )
    )
    return sorted(requests, key=lambda request: request.sent_at)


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
