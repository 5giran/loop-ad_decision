"""The parts of the pool-recovery check that decide something."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import check_pool_recovery as check  # noqa: E402


class Stack:
    """Answers the check's questions from a script and records what it was asked."""

    def __init__(self, *, pool_sessions: list[int], dropped: int = 5, probes: list[str]) -> None:
        self._pool_sessions = list(pool_sessions)
        self._dropped = dropped
        self._probes = list(probes)
        self.asked: list[str] = []

    def psql(self, query: str) -> str:
        if "pg_terminate_backend" in query:
            self.asked.append("drop")
            return str(self._dropped)
        self.asked.append("count")
        return str(self._pool_sessions.pop(0) if len(self._pool_sessions) > 1 else self._pool_sessions[0])

    def compose(self, *arguments: str) -> SimpleNamespace:
        # The only compose call the check makes is the probe, inside the API container.
        assert arguments[:3] == ("exec", "-T", "decision-api")
        self.asked.append("probe")
        return SimpleNamespace(stdout=self._probes.pop(0))


def test_a_probe_reports_the_status_and_how_long_the_request_took():
    stack = Stack(pool_sessions=[5], probes=['{"status": 503, "seconds": 10.012}\n'])

    assert check.probe(stack) == {"status": 503, "seconds": 10.012}


def test_a_trial_drops_every_pool_session_then_times_the_next_two_requests():
    stack = Stack(
        pool_sessions=[5],
        probes=['{"status": 503, "seconds": 10.0}', '{"status": 200, "seconds": 0.02}'],
    )

    trial = check.run_trial(stack, pool_size=5, sleep=lambda _seconds: None)

    assert trial == {
        "dropped_sessions": 5,
        "first_status": 503,
        "first_seconds": 10.0,
        "next_status": 200,
        "next_seconds": 0.02,
    }
    assert stack.asked == ["count", "drop", "probe", "probe"]


def test_a_trial_waits_until_the_pool_is_whole_before_it_drops_the_sessions():
    # The previous trial's replacements may still be on their way.
    stack = Stack(
        pool_sessions=[3, 4, 5],
        probes=['{"status": 200, "seconds": 0.03}', '{"status": 200, "seconds": 0.02}'],
    )

    check.run_trial(stack, pool_size=5, sleep=lambda _seconds: None)

    assert stack.asked == ["count", "count", "count", "drop", "probe", "probe"]


def test_a_trial_does_not_start_from_a_pool_that_never_fills():
    stack = Stack(pool_sessions=[4], probes=[])

    with pytest.raises(check.CheckError, match="4 of 5 pool sessions"):
        check.run_trial(stack, pool_size=5, sleep=lambda _seconds: None)

    assert "drop" not in stack.asked


def test_a_trial_that_did_not_drop_the_whole_pool_is_not_a_measurement():
    stack = Stack(pool_sessions=[5], dropped=4, probes=[])

    with pytest.raises(check.CheckError, match="dropped 4 of 5"):
        check.run_trial(stack, pool_size=5, sleep=lambda _seconds: None)


def test_the_summary_counts_first_requests_that_were_answered_200():
    trials = [
        {"variant": "before", "first_status": 503, "first_seconds": 10.01, "next_status": 200, "next_seconds": 0.03},
        {"variant": "before", "first_status": 503, "first_seconds": 10.03, "next_status": 200, "next_seconds": 0.02},
        {"variant": "before", "first_status": 503, "first_seconds": 10.02, "next_status": 200, "next_seconds": 0.02},
        {"variant": "after", "first_status": 200, "first_seconds": 0.05, "next_status": 200, "next_seconds": 0.02},
        {"variant": "after", "first_status": 200, "first_seconds": 0.09, "next_status": 200, "next_seconds": 0.02},
    ]

    assert check.summarize(trials) == {
        "before": {
            "trials": 3,
            "firstAnswered200": 0,
            "firstSecondsMedian": 10.02,
            "firstSecondsMin": 10.01,
            "firstSecondsMax": 10.03,
            "nextAnswered200": 3,
        },
        "after": {
            "trials": 2,
            "firstAnswered200": 2,
            "firstSecondsMedian": 0.07,
            "firstSecondsMin": 0.05,
            "firstSecondsMax": 0.09,
            "nextAnswered200": 2,
        },
    }
