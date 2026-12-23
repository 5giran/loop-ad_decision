"""Read k6 raw points and compute latency statistics.

k6 writes one JSON object per line. A request appears as an
http_req_duration point whose time is when the response arrived and whose
value is the latency in milliseconds; the send time is the difference.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class Request:
    name: str
    status: int
    sent_at: float  # seconds since the epoch
    latency_ms: float

    @property
    def finished_at(self) -> float:
        return self.sent_at + self.latency_ms / 1000


def _epoch_seconds(timestamp: str) -> float:
    # k6 writes nanoseconds; datetime keeps microseconds.
    head, _, fraction = timestamp.rstrip("Z").partition(".")
    return datetime.fromisoformat(f"{head}.{(fraction + '000000')[:6]}+00:00").timestamp()


def read_requests(points: Path) -> list[Request]:
    requests = []
    with points.open(encoding="utf-8") as handle:
        for line in handle:
            if '"http_req_duration"' not in line:
                continue
            row = json.loads(line)
            if row.get("type") != "Point" or row.get("metric") != "http_req_duration":
                continue
            data = row["data"]
            finished = _epoch_seconds(data["time"])
            latency_ms = float(data["value"])
            requests.append(
                Request(
                    name=data["tags"].get("name", ""),
                    status=int(data["tags"].get("status", 0)),
                    sent_at=finished - latency_ms / 1000,
                    latency_ms=latency_ms,
                )
            )
    requests.sort(key=lambda request: request.sent_at)
    return requests


def read_dropped_iterations(points: Path) -> dict[str, int]:
    """Arrivals k6 could not start, per scenario. Non-zero means the probe fell below its rate."""
    dropped: dict[str, int] = {}
    with points.open(encoding="utf-8") as handle:
        for line in handle:
            if '"dropped_iterations"' not in line:
                continue
            row = json.loads(line)
            if row.get("type") != "Point" or row.get("metric") != "dropped_iterations":
                continue
            scenario = row["data"]["tags"].get("scenario", "")
            dropped[scenario] = dropped.get(scenario, 0) + int(row["data"]["value"])
    return dropped


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile: the smallest value with at least that share at or below it."""
    if not values:
        raise ValueError("percentile of an empty list")
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def summarize(latencies_ms: list[float]) -> dict[str, float | int]:
    if not latencies_ms:
        return {"count": 0}
    return {
        "count": len(latencies_ms),
        "p50Ms": round(percentile(latencies_ms, 0.50), 3),
        "p95Ms": round(percentile(latencies_ms, 0.95), 3),
        "p99Ms": round(percentile(latencies_ms, 0.99), 3),
        "maxMs": round(max(latencies_ms), 3),
    }


def longest_slow_stretch_seconds(requests: list[Request], threshold_ms: float) -> float:
    """Longest run of consecutive requests, by send time, that all exceeded the threshold.

    With a fixed-rate probe this is how long a client that gives up after
    threshold_ms would have kept failing. The length is measured from the
    first slow request's send time to the last one's.
    """
    longest = 0.0
    start: float | None = None
    for request in requests:
        if request.latency_ms > threshold_ms:
            if start is None:
                start = request.sent_at
            longest = max(longest, request.sent_at - start)
        else:
            start = None
    return round(longest, 3)
