"""Turning the API's request profiles into the numbers the batch report states."""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import analyze_assignment_batch_profile as analysis  # noqa: E402

RUN_CREATE = "/decision/v1/promotions/demo_promotion/runs"
BUILD = "/decision/v1/promotion-runs/run_1/segment-assignments/build"
INSERT_UNITS = "INSERT ad_experiment_units #aaaaaa"
SELECT_MEMBERS = "SELECT promotion_run_target_bindings #bbbbbb"


def stage(kind: str, seconds: float, *, cpu: float = 0.0, calls: int = 1, rows: int = 0,
          first: float = 0.0, last: float | None = None, inclusive: float | None = None) -> dict:
    return {
        "kind": kind,
        "calls": calls,
        "seconds": seconds if inclusive is None else inclusive,
        "exclusiveSeconds": seconds,
        "cpuSeconds": cpu,
        "rows": rows,
        "firstStart": first,
        "lastEnd": first + seconds if last is None else last,
    }


def profile(path: str = BUILD, *, seconds: float = 100.0, response_end: float | None = 90.0,
            stages: dict | None = None, memory: dict | None = None, status: int | None = 200,
            process_cpu: float = 40.0) -> dict:
    return {
        "method": "POST",
        "path": path,
        "status": status,
        "startedAt": 1_700_000_000.0,
        "seconds": seconds,
        "responseStartSeconds": response_end,
        "responseEndSeconds": response_end,
        "processCpuSeconds": process_cpu,
        "memory": memory or {"startBytes": 100_000_000, "peakBytes": 400_000_000, "endBytes": 300_000_000},
        "stages": stages or {},
        "statements": {},
    }


def build_profile() -> dict:
    return profile(
        seconds=100.0,
        response_end=90.0,
        stages={
            "connection": stage("connect", 1.0, first=0.5),
            "build_assignments": stage("service", 20.0, cpu=19.0, first=0.4, inclusive=88.0),
            SELECT_MEMBERS: stage("sql", 6.0, cpu=1.0, calls=7, rows=66_667, first=2.0),
            SELECT_MEMBERS + " (rows)": stage("fetch", 4.0, cpu=4.0, calls=7, first=3.0),
            INSERT_UNITS: stage("sql", 50.0, cpu=10.0, calls=7, rows=66_667, first=20.0),
            "allocate_experiment_units": stage("python", 8.0, cpu=8.0, first=12.0),
            "COMMIT": stage("commit", 9.0, cpu=0.0, first=90.5),
        },
    )


# --- one request ------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "name"),
    [
        (RUN_CREATE, "run_create"),
        (BUILD, "build"),
        ("/decision/v1/promotion-runs/run_1/evaluation", None),
        ("/health", None),
    ],
)
def test_a_profile_is_recognised_by_the_endpoint_it_belongs_to(path: str, name: str | None):
    assert analysis.request_name(profile(path)) == name


def test_running_a_statement_and_reading_its_rows_are_one_stage():
    table = {row["name"]: row for row in analysis.stage_table(build_profile())}

    members = table[SELECT_MEMBERS]
    assert members["kind"] == "sql"
    assert members["seconds"] == pytest.approx(10.0)
    assert members["rowReadSeconds"] == pytest.approx(4.0)
    assert members["cpuSeconds"] == pytest.approx(5.0)
    assert members["calls"] == 7
    assert members["rows"] == 66_667
    assert SELECT_MEMBERS + " (rows)" not in table


def test_time_no_stage_accounts_for_is_shown_as_outside_the_service_call():
    table = {row["name"]: row for row in analysis.stage_table(build_profile())}

    # 100 s in all; the stages account for 1 + 20 + 10 + 50 + 8 + 9 = 98 s.
    assert table[analysis.OUTSIDE]["seconds"] == pytest.approx(2.0)
    assert table[analysis.OUTSIDE]["kind"] == "framework"
    assert sum(row["seconds"] for row in table.values()) == pytest.approx(100.0)
    assert sum(row["share"] for row in table.values()) == pytest.approx(1.0)


def test_the_stage_table_is_ordered_from_the_largest_and_states_each_share():
    table = analysis.stage_table(build_profile())

    assert [row["name"] for row in table][:3] == [INSERT_UNITS, "build_assignments", SELECT_MEMBERS]
    assert table[0]["share"] == pytest.approx(0.5)
    # The service's own time leaves out the stages that ran inside it.
    assert table[1]["seconds"] == pytest.approx(20.0)


def test_database_stages_say_how_long_they_waited_rather_than_worked():
    table = {row["name"]: row for row in analysis.stage_table(build_profile())}

    assert table[INSERT_UNITS]["waitSeconds"] == pytest.approx(40.0)
    assert table["COMMIT"]["waitSeconds"] == pytest.approx(9.0)
    assert table["allocate_experiment_units"]["waitSeconds"] is None


def test_cpu_measured_a_little_over_the_wall_time_is_not_a_negative_wait():
    request = profile(stages={"COMMIT": stage("commit", 0.001, cpu=0.0012)})

    (commit,) = [row for row in analysis.stage_table(request) if row["name"] == "COMMIT"]

    assert commit["waitSeconds"] == 0.0


def test_a_request_reports_its_transaction_and_what_happened_after_the_response():
    metrics = analysis.analyze_request(build_profile())

    assert metrics["seconds"] == pytest.approx(100.0)
    assert metrics["responseSeconds"] == pytest.approx(90.0)
    assert metrics["afterResponseSeconds"] == pytest.approx(10.0)
    # From taking the connection (0.5 s) to the end of COMMIT (99.5 s).
    assert metrics["transactionSeconds"] == pytest.approx(99.0)
    assert metrics["commitSeconds"] == pytest.approx(9.0)
    assert metrics["commitAfterResponse"] is True
    assert metrics["processCpuShare"] == pytest.approx(0.4)
    assert metrics["memory"] == {
        "startBytes": 100_000_000, "peakBytes": 400_000_000, "endBytes": 300_000_000,
        "growthBytes": 300_000_000,
    }
    assert metrics["topStage"] == {"name": INSERT_UNITS, "share": pytest.approx(0.5)}


def test_a_commit_before_the_response_is_reported_as_such():
    request = profile(
        RUN_CREATE,
        seconds=40.0,
        response_end=39.9,
        stages={"connection": stage("connect", 0.1, first=0.1), "COMMIT": stage("commit", 5.0, first=34.0)},
    )

    metrics = analysis.analyze_request(request)

    assert metrics["commitAfterResponse"] is False
    assert metrics["afterResponseSeconds"] == pytest.approx(0.1)


def test_a_request_that_never_committed_has_no_transaction_time():
    request = profile(status=500, response_end=None, stages={INSERT_UNITS: stage("sql", 5.0)})

    metrics = analysis.analyze_request(request)

    assert metrics["transactionSeconds"] is None
    assert metrics["commitSeconds"] is None
    assert metrics["responseSeconds"] is None
    assert metrics["afterResponseSeconds"] is None


# --- one run ----------------------------------------------------------------


def run_record(**overrides) -> dict:
    record = {
        "variant": "current",
        "commit": "a" * 40,
        "users": 100_000,
        "repetition": 1,
        "k6ExitCode": 0,
        "finish": {"profiles": 2, "waitedSeconds": 9.0, "complete": True},
        "walBytes": 150_000_000,
        "database": {
            "promotionRuns": 1,
            "adExperimentUnits": 66_667,
            "userSegmentAssignments": 66_667,
            "adExperimentUnitsFingerprint": "abc",
            "userSegmentAssignmentsFingerprint": "def",
        },
        "apiContainer": {"status": "running", "oomKilled": False, "restartCount": 0},
    }
    return record | overrides


def run_create_profile() -> dict:
    return profile(
        RUN_CREATE,
        seconds=40.0,
        response_end=39.9,
        memory={"startBytes": 90_000_000, "peakBytes": 120_000_000, "endBytes": 100_000_000},
        stages={
            "connection": stage("connect", 0.1, first=0.1),
            "UPDATE promotion_audience_exclusion_members #cccccc": stage("sql", 30.0, cpu=0.1, rows=66_667, first=1.0),
            "create_run": stage("service", 4.0, cpu=4.0, first=0.05, inclusive=34.0),
            "COMMIT": stage("commit", 5.0, first=34.5),
        },
    )


def test_a_run_adds_up_the_batch_and_names_its_largest_stage():
    metrics = analysis.analyze_run(run_record(), [run_create_profile(), build_profile()])

    assert metrics["targetedUsers"] == 66_667
    assert metrics["batchSeconds"] == pytest.approx(140.0)
    assert set(metrics["requests"]) == {"run_create", "build"}
    # Stages are compared across both requests of the batch.
    assert metrics["topStage"] == {
        "request": "build", "name": INSERT_UNITS, "seconds": pytest.approx(50.0),
        "share": pytest.approx(50.0 / 140.0),
    }
    assert metrics["transactionSeconds"] == {
        "run_create": pytest.approx(39.4), "build": pytest.approx(99.0),
    }


def test_a_run_reports_memory_growth_per_targeted_user():
    metrics = analysis.analyze_run(run_record(), [run_create_profile(), build_profile()])

    # Lowest reading before the batch 90 MB, highest during it 400 MB.
    assert metrics["memory"]["baselineBytes"] == 90_000_000
    assert metrics["memory"]["peakBytes"] == 400_000_000
    assert metrics["memory"]["growthBytes"] == 310_000_000
    assert metrics["memory"]["growthBytesPerTargetedUser"] == pytest.approx(310_000_000 / 66_667)
    assert metrics["memory"]["peakShareOfLimit"] == pytest.approx(400_000_000 / (2048 * 1024 * 1024))


def test_profiles_of_other_requests_are_ignored():
    other = profile("/decision/v1/promotion-runs/run_1/evaluation")

    metrics = analysis.analyze_run(run_record(), [run_create_profile(), other, build_profile()])

    assert set(metrics["requests"]) == {"run_create", "build"}


def test_a_run_without_both_profiles_has_no_batch_metrics():
    assert analysis.analyze_run(run_record(), [run_create_profile()]) is None


# --- validity ---------------------------------------------------------------


def _metrics(record: dict | None = None) -> dict:
    return analysis.analyze_run(record or run_record(), [run_create_profile(), build_profile()])


def test_a_clean_run_has_no_invalid_reason():
    assert analysis.invalid_reasons(run_record(), _metrics()) == []


def test_a_batch_request_that_failed_invalidates_a_run():
    record = run_record(k6ExitCode=108)

    assert analysis.invalid_reasons(record, _metrics(record)) == ["k6 ended with exit code 108"]


def test_missing_profiles_invalidate_a_run():
    record = run_record(finish={"profiles": 1, "waitedSeconds": 3600.0, "complete": False})

    assert "the API wrote 1 of 2 request profiles" in analysis.invalid_reasons(record, None)


@pytest.mark.parametrize(
    ("table", "found"),
    [("adExperimentUnits", "66000 and 66667"), ("userSegmentAssignments", "66667 and 66000")],
)
def test_unexpected_row_counts_invalidate_a_run(table: str, found: str):
    record = run_record(database=run_record()["database"] | {table: 66_000})

    assert analysis.invalid_reasons(record, _metrics(record)) == [
        f"expected 66667 experiment units and assignments, found {found}"
    ]


def test_an_api_restart_invalidates_a_run():
    record = run_record(apiContainer={"status": "running", "oomKilled": False, "restartCount": 1})

    assert analysis.invalid_reasons(record, _metrics(record)) == ["the API container restarted 1 time(s)"]


def test_an_out_of_memory_kill_is_an_outcome_and_not_an_invalid_run():
    record = run_record(
        k6ExitCode=108,
        finish={"profiles": 1, "waitedSeconds": 0.0, "complete": False},
        apiContainer={"status": "exited", "oomKilled": True, "restartCount": 0},
    )

    assert analysis.outcome(record) == "out_of_memory"
    assert analysis.invalid_reasons(record, None) == []


def test_a_run_that_finished_has_the_outcome_completed():
    assert analysis.outcome(run_record()) == "completed"


@pytest.mark.parametrize(
    "overrides",
    [
        {"k6ExitCode": 108},
        {"finish": {"profiles": 1, "waitedSeconds": 3600.0, "complete": False}},
    ],
    ids=["a request failed", "the API never finished"],
)
def test_a_run_that_neither_finished_nor_ran_out_of_memory_has_failed(overrides: dict):
    assert analysis.outcome(run_record(**overrides)) == "failed"


def test_a_run_that_never_recorded_its_result_is_invalid():
    assert analysis.invalid_reasons({"variant": "current", "users": 100_000}, None) == [
        "the run did not record its result"
    ]


# --- across runs ------------------------------------------------------------


def test_growth_is_described_by_an_exponent_between_two_sizes():
    # Five times the users, five times the time: linear.
    assert analysis.scaling_exponent((100_000, 20.0), (500_000, 100.0)) == pytest.approx(1.0)
    # Five times the users, twenty-five times the time: quadratic.
    assert analysis.scaling_exponent((100_000, 20.0), (500_000, 500.0)) == pytest.approx(2.0)
    assert analysis.scaling_exponent((100_000, 0.0), (500_000, 5.0)) is None


def test_a_stage_over_several_runs_is_summarised_by_median_and_range():
    runs = []
    for repetition, slow in enumerate([0.0, 2.0, 4.0, 6.0, 8.0], start=1):
        build = build_profile()
        build["seconds"] += slow
        build["stages"][INSERT_UNITS]["exclusiveSeconds"] += slow
        runs.append(analysis.analyze_run(run_record(repetition=repetition), [run_create_profile(), build]))

    insert = analysis.batch_stages(runs)[0]

    assert (insert["request"], insert["name"]) == ("build", INSERT_UNITS)
    assert insert["seconds"] == {"median": pytest.approx(54.0), "min": pytest.approx(50.0), "max": pytest.approx(58.0)}
    assert insert["shareOfBatch"]["median"] == pytest.approx(54.0 / 144.0)
    assert (insert["calls"], insert["rows"]) == (7, 66_667)


def test_a_stage_missing_from_some_runs_counts_as_zero_in_those_runs():
    with_extra = build_profile()
    with_extra["stages"]["ROLLBACK"] = stage("commit", 3.0)
    runs = [
        analysis.analyze_run(run_record(repetition=1), [run_create_profile(), with_extra]),
        analysis.analyze_run(run_record(repetition=2), [run_create_profile(), build_profile()]),
        analysis.analyze_run(run_record(repetition=3), [run_create_profile(), build_profile()]),
    ]

    rollback = next(row for row in analysis.batch_stages(runs) if row["name"] == "ROLLBACK")

    assert rollback["seconds"] == {"median": 0.0, "min": 0.0, "max": pytest.approx(3.0)}
    assert rollback["calls"] == 1


def test_profiles_are_read_one_per_line(tmp_path: Path):
    path = tmp_path / "requests.jsonl"
    path.write_text(json.dumps(run_create_profile()) + "\n" + json.dumps(build_profile()) + "\n")

    assert [analysis.request_name(item) for item in analysis.read_profiles(path)] == ["run_create", "build"]
    assert analysis.read_profiles(tmp_path / "missing.jsonl") == []


# --- the questions the report answers ----------------------------------------


def _runs(users: int, *, count: int = 5, scale: float = 1.0, memory_scale: float | None = None) -> list[dict]:
    """Runs at one size whose times, and memory growth, are `scale` times the fixture's."""
    memory_scale = scale if memory_scale is None else memory_scale
    runs = []
    for repetition in range(1, count + 1):
        profiles = []
        for made in (run_create_profile(), build_profile()):
            made["seconds"] *= scale
            if made["responseEndSeconds"] is not None:
                made["responseEndSeconds"] *= scale
                made["responseStartSeconds"] *= scale
            for recorded in made["stages"].values():
                for field in ("seconds", "exclusiveSeconds", "cpuSeconds", "firstStart", "lastEnd"):
                    recorded[field] *= scale
            start = made["memory"]["startBytes"]
            made["memory"]["peakBytes"] = start + (made["memory"]["peakBytes"] - start) * memory_scale
            profiles.append(made)
        runs.append(analysis.analyze_run(run_record(users=users, repetition=repetition), profiles))
    return runs


def test_stages_are_ranked_across_both_requests_by_their_share_of_the_batch():
    stages = analysis.batch_stages(_runs(100_000))

    assert [(row["request"], row["name"]) for row in stages][:3] == [
        ("build", INSERT_UNITS),
        ("run_create", "UPDATE promotion_audience_exclusion_members #cccccc"),
        ("build", "build_assignments"),
    ]
    assert stages[0]["kind"] == "sql"
    assert stages[0]["seconds"]["median"] == pytest.approx(50.0)
    assert stages[0]["shareOfBatch"]["median"] == pytest.approx(50.0 / 140.0)
    assert sum(row["shareOfBatch"]["median"] for row in stages) == pytest.approx(1.0)


def test_the_time_question_names_the_largest_stage_and_says_whether_it_is_over_half():
    under_half = analysis.time_answer(_runs(100_000))

    assert under_half["topStage"]["name"] == INSERT_UNITS
    assert under_half["topStage"]["request"] == "build"
    assert under_half["topStage"]["shareOfBatch"]["median"] == pytest.approx(50.0 / 140.0)
    assert under_half["overHalf"] is False

    runs = _runs(100_000)
    for run in runs:
        # Make the insert 150 of a 240 second batch.
        row = next(row for row in run["requests"]["build"]["stages"] if row["name"] == INSERT_UNITS)
        row["seconds"] += 100.0
        run["requests"]["build"]["seconds"] += 100.0
        run["batchSeconds"] += 100.0

    assert analysis.time_answer(runs)["overHalf"] is True


def test_the_time_question_splits_the_batch_by_where_the_time_went():
    kinds = analysis.time_answer(_runs(100_000))["byKind"]

    # sql 30 + 10 + 50, commit 5 + 9, connect 0.1 + 1, python 8, service 4 + 20, framework the rest.
    assert kinds["sql"]["seconds"]["median"] == pytest.approx(90.0)
    assert kinds["commit"]["seconds"]["median"] == pytest.approx(14.0)
    assert kinds["python"]["seconds"]["median"] == pytest.approx(8.0)
    assert kinds["service"]["seconds"]["median"] == pytest.approx(24.0)
    assert sum(kind["shareOfBatch"]["median"] for kind in kinds.values()) == pytest.approx(1.0)


def test_the_memory_question_compares_growth_with_the_number_of_users():
    proportional = analysis.memory_answer({100_000: _runs(100_000), 500_000: _runs(500_000, scale=5.0)})

    assert [size["users"] for size in proportional["sizes"]] == [100_000, 500_000]
    assert proportional["sizes"][0]["growthBytes"]["median"] == 310_000_000
    assert proportional["exponents"] == [
        {"fromUsers": 100_000, "toUsers": 500_000, "exponent": pytest.approx(1.0, abs=0.02)}
    ]
    assert proportional["proportional"] is True

    flat = analysis.memory_answer(
        {100_000: _runs(100_000), 500_000: _runs(500_000, scale=5.0, memory_scale=1.2)}
    )

    assert flat["exponents"][0]["exponent"] < 0.2
    assert flat["proportional"] is False


def test_the_memory_question_cannot_be_answered_from_one_size():
    answer = analysis.memory_answer({100_000: _runs(100_000)})

    assert answer["exponents"] == []
    assert answer["proportional"] is None


def test_the_transaction_question_reports_each_request_at_each_size():
    answer = analysis.transaction_answer({100_000: _runs(100_000), 500_000: _runs(500_000, scale=5.0)})

    first = answer[0]
    assert first["users"] == 100_000
    assert first["requests"]["run_create"]["transactionSeconds"]["median"] == pytest.approx(39.4)
    assert first["requests"]["build"]["transactionSeconds"]["median"] == pytest.approx(99.0)
    assert first["requests"]["build"]["commitAfterResponse"] == [True]
    assert first["requests"]["build"]["afterResponseSeconds"]["median"] == pytest.approx(10.0)
    assert answer[1]["requests"]["build"]["transactionSeconds"]["median"] == pytest.approx(495.0)


def test_time_growth_is_reported_between_consecutive_sizes():
    growth = analysis.time_growth({100_000: _runs(100_000), 500_000: _runs(500_000, scale=25.0)})

    assert growth == [{"fromUsers": 100_000, "toUsers": 500_000, "exponent": pytest.approx(2.0)}]


# --- run directories ----------------------------------------------------------


def write_run(source: Path, name: str, record: dict, profiles: list[dict], *,
              k6_ms: tuple[float, float] | None = (40_000.0, 90_000.0)) -> Path:
    directory = source / name
    directory.mkdir(parents=True)
    (directory / "run.json").write_text(json.dumps(record))
    (directory / "requests.jsonl").write_text("".join(json.dumps(item) + "\n" for item in profiles))
    if k6_ms is not None:
        (directory / "points.json").write_text(k6_points(*k6_ms))
    return directory


def out_of_memory_record(**overrides) -> dict:
    return run_record(
        k6ExitCode=99,
        finish={"profiles": 1, "waitedSeconds": 40.0, "complete": False},
        apiContainer={"status": "exited", "oomKilled": True, "restartCount": 0},
        database=None,
        **overrides,
    )


def test_a_run_directory_is_loaded_with_its_metrics(tmp_path: Path):
    directory = write_run(tmp_path, "before-u0100000-01", run_record(), [run_create_profile(), build_profile()])

    run = analysis.load_run(directory / "run.json")

    assert run["name"] == "before-u0100000-01"
    assert run["outcome"] == "completed"
    assert run["reasons"] == []
    assert run["metrics"]["batchSeconds"] == pytest.approx(140.0)


def test_a_run_killed_for_memory_is_loaded_as_a_result_without_batch_metrics(tmp_path: Path):
    directory = write_run(tmp_path, "before-u1000000-01", out_of_memory_record(users=1_000_000), [run_create_profile()])

    run = analysis.load_run(directory / "run.json")

    assert run["outcome"] == "out_of_memory"
    assert run["reasons"] == []
    assert run["metrics"] is None


def test_loading_stops_at_a_run_that_breaks_a_discard_rule(tmp_path: Path):
    write_run(tmp_path, "before-u0100000-01", run_record(), [run_create_profile(), build_profile()])
    write_run(tmp_path, "before-u0100000-02", run_record(repetition=2, k6ExitCode=107), [run_create_profile(), build_profile()])

    with pytest.raises(SystemExit) as stopped:
        analysis.load_runs(tmp_path)

    assert "before-u0100000-02: k6 ended with exit code 107" in str(stopped.value)
    assert "before-u0100000-01" not in str(stopped.value)


def test_discarded_runs_are_kept_apart_from_the_runs_that_count(tmp_path: Path):
    write_run(tmp_path, "before-u0100000-01", run_record(), [run_create_profile(), build_profile()])
    write_run(tmp_path / "invalid", "before-u0100000-02", run_record(repetition=2, k6ExitCode=107), [])

    runs, discarded = analysis.load_runs(tmp_path)

    assert [run["name"] for run in runs] == ["before-u0100000-01"]
    assert [(run["name"], run["reasons"][0]) for run in discarded] == [
        ("before-u0100000-02", "k6 ended with exit code 107")
    ]


def write_memory_samples(directory: Path, *, seconds: float = 100.0, pauses: tuple[tuple[float, float], ...] = ()) -> None:
    """Memory samples every half second, as the API process writes them.

    pauses are (after this many seconds, the machine stopped for this long).
    """
    at, lines, pending = 1_798_000_000.0, [], sorted(pauses)
    elapsed = 0.0
    while elapsed <= seconds:
        lines.append(json.dumps({"at": at, "residentBytes": 90_000_000}))
        at += 0.5
        elapsed += 0.5
        if pending and elapsed >= pending[0][0]:
            at += pending.pop(0)[1]
    (directory / "memory.jsonl").write_text("\n".join(lines) + "\n")


def test_memory_samples_taken_without_a_break_show_no_stop(tmp_path: Path):
    write_memory_samples(tmp_path)

    sampling = analysis.sample_breaks(tmp_path)

    assert sampling["longestGapSeconds"] == pytest.approx(0.5)
    assert (sampling["breaks"], sampling["stoppedSeconds"]) == (0, 0.0)


def test_long_breaks_between_memory_samples_are_counted_as_stops(tmp_path: Path):
    write_memory_samples(tmp_path, pauses=((10.0, 800.0), (40.0, 59.0), (60.0, 20.0)))

    sampling = analysis.sample_breaks(tmp_path)

    assert sampling["longestGapSeconds"] == pytest.approx(800.5)
    assert sampling["breaks"] == 2
    assert sampling["stoppedSeconds"] == pytest.approx(860.0)


def test_a_run_directory_without_memory_samples_says_nothing_about_stops(tmp_path: Path):
    assert analysis.sample_breaks(tmp_path) is None


def test_a_run_during_which_the_machine_stopped_is_invalid(tmp_path: Path):
    directory = write_run(tmp_path, "before-u0100000-01", run_record(), [run_create_profile(), build_profile()])
    write_memory_samples(directory, pauses=((10.0, 800.0), (40.0, 59.0)))

    run = analysis.load_run(directory / "run.json")

    assert run["reasons"] == [
        "the machine stopped for 860 s during the run (2 break(s) of more than 30 s between memory samples)"
    ]
    assert run["metrics"] is None


def test_a_run_sampled_without_a_break_counts(tmp_path: Path):
    directory = write_run(tmp_path, "before-u0100000-01", run_record(), [run_create_profile(), build_profile()])
    write_memory_samples(directory)

    run = analysis.load_run(directory / "run.json")

    assert run["reasons"] == []
    assert run["metrics"] is not None


def test_a_run_during_which_the_machine_stopped_has_to_be_set_aside_before_the_analysis(tmp_path: Path):
    directory = write_run(tmp_path, "before-u1000000-01", run_record(users=1_000_000,
                          database=run_record()["database"] | {"adExperimentUnits": 666_667, "userSegmentAssignments": 666_667}),
                          [run_create_profile(), build_profile()])
    write_memory_samples(directory, pauses=((10.0, 5950.9),))

    with pytest.raises(SystemExit) as stopped:
        analysis.load_runs(tmp_path)

    assert "before-u1000000-01: the machine stopped for 5951 s during the run" in str(stopped.value)


def test_a_directory_without_runs_is_refused(tmp_path: Path):
    with pytest.raises(SystemExit, match="no runs found"):
        analysis.load_runs(tmp_path)


def _loaded(tmp_path: Path) -> list[dict]:
    write_run(tmp_path, "before-u0100000-01", run_record(variant="before"), [run_create_profile(), build_profile()])
    killed = write_run(
        tmp_path, "before-u1000000-01", out_of_memory_record(variant="before", users=1_000_000), [run_create_profile()]
    )
    (killed / "points.json").write_text(k6_points(40_000.0, 0.0).splitlines()[0] + "\n")
    return analysis.load_runs(tmp_path)[0]


def _csv(path: Path) -> list[dict[str, str]]:
    import csv

    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def test_the_runs_table_shows_the_longest_break_between_memory_samples_of_each_run(tmp_path: Path):
    sampled = write_run(tmp_path, "before-u0100000-01", run_record(variant="before"), [run_create_profile(), build_profile()])
    write_memory_samples(sampled)
    write_run(tmp_path, "before-u0100000-02", run_record(variant="before", repetition=2),
              [run_create_profile(), build_profile()])

    analysis.write_runs_csv(tmp_path / "runs.csv", analysis.load_runs(tmp_path)[0])

    first, second = _csv(tmp_path / "runs.csv")
    assert first["longest_sample_gap_seconds"] == "0.5"
    assert second["longest_sample_gap_seconds"] == ""


def test_the_runs_table_has_one_row_per_run_and_leaves_unmeasured_values_empty(tmp_path: Path):
    analysis.write_runs_csv(tmp_path / "runs.csv", _loaded(tmp_path))

    completed, killed = _csv(tmp_path / "runs.csv")
    assert completed["run"] == "before-u0100000-01"
    assert (completed["variant"], completed["users"], completed["targeted_users"]) == ("before", "100000", "66667")
    assert completed["outcome"] == "completed"
    assert (completed["timers"], completed["k6_run_create_seconds"], completed["k6_build_seconds"]) == (
        "True", "40.0", "90.0",
    )
    assert float(completed["batch_seconds"]) == pytest.approx(140.0)
    assert float(completed["build_transaction_seconds"]) == pytest.approx(99.0)
    assert completed["build_commit_after_response"] == "True"
    assert completed["memory_growth_bytes"] == "310000000"
    assert (completed["experiment_units"], completed["serving_assignments"]) == ("66667", "66667")
    assert completed["experiment_units_fingerprint"] == "abc"
    assert (killed["run"], killed["outcome"]) == ("before-u1000000-01", "out_of_memory")
    # k6 had the first response before the API was killed during the second request.
    assert (killed["k6_run_create_seconds"], killed["k6_build_seconds"]) == ("40.0", "")
    assert killed["batch_seconds"] == ""
    assert killed["memory_growth_bytes"] == ""
    assert killed["experiment_units"] == ""


def test_the_stages_table_has_one_row_per_stage_of_each_completed_run(tmp_path: Path):
    analysis.write_stages_csv(tmp_path / "stages.csv", _loaded(tmp_path))

    rows = _csv(tmp_path / "stages.csv")
    assert {row["run"] for row in rows} == {"before-u0100000-01"}
    insert = next(row for row in rows if row["stage"] == INSERT_UNITS)
    assert (insert["request"], insert["kind"], insert["calls"], insert["rows"]) == ("build", "sql", "7", "66667")
    assert float(insert["seconds"]) == pytest.approx(50.0)
    assert float(insert["wait_seconds"]) == pytest.approx(40.0)
    assert float(insert["share_of_batch"]) == pytest.approx(50.0 / 140.0, abs=1e-6)
    outside = next(row for row in rows if row["stage"] == analysis.OUTSIDE and row["request"] == "build")
    assert (outside["calls"], outside["cpu_seconds"], outside["wait_seconds"]) == ("", "", "")
    # Every second of the batch is in exactly one row.
    assert sum(float(row["seconds"]) for row in rows) == pytest.approx(140.0)


def test_a_variant_is_summarised_per_size_with_what_happened_to_its_runs(tmp_path: Path):
    summary = analysis.summarize_variant(_loaded(tmp_path))

    assert summary["commit"] == "a" * 40
    small, large = summary["sizes"]
    assert (small["users"], small["runs"], small["outcomes"]) == (100_000, 1, {"completed": 1})
    assert small["time"]["topStage"]["name"] == INSERT_UNITS
    assert small["batchSeconds"]["median"] == pytest.approx(140.0)
    assert (large["users"], large["runs"], large["outcomes"]) == (1_000_000, 1, {"out_of_memory": 1})
    assert large["time"] is None and large["batchSeconds"] is None
    # Only sizes with a completed run enter the answers.
    assert [size["users"] for size in summary["memory"]["sizes"]] == [100_000]
    assert [size["users"] for size in summary["transactions"]] == [100_000]
    assert summary["timeGrowth"] == []


# --- what the timers cost ------------------------------------------------------


def k6_points(run_create_ms: float, build_ms: float) -> str:
    def point(name: str, value: float) -> str:
        return json.dumps(
            {
                "metric": "http_req_duration",
                "type": "Point",
                "data": {
                    "time": "2026-12-23T06:57:25.632100634Z",
                    "value": value,
                    "tags": {"name": name, "status": "200", "method": "POST"},
                },
            }
        )

    return point("batch_run_create", run_create_ms) + "\n" + point("batch_build", build_ms) + "\n"


def test_the_response_times_k6_saw_are_read_per_request(tmp_path: Path):
    (tmp_path / "points.json").write_text(k6_points(40_500.0, 90_250.0))

    assert analysis.k6_response_seconds(tmp_path / "points.json") == {
        "run_create": pytest.approx(40.5), "build": pytest.approx(90.25),
    }
    assert analysis.k6_response_seconds(tmp_path / "missing.json") is None


def test_a_run_without_timers_needs_no_profiles_to_be_valid(tmp_path: Path):
    record = run_record(variant="plain", timers=False, finish={"profiles": None, "waitedSeconds": 9.0, "complete": True})
    directory = write_run(tmp_path, "plain-u0100000-01", record, [])

    run = analysis.load_run(directory / "run.json")

    assert run["reasons"] == []
    assert run["outcome"] == "completed"
    assert run["metrics"] is None
    assert run["k6"] == {"run_create": pytest.approx(40.0), "build": pytest.approx(90.0)}


def test_a_run_without_timers_whose_batch_never_settled_is_invalid(tmp_path: Path):
    record = run_record(timers=False, finish={"profiles": None, "waitedSeconds": 3600.0, "complete": False})

    assert analysis.invalid_reasons(record, None) == ["the database still had work in progress when the wait ended"]


@pytest.mark.parametrize("points", [None, ""], ids=["no file", "no points"])
def test_a_run_without_the_response_times_k6_saw_is_invalid(tmp_path: Path, points: str | None):
    directory = write_run(
        tmp_path, "before-u0100000-01", run_record(), [run_create_profile(), build_profile()], k6_ms=None
    )
    if points is not None:
        (directory / "points.json").write_text(points)

    assert analysis.load_run(directory / "run.json")["reasons"] == [
        "k6 recorded no response time for run_create, build"
    ]


def _k6_runs(tmp_path: Path, variant: str, pairs: list[tuple[float, float]], *, timers: bool) -> list[dict]:
    runs = []
    for repetition, (run_create_ms, build_ms) in enumerate(pairs, start=1):
        record = run_record(variant=variant, timers=timers, repetition=repetition)
        profiles = [run_create_profile(), build_profile()] if timers else []
        if not timers:
            record["finish"] = {"profiles": None, "waitedSeconds": 9.0, "complete": True}
        directory = write_run(
            tmp_path, f"{variant}-u0100000-{repetition:02d}", record, profiles, k6_ms=(run_create_ms, build_ms)
        )
        runs.append(analysis.load_run(directory / "run.json"))
    return runs


def test_the_cost_of_the_timers_is_the_ratio_of_the_response_times_with_and_without_them(tmp_path: Path):
    timed = _k6_runs(tmp_path, "before", [(42_000.0, 99_000.0), (44_000.0, 101_000.0), (43_000.0, 100_000.0)], timers=True)
    plain = _k6_runs(tmp_path, "plain", [(40_000.0, 80_000.0), (41_000.0, 79_000.0), (39_000.0, 81_000.0)], timers=False)

    overhead = analysis.timer_overhead(timed, plain)

    assert overhead["users"] == 100_000
    assert overhead["runs"] == {"withTimers": 3, "withoutTimers": 3}
    assert overhead["requests"]["run_create"]["withTimers"]["median"] == pytest.approx(43.0)
    assert overhead["requests"]["run_create"]["withoutTimers"]["median"] == pytest.approx(40.0)
    assert overhead["requests"]["run_create"]["ratio"] == pytest.approx(43.0 / 40.0)
    assert overhead["requests"]["build"]["ratio"] == pytest.approx(1.25)


def test_the_cost_of_the_timers_only_compares_runs_of_the_same_size(tmp_path: Path):
    timed = _k6_runs(tmp_path, "before", [(42_000.0, 99_000.0)], timers=True)
    plain = _k6_runs(tmp_path, "plain", [(40_000.0, 80_000.0)], timers=False)
    timed[0]["record"]["users"] = 500_000

    assert analysis.timer_overhead(timed, plain) is None


# --- what to fix, and the status ------------------------------------------------

SIZES = (100_000, 500_000, 1_000_000)
TARGETED = {100_000: 66_667, 500_000: 333_334, 1_000_000: 666_667}


def _write_variant(source: Path, variant: str, users: int, *, count: int = 5, insert_seconds: float = 50.0,
                   fingerprint: str = "abc", killed: bool = False, timers: bool = True,
                   select_seconds: float | None = None) -> None:
    """Runs of one variant at one size. The insert of the experiment units is the largest stage,
    unless select_seconds makes the read of the bindings larger."""
    for repetition in range(1, count + 1):
        name = f"{variant}-u{users:07d}-{repetition:02d}"
        if killed:
            directory = write_run(
                source, name, out_of_memory_record(variant=variant, users=users, repetition=repetition),
                [run_create_profile()],
            )
            (directory / "points.json").write_text(k6_points(40_000.0, 0.0).splitlines()[0] + "\n")
            continue
        build = build_profile()
        build["stages"][INSERT_UNITS]["exclusiveSeconds"] = insert_seconds
        if select_seconds is not None:
            build["stages"][SELECT_MEMBERS]["exclusiveSeconds"] = select_seconds
        database = {
            "promotionRuns": 1,
            "adExperimentUnits": TARGETED[users],
            "userSegmentAssignments": TARGETED[users],
            "adExperimentUnitsFingerprint": fingerprint,
            "userSegmentAssignmentsFingerprint": "def",
        }
        record = run_record(variant=variant, users=users, repetition=repetition, database=database, timers=timers)
        write_run(source, name, record, [run_create_profile(), build] if timers else [])


def _variants(source: Path) -> dict[str, dict]:
    runs, _ = analysis.load_runs(source)
    return analysis.summarize_variants(runs)


def _measured(source: Path, *, killed_at: tuple[int, ...] = ()) -> None:
    for users in SIZES:
        _write_variant(source, "before", users, killed=users in killed_at)


def test_the_fix_goes_after_the_largest_stage_at_the_largest_size_whose_runs_all_completed(tmp_path: Path):
    _measured(tmp_path, killed_at=(1_000_000,))

    target = analysis.fix_target(_variants(tmp_path)["before"])

    assert (target["users"], target["request"], target["stage"], target["kind"]) == (
        500_000, "build", INSERT_UNITS, "sql",
    )
    assert target["seconds"] == pytest.approx(50.0)
    assert target["shareOfBatch"] == pytest.approx(50.0 / 140.0)
    # 10 s of the 50 s were this process's own CPU time; the rest was waiting for the database.
    assert target["cpuShare"] == pytest.approx(0.2)
    assert target["waitShare"] == pytest.approx(0.8)


def test_a_size_with_one_run_that_did_not_complete_is_not_where_the_fix_is_chosen(tmp_path: Path):
    _write_variant(tmp_path, "before", 100_000)
    _write_variant(tmp_path, "before", 500_000, count=4)
    write_run(
        tmp_path, "before-u0500000-05",
        out_of_memory_record(variant="before", users=500_000, repetition=5), [run_create_profile()],
        k6_ms=None,
    )

    assert analysis.fix_target(_variants(tmp_path)["before"])["users"] == 100_000


def test_there_is_nothing_to_choose_a_fix_from_when_no_size_completed(tmp_path: Path):
    _write_variant(tmp_path, "before", 100_000, killed=True)

    assert analysis.fix_target(_variants(tmp_path)["before"]) is None


def _target(
    kind: str, *, cpu_share: float | None, wait_share: float | None = None,
    stage: str = "INSERT ad_experiment_units #99e22f",
) -> dict:
    return {"kind": kind, "stage": stage, "cpuShare": cpu_share, "waitShare": wait_share}


@pytest.mark.parametrize("kind", ["service", "python", "framework"])
def test_a_stage_of_this_repositorys_python_code_is_fixed_in_the_code(kind: str):
    assert analysis.fix_rule(_target(kind, cpu_share=None), schema_function_share=None) == "python"


def test_a_statement_that_spends_half_its_time_in_this_process_is_fixed_in_the_code():
    target = _target("sql", cpu_share=0.5, wait_share=0.5)

    assert analysis.fix_rule(target, schema_function_share=None) == "python"


@pytest.mark.parametrize(
    "stage",
    [
        "INSERT ad_experiment_units #99e22f",
        "UPDATE promotion_audience_exclusion_members #5ad2d3",
        "DELETE user_segment_assignments #000001",
        "SELECT finalize_uplift_assignment_execution() #b7f4c9",
    ],
)
def test_a_waiting_statement_that_can_run_schema_functions_cannot_be_ruled_on_without_the_diagnosis(stage: str):
    target = _target("sql", cpu_share=0.49, wait_share=0.51, stage=stage)

    assert analysis.fix_rule(target, schema_function_share=None) is None


def test_a_waiting_statement_that_only_reads_tables_is_fixed_as_a_statement_without_the_diagnosis():
    # Reading a table fires no trigger and the statement calls no function,
    # so the share the diagnosis would report is zero by its own definition.
    target = _target("sql", cpu_share=0.0, wait_share=1.0, stage="SELECT segment_audience_members #ae2224")

    assert analysis.fix_rule(target, schema_function_share=None) == "statement"


def test_a_waiting_statement_whose_time_is_in_schema_functions_is_not_fixed_here():
    target = _target("sql", cpu_share=0.2, wait_share=0.8)

    assert analysis.fix_rule(target, schema_function_share=0.5) == "contract_schema"


def test_a_waiting_statement_whose_time_is_not_in_schema_functions_is_fixed_as_a_statement():
    target = _target("sql", cpu_share=0.2, wait_share=0.8)

    assert analysis.fix_rule(target, schema_function_share=0.49) == "statement"


def test_time_in_commit_is_not_fixed_here():
    target = _target("commit", cpu_share=0.0, wait_share=1.0)

    assert analysis.fix_rule(target, schema_function_share=None) == "contract_schema"


def test_the_experiment_is_incomplete_until_every_size_has_five_runs(tmp_path: Path):
    _write_variant(tmp_path, "before", 100_000)
    _write_variant(tmp_path, "before", 500_000, count=4)

    decision = analysis.decide(_variants(tmp_path), schema_function_share=0.9)

    assert decision["status"] == "incomplete"
    assert decision["missing"] == ["before 500000 users: 4 of 5 runs", "before 1000000 users: 0 of 5 runs"]


def test_runs_killed_for_memory_count_towards_the_five(tmp_path: Path):
    _measured(tmp_path, killed_at=(1_000_000,))

    assert analysis.decide(_variants(tmp_path), schema_function_share=0.9)["status"] == "follow_up_required"


def test_the_experiment_is_incomplete_without_the_diagnosis_its_rule_needs(tmp_path: Path):
    _measured(tmp_path)

    decision = analysis.decide(_variants(tmp_path), schema_function_share=None)

    assert decision["status"] == "incomplete"
    assert decision["fixTarget"]["stage"] == INSERT_UNITS
    assert decision["fixRule"] is None
    assert decision["missing"] == ["the share of the largest stage's time spent in schema functions"]


def test_a_read_only_statement_is_fixed_and_judged_without_the_diagnosis(tmp_path: Path):
    for users in SIZES:
        _write_variant(tmp_path, "before", users, insert_seconds=5.0, select_seconds=45.0)
        _write_variant(tmp_path, "after", users, insert_seconds=5.0, select_seconds=10.0)

    decision = analysis.decide(_variants(tmp_path), schema_function_share=None)

    assert decision["fixTarget"]["stage"] == SELECT_MEMBERS
    assert (decision["fixRule"], decision["schemaFunctionShare"]) == ("statement", None)
    assert decision["status"] == "passed"
    # A statement's stage includes reading its rows: 4 s in the fixture, before and after.
    assert [item["ratio"] for item in decision["comparison"]] == [pytest.approx(14.0 / 49.0)] * 3


def test_time_in_the_contract_schema_leaves_a_follow_up_and_no_fix(tmp_path: Path):
    _measured(tmp_path)

    decision = analysis.decide(_variants(tmp_path), schema_function_share=0.8)

    assert decision["status"] == "follow_up_required"
    assert decision["fixRule"] == "contract_schema"
    assert decision["schemaFunctionShare"] == 0.8
    assert "comparison" not in decision


def test_a_fix_needs_its_own_five_runs_at_every_size(tmp_path: Path):
    _measured(tmp_path)
    _write_variant(tmp_path, "after", 100_000, insert_seconds=20.0)

    decision = analysis.decide(_variants(tmp_path), schema_function_share=0.1)

    assert decision["status"] == "incomplete"
    assert decision["fixRule"] == "statement"
    assert decision["missing"] == ["after 500000 users: 0 of 5 runs", "after 1000000 users: 0 of 5 runs"]


def _fixed(source: Path, *, insert_seconds: float = 25.0, fingerprint: str = "abc") -> dict:
    _measured(source)
    for users in SIZES:
        _write_variant(source, "after", users, insert_seconds=insert_seconds, fingerprint=fingerprint)
    return analysis.decide(_variants(source), schema_function_share=0.1)


def test_a_fix_passes_when_the_stage_takes_half_the_time_and_leaves_the_same_rows(tmp_path: Path):
    decision = _fixed(tmp_path)

    assert decision["status"] == "passed"
    assert [item["users"] for item in decision["comparison"]] == list(SIZES)
    first = decision["comparison"][0]
    assert (first["beforeSeconds"], first["afterSeconds"]) == (pytest.approx(50.0), pytest.approx(25.0))
    assert first["ratio"] == pytest.approx(0.5)
    assert first["sameResult"] is True and first["passed"] is True


def test_a_fix_that_does_not_halve_the_stage_is_incomplete(tmp_path: Path):
    decision = _fixed(tmp_path, insert_seconds=25.5)

    assert decision["status"] == "fix_incomplete"
    assert all(item["sameResult"] and not item["passed"] for item in decision["comparison"])


def test_a_fix_that_changes_who_is_assigned_is_incomplete(tmp_path: Path):
    decision = _fixed(tmp_path, fingerprint="changed")

    assert decision["status"] == "fix_incomplete"
    assert all(item["ratio"] == pytest.approx(0.5) and not item["sameResult"] for item in decision["comparison"])


def test_a_fix_is_compared_only_at_the_sizes_both_versions_completed(tmp_path: Path):
    _measured(tmp_path, killed_at=(1_000_000,))
    for users in SIZES:
        _write_variant(tmp_path, "after", users, insert_seconds=10.0, killed=users == 1_000_000)

    decision = analysis.decide(_variants(tmp_path), schema_function_share=0.1)

    assert decision["status"] == "passed"
    assert [item["users"] for item in decision["comparison"]] == [100_000, 500_000]


def test_a_replaced_statement_is_compared_under_its_new_name(tmp_path: Path):
    _measured(tmp_path)
    for users in SIZES:
        _write_variant(tmp_path, "after", users, insert_seconds=0.0)

    renamed = "allocate_experiment_units"  # 8 s in the fixture
    decision = analysis.decide(_variants(tmp_path), schema_function_share=0.1, after_stage=renamed)

    assert decision["afterStage"] == renamed
    assert decision["comparison"][0]["afterSeconds"] == pytest.approx(8.0)
    assert decision["status"] == "passed"


def test_runs_without_timers_are_summarised_apart_and_do_not_enter_the_decision(tmp_path: Path):
    _measured(tmp_path)
    _write_variant(tmp_path, "before-plain", 100_000, timers=False)

    variants = _variants(tmp_path)

    assert set(variants) == {"before", "before-plain"}
    assert variants["before-plain"]["timers"] is False and variants["before"]["timers"] is True
    assert analysis.decide(variants, schema_function_share=0.8)["status"] == "follow_up_required"


# --- the committed evidence -------------------------------------------------------

DIAGNOSIS = {
    "commit": "a" * 40,
    "users": 1_000_000,
    "batchSeconds": 150.0,
    "stages": [
        {"request": "build", "name": INSERT_UNITS, "kind": "sql", "seconds": 60.0},
        {"request": "run_create", "name": INSERT_UNITS, "kind": "sql", "seconds": 1.0},
    ],
    "functions": [
        {"function": "prevent_ad_experiment_unit_mutation", "calls": 666_667, "totalSeconds": 45.0, "selfSeconds": 45.0},
    ],
    "triggers": [
        {
            "function": "prevent_ad_experiment_unit_mutation", "table": "ad_experiment_units",
            "trigger": "trg_ad_experiment_unit_immutable", "deferred": False, "events": ["INSERT", "DELETE", "UPDATE"],
        },
    ],
}


def test_the_diagnosis_is_read_for_the_stage_the_fix_would_go_after():
    target = {"request": "build", "stage": INSERT_UNITS}

    share = analysis.target_schema_share(target, DIAGNOSIS)

    assert share["stageSeconds"] == 60.0  # the build's insert, not the other request's
    assert share["functions"] == ["prevent_ad_experiment_unit_mutation"]
    assert share["share"] == pytest.approx(0.75)
    assert (share["users"], share["commit"]) == (1_000_000, "a" * 40)


def _evidence(tmp_path: Path, **options) -> tuple[dict, Path]:
    source = tmp_path / "raw"
    _measured(source)
    _write_variant(source, "before-plain", 100_000, timers=False)
    runs, discarded = analysis.load_runs(source)
    output = tmp_path / "evidence"
    summary = analysis.write_evidence(
        output, runs, invalid=discarded, environment={"hostMachine": "arm64"}, recorded_at="2026-12-24",
        harness_commit="b" * 40, code=[], sources=[], **options,
    )
    return summary, output


def test_the_evidence_holds_the_tables_and_a_summary_that_names_them(tmp_path: Path):
    summary, output = _evidence(tmp_path, diagnosis=DIAGNOSIS)

    assert sorted(path.name for path in output.iterdir()) == [
        "function-diagnosis.json", "runs.csv", "stages.csv", "summary.json",
    ]
    assert json.loads((output / "summary.json").read_text()) == summary
    assert [item["path"] for item in summary["derivedEvidence"]] == [
        "runs.csv", "stages.csv", "function-diagnosis.json",
    ]
    assert json.loads((output / "function-diagnosis.json").read_text()) == DIAGNOSIS
    assert (summary["id"], summary["claimScope"]) == ("assignment-batch-profile-v1", "local_single_node_before_after_only")
    assert len(_csv(output / "runs.csv")) == 20


def test_the_limitations_describe_only_the_diagnoses_that_were_run(tmp_path: Path):
    plans = tmp_path / "plans.txt"
    plans.write_text("# before\n")

    neither, _ = _evidence(tmp_path / "neither")
    functions, _ = _evidence(tmp_path / "functions", diagnosis=DIAGNOSIS)
    planned, _ = _evidence(tmp_path / "planned", plans={"before-analyzed": plans})

    def about(summary: dict) -> list[str]:
        return [word for word in ("function-time", "plan") if any(f"{word} diagnos" in line for line in summary["limitations"])]

    assert (about(neither), about(functions), about(planned)) == ([], ["function-time"], ["plan"])


def test_plan_diagnoses_are_copied_into_the_evidence_under_their_names(tmp_path: Path):
    before, after = tmp_path / "a" / "plans.txt", tmp_path / "b" / "plans.txt"
    for path, text in ((before, "# before\n"), (after, "# after\n")):
        path.parent.mkdir()
        path.write_text(text)

    summary, output = _evidence(tmp_path, plans={"before-analyzed": before, "after-analyzed": after})

    assert (output / "plans-before-analyzed.txt").read_text() == "# before\n"
    assert (output / "plans-after-analyzed.txt").read_text() == "# after\n"
    assert summary["planDiagnoses"] == [
        {"name": "before-analyzed", "path": "plans-before-analyzed.txt"},
        {"name": "after-analyzed", "path": "plans-after-analyzed.txt"},
    ]
    # Listed with the other derived files, so the validator checks their hashes.
    assert [item["path"] for item in summary["derivedEvidence"]] == [
        "runs.csv", "stages.csv", "plans-before-analyzed.txt", "plans-after-analyzed.txt",
    ]


def test_without_plan_diagnoses_the_summary_lists_none(tmp_path: Path):
    summary, _ = _evidence(tmp_path)

    assert summary["planDiagnoses"] == []


@pytest.mark.parametrize("value", ["before", "=plans.txt", "be fore=plans.txt", "../x=plans.txt"])
def test_a_malformed_plan_argument_is_rejected(value: str):
    with pytest.raises(argparse.ArgumentTypeError):
        analysis.parse_plans_argument(value)


def test_a_plan_argument_is_a_name_and_a_file():
    assert analysis.parse_plans_argument("after-none=out/plans.txt") == ("after-none", Path("out/plans.txt"))


def test_the_summary_applies_the_rules_with_the_share_the_diagnosis_found(tmp_path: Path):
    summary, _ = _evidence(tmp_path, diagnosis=DIAGNOSIS)

    decision = summary["decision"]
    assert summary["status"] == decision["status"] == "follow_up_required"
    assert decision["fixTarget"]["stage"] == INSERT_UNITS
    assert decision["schemaFunctionShare"] == pytest.approx(0.75)
    assert summary["functionDiagnosis"]["functions"] == ["prevent_ad_experiment_unit_mutation"]


def test_without_a_diagnosis_the_summary_is_incomplete_and_no_diagnosis_file_is_written(tmp_path: Path):
    summary, output = _evidence(tmp_path)

    assert summary["status"] == "incomplete"
    assert summary["functionDiagnosis"] is None
    assert not (output / "function-diagnosis.json").exists()


def test_the_summary_states_the_answers_per_variant_and_what_the_timers_cost(tmp_path: Path):
    summary, _ = _evidence(tmp_path, diagnosis=DIAGNOSIS)

    assert list(summary["variants"]) == ["before", "before-plain"]
    before = summary["variants"]["before"]
    assert [size["users"] for size in before["sizes"]] == list(SIZES)
    assert before["memory"]["proportional"] is False  # the fixture's growth is the same at every size
    assert summary["timerOverhead"]["users"] == 100_000
    assert summary["timerOverhead"]["runs"] == {"withTimers": 5, "withoutTimers": 5}
    assert summary["criteria"]["requiredRunsPerSize"] == 5
    assert summary["scenario"]["sizes"] == list(SIZES)


def test_discarded_runs_are_listed_with_their_reasons(tmp_path: Path):
    source = tmp_path / "raw"
    _measured(source)
    write_run(source / "invalid", "before-u0100000-06", run_record(variant="before", k6ExitCode=1), [])
    runs, discarded = analysis.load_runs(source)

    summary = analysis.write_evidence(
        tmp_path / "evidence", runs, invalid=discarded, environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[],
    )

    (listed,) = summary["invalidRuns"]
    assert (listed["run"], listed["variant"]) == ("before-u0100000-06", "before")
    assert "k6 ended with exit code 1" in listed["reasons"]


def test_a_run_set_aside_because_the_machine_stopped_is_listed_with_what_it_measured(tmp_path: Path):
    source = tmp_path / "raw"
    _measured(source)
    stopped = write_run(
        source / "invalid", "before-u0100000-01",
        run_record(variant="before", batchSeconds=143.5), [run_create_profile(), build_profile()],
    )
    write_memory_samples(stopped, pauses=((10.0, 799.8),))
    runs, discarded = analysis.load_runs(source)

    summary = analysis.write_evidence(
        tmp_path / "evidence", runs, invalid=discarded, environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[],
    )

    (listed,) = summary["invalidRuns"]
    assert (listed["users"], listed["repetition"], listed["batchSeconds"]) == (100_000, 1, 143.5)
    assert listed["longestSampleGapSeconds"] == pytest.approx(800.3)
    assert listed["reasons"] == [
        "the machine stopped for 800 s during the run (1 break(s) of more than 30 s between memory samples)"
    ]


# --- choosing between ways to rewrite a statement --------------------------------

CANDIDATE = "SELECT promotion_run_target_bindings #c0ffee"
DIAGNOSES = [(users, statistics) for users in (100_000, 500_000) for statistics in ("analyzed", "none")]


def measured_with_a_slow_read(source: Path, *, run_create_seconds: float = 20.0, build_seconds: float = 45.0) -> dict:
    """Runs of the code as it is whose largest stage is the read of the bindings; both requests run it.

    The build spends 4 s more reading the rows, so its stage takes 49 s.
    """
    for users in SIZES:
        for repetition in range(1, 6):
            create = run_create_profile()
            create["stages"]["UPDATE promotion_audience_exclusion_members #cccccc"]["exclusiveSeconds"] = (
                30.0 - run_create_seconds
            )
            create["stages"][SELECT_MEMBERS] = stage("sql", run_create_seconds, cpu=0.1, rows=3, first=2.0)
            build = build_profile()
            build["stages"][INSERT_UNITS]["exclusiveSeconds"] = 5.0
            build["stages"][SELECT_MEMBERS]["exclusiveSeconds"] = build_seconds
            database = {
                "promotionRuns": 1,
                "adExperimentUnits": TARGETED[users],
                "userSegmentAssignments": TARGETED[users],
                "adExperimentUnitsFingerprint": "abc",
                "userSegmentAssignmentsFingerprint": "def",
            }
            record = run_record(variant="before", users=users, repetition=repetition, database=database)
            write_run(source, f"before-u{users:07d}-{repetition:02d}", record, [create, build])
    return _variants(source)


def write_candidate(directory: Path, *, statement: str = CANDIDATE, commit: str = "c" * 40,
                    seconds: dict | None = None, default: tuple[float | None, float] = (1.0, 2.0),
                    skip: tuple = (), k6_exit: int = 0) -> Path:
    """The plan diagnoses of one candidate, as diagnose_batch_plans.py leaves them.

    seconds maps (users, statistics) to the time the statement took in run creation and in the
    build; None for run creation leaves the statement out of that request.
    """
    for users, statistics in DIAGNOSES:
        if (users, statistics) in skip:
            continue
        create_seconds, build_seconds = (seconds or {}).get((users, statistics), default)
        run_directory = directory / f"plans-{statistics}-u{users:07d}"
        run_directory.mkdir(parents=True)
        record = {
            "commit": commit, "users": users, "statistics": statistics, "k6ExitCode": k6_exit,
            "finish": {"profiles": 2, "waitedSeconds": 1.0, "complete": True}, "batchSeconds": 30.0,
        }
        (run_directory / "run.json").write_text(json.dumps(record))
        create = run_create_profile()
        if create_seconds is not None:
            create["stages"][statement] = stage("sql", create_seconds, calls=1)
        build = build_profile()
        for replaced in (SELECT_MEMBERS, SELECT_MEMBERS + " (rows)"):
            del build["stages"][replaced]
        build["stages"][statement] = stage("sql", build_seconds, calls=2)
        (run_directory / "requests.jsonl").write_text(json.dumps(create) + "\n" + json.dumps(build) + "\n")
    return directory


def _selection(tmp_path: Path, **candidates: dict) -> dict:
    variants = measured_with_a_slow_read(tmp_path / "raw")
    rows = []
    for name, options in candidates.items():
        rows += analysis.load_candidate(name, CANDIDATE, write_candidate(tmp_path / name, **options))
    return analysis.select_candidate(rows, variants["before"], analysis.fix_target(variants["before"]))


def test_a_candidate_is_read_from_its_plan_diagnoses_one_row_per_request(tmp_path: Path):
    rows = analysis.load_candidate("except", CANDIDATE, write_candidate(tmp_path / "except"))

    assert {(row["users"], row["statistics"], row["request"]) for row in rows} == {
        (users, statistics, request) for users, statistics in DIAGNOSES for request in ("run_create", "build")
    }
    assert len(rows) == 8
    build = next(
        row for row in rows if (row["users"], row["statistics"], row["request"]) == (100_000, "analyzed", "build")
    )
    assert build == {
        "candidate": "except", "commit": "c" * 40, "users": 100_000, "statistics": "analyzed",
        "request": "build", "stage": CANDIDATE, "calls": 2, "seconds": pytest.approx(2.0),
    }


def test_a_candidate_whose_statement_ran_in_no_request_of_a_diagnosis_is_refused(tmp_path: Path):
    directory = write_candidate(tmp_path / "except")

    with pytest.raises(ValueError, match="plans-analyzed-u0100000: no request ran SELECT x #000000"):
        analysis.load_candidate("except", "SELECT x #000000", directory)


def test_a_candidate_diagnosis_whose_batch_failed_is_refused(tmp_path: Path):
    directory = write_candidate(tmp_path / "except", k6_exit=99)

    with pytest.raises(ValueError, match="plans-analyzed-u0100000: the batch did not finish"):
        analysis.load_candidate("except", CANDIDATE, directory)


def test_a_candidate_diagnosis_during_which_the_machine_stopped_is_refused(tmp_path: Path):
    directory = write_candidate(tmp_path / "except")
    write_memory_samples(directory / "plans-none-u0500000", pauses=((10.0, 119.8),))

    with pytest.raises(ValueError, match="plans-none-u0500000: the machine stopped for 120 s during the run"):
        analysis.load_candidate("except", CANDIDATE, directory)


def test_a_directory_without_plan_diagnoses_is_not_a_candidate(tmp_path: Path):
    with pytest.raises(ValueError, match="no plan diagnoses"):
        analysis.load_candidate("except", CANDIDATE, tmp_path)


def test_a_candidate_may_take_up_to_half_of_the_time_before_in_each_request(tmp_path: Path):
    # Before: 20 s in run creation, 49 s in the build. Exactly half of each is still allowed.
    selection = _selection(tmp_path, **{"except": {"default": (10.0, 24.5)}})

    assert selection["targetStage"] == SELECT_MEMBERS
    assert all(row["withinLimit"] for row in selection["rows"])
    limits = {row["request"]: (row["beforeMedianSeconds"], row["limitSeconds"]) for row in selection["rows"]}
    assert limits == {"run_create": (pytest.approx(20.0), pytest.approx(10.0)),
                      "build": (pytest.approx(49.0), pytest.approx(24.5))}
    assert len(selection["rows"]) == 8
    assert selection["candidates"] == [
        {"name": "except", "commit": "c" * 40, "stage": CANDIDATE, "discarded": False,
         "longestSecondsAtPickUsers": pytest.approx(24.5)},
    ]
    assert selection["chosen"] == "except"


def test_a_candidate_over_the_limit_in_one_request_of_one_diagnosis_is_discarded(tmp_path: Path):
    # Fast everywhere, except run creation without statistics at the small size.
    selection = _selection(tmp_path, count={"default": (0.1, 0.2), "seconds": {(100_000, "none"): (10.1, 0.2)}})

    over = [row for row in selection["rows"] if not row["withinLimit"]]
    assert [(row["users"], row["statistics"], row["request"]) for row in over] == [(100_000, "none", "run_create")]
    assert selection["candidates"][0]["discarded"] is True
    assert selection["chosen"] is None


def test_the_candidate_whose_worst_time_at_the_larger_size_is_shortest_is_chosen(tmp_path: Path):
    # "count" is faster in most diagnoses, but its worst time at 500,000 users is longer.
    selection = _selection(
        tmp_path,
        count={"default": (0.1, 0.2), "seconds": {(500_000, "none"): (9.0, 0.2)}},
        **{"except": {"default": (1.0, 2.0), "seconds": {(500_000, "analyzed"): (1.0, 6.0)}}},
    )

    worst = {item["name"]: item["longestSecondsAtPickUsers"] for item in selection["candidates"]}
    assert worst == {"count": pytest.approx(9.0), "except": pytest.approx(6.0)}
    assert [item["discarded"] for item in selection["candidates"]] == [False, False]
    assert selection["chosen"] == "except"


def test_a_discarded_candidate_is_not_chosen_however_fast_it_is_at_the_larger_size(tmp_path: Path):
    selection = _selection(
        tmp_path,
        count={"default": (0.01, 0.02), "seconds": {(100_000, "none"): (15.0, 0.02)}},
        **{"except": {"default": (1.0, 2.0)}},
    )

    assert selection["chosen"] == "except"


def test_a_candidate_without_one_of_its_four_diagnoses_stops_the_selection(tmp_path: Path):
    with pytest.raises(ValueError, match="except has no time for run_create at 500000 users, statistics none"):
        _selection(tmp_path, **{"except": {"skip": ((500_000, "none"),)}})


def test_a_candidate_must_have_run_in_every_request_that_ran_the_statement_before(tmp_path: Path):
    with pytest.raises(ValueError, match="except has no time for run_create at 100000 users, statistics analyzed"):
        _selection(tmp_path, **{"except": {"default": (None, 2.0)}})


def test_candidates_cannot_be_chosen_between_before_there_is_a_stage_to_fix(tmp_path: Path):
    rows = analysis.load_candidate("except", CANDIDATE, write_candidate(tmp_path / "except"))
    _write_variant(tmp_path / "raw", "before", 100_000, killed=True)

    with pytest.raises(ValueError, match="no stage to fix"):
        analysis.select_candidate(rows, _variants(tmp_path / "raw")["before"], None)


def measured_with_the_statement_replaced(source: Path, *, statement: str = CANDIDATE, commit: str = "c" * 40) -> None:
    """Runs of a fix that sends another statement in place of the read of the bindings: 1 s and 2 s."""
    for users in SIZES:
        for repetition in range(1, 6):
            create = run_create_profile()
            create["stages"]["UPDATE promotion_audience_exclusion_members #cccccc"]["exclusiveSeconds"] = 10.0
            create["stages"][statement] = stage("sql", 1.0, cpu=0.1, rows=3, first=2.0)
            build = build_profile()
            build["stages"][INSERT_UNITS]["exclusiveSeconds"] = 5.0
            for replaced in (SELECT_MEMBERS, SELECT_MEMBERS + " (rows)"):
                del build["stages"][replaced]
            build["stages"][statement] = stage("sql", 2.0, cpu=0.5, calls=2, rows=4, first=2.0)
            database = {
                "promotionRuns": 1,
                "adExperimentUnits": TARGETED[users],
                "userSegmentAssignments": TARGETED[users],
                "adExperimentUnitsFingerprint": "abc",
                "userSegmentAssignmentsFingerprint": "def",
            }
            record = run_record(variant="after", commit=commit, users=users, repetition=repetition, database=database)
            write_run(source, f"after-u{users:07d}-{repetition:02d}", record, [create, build])


def two_candidates(tmp_path: Path) -> list[dict]:
    """"except" (commit c...) stays within the limit; "count" (commit d...) is over it once."""
    rows = analysis.load_candidate("except", CANDIDATE, write_candidate(tmp_path / "except"))
    slow_once = {"default": (0.1, 0.2), "seconds": {(100_000, "none"): (15.0, 0.2)}}
    return rows + analysis.load_candidate(
        "count", CANDIDATE, write_candidate(tmp_path / "count", commit="d" * 40, **slow_once)
    )


def _evidence_with_candidates(tmp_path: Path, *, fix_commit: str | None = "c" * 40) -> tuple[dict, Path]:
    source = tmp_path / "raw"
    measured_with_a_slow_read(source)
    if fix_commit is not None:
        measured_with_the_statement_replaced(source, commit=fix_commit)
    runs, discarded = analysis.load_runs(source)
    output = tmp_path / "evidence"
    summary = analysis.write_evidence(
        output, runs, invalid=discarded, environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], after_stage=CANDIDATE, candidates=two_candidates(tmp_path),
    )
    return summary, output


def test_the_summary_records_which_candidate_was_chosen_and_the_table_every_time(tmp_path: Path):
    summary, output = _evidence_with_candidates(tmp_path)

    selection = summary["candidateSelection"]
    assert selection["chosen"] == "except"
    assert selection["path"] == "candidates.csv"
    assert selection["targetStage"] == SELECT_MEMBERS
    assert selection["rule"] == {
        "sizes": [100_000, 500_000], "statistics": ["analyzed", "none"], "limitRatio": 0.5, "pickUsers": 500_000,
    }
    assert [(item["name"], item["discarded"]) for item in selection["candidates"]] == [("except", False), ("count", True)]
    assert "rows" not in selection
    table = _csv(output / "candidates.csv")
    assert len(table) == 16
    over = [row for row in table if row["within_limit"] == "False"]
    assert [(row["candidate"], row["users"], row["statistics"], row["request"], row["seconds"], row["limit_seconds"])
            for row in over] == [("count", "100000", "none", "run_create", "15.0", "10.0")]
    assert "candidates.csv" in [item["path"] for item in summary["derivedEvidence"]]
    assert summary["status"] == "passed"


def test_candidates_can_be_recorded_before_the_fix_is_measured(tmp_path: Path):
    summary, _ = _evidence_with_candidates(tmp_path, fix_commit=None)

    assert summary["candidateSelection"]["chosen"] == "except"
    assert summary["status"] == "incomplete"


def test_candidates_can_be_recorded_while_the_fix_is_still_being_measured(tmp_path: Path):
    source = tmp_path / "raw"
    measured_with_a_slow_read(source)
    measured_with_the_statement_replaced(source)
    for unfinished in source.glob("after-u*-0[345]"):
        shutil.rmtree(unfinished)
    runs, discarded = analysis.load_runs(source)

    summary = analysis.write_evidence(
        tmp_path / "evidence", runs, invalid=discarded, environment=None, recorded_at="2026-12-25",
        harness_commit=None, code=[], sources=[], after_stage=CANDIDATE, candidates=two_candidates(tmp_path),
    )

    assert summary["candidateSelection"]["chosen"] == "except"
    assert summary["status"] == "incomplete"
    assert summary["decision"]["missing"] == [
        "after 100000 users: 2 of 5 runs", "after 500000 users: 2 of 5 runs", "after 1000000 users: 2 of 5 runs",
    ]


def test_measuring_a_fix_that_is_not_the_chosen_candidate_is_refused(tmp_path: Path):
    with pytest.raises(ValueError, match="the fix that was measured is commit dddddddddddd, the chosen candidate"):
        _evidence_with_candidates(tmp_path, fix_commit="d" * 40)


def test_evidence_without_candidates_has_no_selection(tmp_path: Path):
    summary, output = _evidence(tmp_path, diagnosis=DIAGNOSIS)

    assert "candidateSelection" not in summary
    assert not (output / "candidates.csv").exists()


def test_a_candidate_is_given_as_its_name_its_statement_and_its_diagnoses():
    assert analysis.candidate_argument(["except", CANDIDATE, "out/except"]) == (
        "except", CANDIDATE, Path("out/except"),
    )


@pytest.mark.parametrize("values", [["Except one", CANDIDATE, "out/except"], ["except", " ", "out/except"]])
def test_a_candidate_with_a_name_or_statement_that_cannot_be_used_is_refused(values: list[str]):
    with pytest.raises(ValueError, match="--candidate"):
        analysis.candidate_argument(values)


def test_the_raw_files_a_candidate_was_read_from_are_listed(tmp_path: Path):
    directory = write_candidate(tmp_path / "except")
    (directory / "plans-none-u0100000" / "plans.txt").write_text("# plans\n")

    files = analysis.candidate_source_files(directory)

    assert [str(path.relative_to(directory)) for path in files][:3] == [
        "plans-analyzed-u0100000/requests.jsonl", "plans-analyzed-u0100000/run.json",
        "plans-analyzed-u0500000/requests.jsonl",
    ]
    assert len(files) == 8  # the two files the times come from, for each of the four diagnoses
