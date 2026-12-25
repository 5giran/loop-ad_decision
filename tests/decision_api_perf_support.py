"""Synthetic k6 runs for the load-experiment analysis tests."""
from __future__ import annotations

import sys
from pathlib import Path

PERF = Path(__file__).resolve().parents[1] / "performance-tests" / "decision-api"
TOOLS = PERF / "tools"
# Mounted into the API container by the profiling experiment.
PROFILING = PERF / "profiling"
for directory in (TOOLS, PROFILING):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

import latency  # noqa: E402


def health(sent_offset: float, latency_ms: float) -> latency.Request:
    return latency.Request(name="health", status=200, sent_at=1000 + sent_offset, latency_ms=latency_ms)


def blocked_run(block_seconds: float, *, tail: float = 40.0) -> list[latency.Request]:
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
        requests.append(health(offset, blocked_for * 1000 if waiting else 1.0))
    requests.append(
        latency.Request(name="batch_run_create", status=200, sent_at=1010, latency_ms=block_seconds * 500)
    )
    requests.append(
        latency.Request(
            name="batch_build", status=200, sent_at=1010 + block_seconds / 2, latency_ms=block_seconds * 500
        )
    )
    return sorted(requests, key=lambda request: request.sent_at)


def responsive_run(batch_seconds: float, health_ms: float = 2.0) -> list[latency.Request]:
    """The same probe around a batch that leaves the server responsive."""
    requests = [health(tick / 10, health_ms) for tick in range(int((10 + batch_seconds + 40) * 10))]
    requests.append(
        latency.Request(name="batch_run_create", status=200, sent_at=1010, latency_ms=batch_seconds * 500)
    )
    requests.append(
        latency.Request(
            name="batch_build", status=200, sent_at=1010 + batch_seconds / 2, latency_ms=batch_seconds * 500
        )
    )
    return sorted(requests, key=lambda request: request.sent_at)


def run_record(**overrides) -> dict:
    record = {
        "variant": "before",
        "commit": "a" * 40,
        "users": 100_000,
        "database": {"promotionRuns": 2, "adExperimentUnits": 66_667, "userSegmentAssignments": 66_667},
        "apiContainer": {"status": "running", "oomKilled": False, "restartCount": 0},
    }
    return record | overrides
