"""The parts of the batch-profiling experiment runner that decide something."""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import perf_stack  # noqa: E402
import run_assignment_batch_profile as runner  # noqa: E402


def test_a_variant_is_a_name_and_a_git_ref():
    assert runner.parse_variant("before=main") == runner.Variant("before", "main")
    assert runner.parse_variant("before=main").timers is True


def test_a_variant_can_run_without_the_stage_timers():
    # To measure what the timers themselves cost.
    assert runner.parse_variant("plain=main,timers=off") == runner.Variant("plain", "main", timers=False)
    assert runner.parse_variant("timed=main,timers=on") == runner.Variant("timed", "main", timers=True)


@pytest.mark.parametrize("value", ["before", "=main", "before=", "a=main,timers=maybe", "a=main,pool=5", "a=main,timers"])
def test_a_malformed_variant_is_rejected(value: str):
    with pytest.raises(argparse.ArgumentTypeError):
        runner.parse_variant(value)


def test_a_repetition_runs_every_size_from_the_smallest_with_the_variants_rotated():
    before, after = runner.Variant("before", "main"), runner.Variant("after", "HEAD")

    first = runner.plan([before, after], sizes=(500_000, 100_000), repetition=1)
    second = runner.plan([before, after], sizes=(500_000, 100_000), repetition=2)

    assert first == [(before, 100_000), (after, 100_000), (before, 500_000), (after, 500_000)]
    # So that drift over a long session does not always fall on the same variant.
    assert second == [(after, 100_000), (before, 100_000), (after, 500_000), (before, 500_000)]


def test_a_run_directory_names_the_variant_the_size_and_the_repetition():
    assert runner.run_name(runner.Variant("before", "main"), users=100_000, repetition=3) == "before-u0100000-03"


def test_only_a_profiled_stack_adds_the_profiling_overlay(tmp_path: Path):
    plain = perf_stack.Stack(image="image", output_dir=tmp_path)
    profiled = perf_stack.Stack(image="image", output_dir=tmp_path, profiled=True)

    assert str(perf_stack.PROFILE_COMPOSE_FILE) not in plain._compose("ps")
    command = profiled._compose("ps")
    files = [command[index + 1] for index, part in enumerate(command) if part == "--file"]
    # Later files override earlier ones, so the overlay has to come last.
    assert files == [*map(str, perf_stack.COMPOSE_FILES), str(perf_stack.PROFILE_COMPOSE_FILE)]
    assert perf_stack.PROFILE_COMPOSE_FILE.is_file()


def test_the_profiling_code_is_part_of_what_must_be_committed_before_measuring():
    assert "performance-tests/decision-api/profiling" in perf_stack.HARNESS_PATHS
    assert "performance-tests/decision-api/compose.profile.yml" in perf_stack.HARNESS_PATHS


class Sleeper:
    def __init__(self, on_sleep=None) -> None:
        self.slept = 0.0
        self._on_sleep = on_sleep

    def __call__(self, seconds: float) -> None:
        self.slept += seconds
        if self._on_sleep is not None:
            self._on_sleep(self.slept)


def test_waiting_for_profiles_returns_once_every_request_has_been_written(tmp_path: Path):
    profiles = tmp_path / "requests.jsonl"
    profiles.write_text('{"path": "run"}\n')

    def commit_finishes(slept: float) -> None:
        # The build's response is sent before its transaction commits; the
        # profile line is only written once the commit has finished.
        if slept >= 3:
            profiles.write_text('{"path": "run"}\n{"path": "build"}\n')

    sleeper = Sleeper(commit_finishes)

    result = runner.wait_for_profiles(
        profiles, expected=2, is_running=lambda: True, limit_seconds=60, sleep=sleeper
    )

    assert result == {"profiles": 2, "waitedSeconds": 3.0, "complete": True}


def test_waiting_for_profiles_stops_when_the_api_container_has_died(tmp_path: Path):
    profiles = tmp_path / "requests.jsonl"
    profiles.write_text('{"path": "run"}\n')

    result = runner.wait_for_profiles(
        profiles, expected=2, is_running=lambda: False, limit_seconds=60, sleep=Sleeper()
    )

    assert result == {"profiles": 1, "waitedSeconds": 0.0, "complete": False}


def test_waiting_for_profiles_gives_up_at_the_limit(tmp_path: Path):
    sleeper = Sleeper()

    result = runner.wait_for_profiles(
        tmp_path / "missing.jsonl", expected=2, is_running=lambda: True, limit_seconds=5, sleep=sleeper
    )

    assert result == {"profiles": 0, "waitedSeconds": 5.0, "complete": False}


class FakeStack:
    def __init__(self, answers: dict[str, str]) -> None:
        self._answers = answers
        self.queries: list[str] = []

    def psql(self, query: str) -> str:
        self.queries.append(query)
        for fragment, answer in self._answers.items():
            if fragment in query:
                return answer
        raise AssertionError(f"unexpected query: {query}")


def test_the_database_summary_counts_rows_and_fingerprints_who_was_assigned_what():
    stack = FakeStack(
        {
            "count(*) FROM promotion_runs": "1",
            "count(*) FROM ad_experiment_units": "66667",
            "count(*) FROM user_segment_assignments": "66667",
            "FROM ad_experiment_units": "abc123",
            "FROM user_segment_assignments": "def456",
        }
    )

    summary = runner.database_summary(stack)

    assert summary == {
        "promotionRuns": 1,
        "adExperimentUnits": 66667,
        "userSegmentAssignments": 66667,
        "adExperimentUnitsFingerprint": "abc123",
        "userSegmentAssignmentsFingerprint": "def456",
    }
    fingerprints = [query for query in stack.queries if "md5" in query]
    # Ordered, so the fingerprint does not depend on the order rows were written in.
    assert all("ORDER BY user_id" in query for query in fingerprints)


# --- waiting for a batch that runs without timers ----------------------------


def test_without_timers_the_runner_waits_until_the_database_has_no_work_in_progress():
    # The build answers before it commits, so the response alone does not
    # mean the batch is done.
    states = iter([{"idle in transaction/Client": 1}, {"active/-": 1, "idle/Client": 3}, {"idle/Client": 4}])
    sleeper = Sleeper()

    result = runner.wait_for_database(
        lambda: next(states), is_running=lambda: True, limit_seconds=60, sleep=sleeper
    )

    assert result == {"profiles": None, "waitedSeconds": 2.0, "complete": True}
    assert sleeper.slept == 2.0


def test_waiting_for_the_database_gives_up_at_the_limit_or_when_the_api_died():
    busy = {"active/-": 1}

    late = runner.wait_for_database(lambda: busy, is_running=lambda: True, limit_seconds=3, sleep=Sleeper())
    dead = runner.wait_for_database(lambda: busy, is_running=lambda: False, limit_seconds=60, sleep=Sleeper())

    assert late == {"profiles": None, "waitedSeconds": 3.0, "complete": False}
    assert dead == {"profiles": None, "waitedSeconds": 0.0, "complete": False}


# --- the state of the database when the batch starts ---------------------------


class SeedingStack:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def seed(self, *args: str) -> float:
        self.calls.append(("seed", args))
        return 5.678

    def psql(self, query: str) -> str:
        self.calls.append(("psql", query))
        return "ANALYZE"


def test_the_database_gets_planner_statistics_after_the_seed_and_before_the_batch():
    # Without them the plans of the batch depend on whether autovacuum
    # happened to analyze the new tables first, which differs from run to run.
    stack = SeedingStack()

    prepared = runner.prepare_database(stack, users=100_000)

    assert stack.calls == [("seed", ("--users", "100000", "--fast-load")), ("psql", "ANALYZE")]
    assert prepared == {"seedSeconds": 5.68, "statistics": "analyzed"}


def test_a_diagnosis_can_leave_the_seeded_tables_without_statistics():
    stack = SeedingStack()

    prepared = runner.prepare_database(stack, users=3_000, statistics="none")

    assert stack.calls == [("seed", ("--users", "3000", "--fast-load"))]
    assert prepared == {"seedSeconds": 5.68, "statistics": "none"}


def test_an_unknown_statistics_state_is_rejected():
    with pytest.raises(ValueError, match="statistics"):
        runner.prepare_database(SeedingStack(), users=3_000, statistics="stale")
