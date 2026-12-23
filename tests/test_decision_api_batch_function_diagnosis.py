"""Reading PostgreSQL's per-function times for the batch diagnosis."""
from __future__ import annotations

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import analyze_assignment_batch_profile as analysis  # noqa: E402
import diagnose_batch_functions as diagnosis  # noqa: E402

STATS = (
    "enforce_promotion_audience_exclusion_member_lifecycle|66667|31250.6|30100.25\n"
    "prevent_ad_experiment_unit_mutation|66667|900|900\n"
    "finalize_uplift_assignment_execution|1|4100.75|4000\n"
)


def test_function_statistics_are_read_with_times_in_seconds():
    functions = diagnosis.parse_function_stats(STATS)

    assert functions[0] == {
        "function": "enforce_promotion_audience_exclusion_member_lifecycle",
        "calls": 66_667,
        "totalSeconds": pytest.approx(31.2506),
        "selfSeconds": pytest.approx(30.10025),
    }
    assert [item["function"] for item in functions] == [
        "enforce_promotion_audience_exclusion_member_lifecycle",
        "finalize_uplift_assignment_execution",
        "prevent_ad_experiment_unit_mutation",
    ]


def test_no_function_calls_gives_an_empty_list():
    assert diagnosis.parse_function_stats("\n") == []


def test_the_report_states_each_function_as_a_share_of_the_batch():
    report = diagnosis.render(diagnosis.parse_function_stats(STATS), batch_seconds=100.0)

    lines = report.splitlines()
    assert lines[0].split("\t") == ["function", "calls", "self_seconds", "total_seconds", "self_share_of_batch"]
    assert lines[1].split("\t") == [
        "enforce_promotion_audience_exclusion_member_lifecycle", "66667", "30.100", "31.251", "0.3010",
    ]
    # Self times do not overlap, so they can be added up; total times cannot.
    assert lines[-1].split("\t") == ["(all functions)", "133335", "35.000", "", "0.3500"]


# --- which functions run inside a statement --------------------------------------

TRIGGERS = (
    "enforce_promotion_audience_exclusion_member_lifecycle|promotion_audience_exclusion_members|"
    "trg_promotion_audience_exclusion_member_lifecycle|f|INSERT,DELETE,UPDATE\n"
    "prevent_ad_experiment_unit_mutation|ad_experiment_units|trg_ad_experiment_unit_immutable|f|INSERT,DELETE,UPDATE\n"
    "check_units_complete|ad_experiment_units|trg_units_complete|t|INSERT\n"
    "touch_updated_at|ad_experiment_units|trg_touch|f|UPDATE\n"
)


def test_triggers_are_read_with_their_table_events_and_whether_they_wait_for_commit():
    triggers = diagnosis.parse_triggers(TRIGGERS)

    assert triggers[1] == {
        "function": "prevent_ad_experiment_unit_mutation",
        "table": "ad_experiment_units",
        "trigger": "trg_ad_experiment_unit_immutable",
        "deferred": False,
        "events": ["INSERT", "DELETE", "UPDATE"],
    }
    assert triggers[2]["deferred"] is True


@pytest.mark.parametrize(
    ("stage", "functions"),
    [
        # Its row triggers for that event; not the one that waits for COMMIT, not the UPDATE-only one.
        ("INSERT ad_experiment_units #aaaaaa", ["prevent_ad_experiment_unit_mutation"]),
        ("UPDATE ad_experiment_units #bbbbbb", ["prevent_ad_experiment_unit_mutation", "touch_updated_at"]),
        ("UPDATE promotion_audience_exclusion_members #cccccc",
         ["enforce_promotion_audience_exclusion_member_lifecycle"]),
        # A statement that calls a function runs that function.
        ("SELECT finalize_uplift_assignment_execution() #dddddd", ["finalize_uplift_assignment_execution"]),
        # Reading a table fires no trigger.
        ("SELECT promotion_run_target_bindings #eeeeee", []),
        ("INSERT user_segment_assignments #ffffff", []),
    ],
)
def test_the_functions_a_statement_runs_are_its_row_triggers_or_the_function_it_calls(stage, functions):
    assert analysis.statement_functions(stage, diagnosis.parse_triggers(TRIGGERS)) == functions


def test_commit_runs_the_triggers_that_wait_for_it():
    assert analysis.statement_functions("COMMIT", diagnosis.parse_triggers(TRIGGERS)) == ["check_units_complete"]


def test_a_stage_that_is_not_a_statement_runs_no_schema_function():
    assert analysis.statement_functions("allocate_experiment_units", diagnosis.parse_triggers(TRIGGERS)) == []


def test_the_schema_share_of_a_stage_is_its_functions_time_over_the_stages_time():
    share = analysis.schema_function_share(
        "UPDATE promotion_audience_exclusion_members #cccccc",
        stage_seconds=40.0,
        functions=diagnosis.parse_function_stats(STATS),
        triggers=diagnosis.parse_triggers(TRIGGERS),
    )

    assert share == {
        "stage": "UPDATE promotion_audience_exclusion_members #cccccc",
        "stageSeconds": 40.0,
        "functions": ["enforce_promotion_audience_exclusion_member_lifecycle"],
        "functionSeconds": pytest.approx(31.2506),
        "share": pytest.approx(31.2506 / 40.0),
    }


def test_a_function_that_was_never_called_adds_no_time():
    share = analysis.schema_function_share(
        "UPDATE ad_experiment_units #bbbbbb",
        stage_seconds=9.0,
        functions=diagnosis.parse_function_stats(STATS),
        triggers=diagnosis.parse_triggers(TRIGGERS),
    )

    # touch_updated_at has no statistics row: it was not called during the batch.
    assert share["functionSeconds"] == pytest.approx(0.9)
    assert share["share"] == pytest.approx(0.1)


def test_a_stage_that_took_no_time_has_no_share():
    share = analysis.schema_function_share(
        "INSERT user_segment_assignments #ffffff", stage_seconds=0.0, functions=[], triggers=[],
    )

    assert share["share"] is None


def test_the_diagnosis_lists_the_stages_of_the_batch_it_watched():
    profiles = [
        {
            "path": "/decision/v1/promotions/demo_promotion/runs",
            "seconds": 40.0,
            "stages": {
                "UPDATE promotion_audience_exclusion_members #cccccc": {
                    "kind": "sql", "calls": 1, "rows": 10, "exclusiveSeconds": 30.0, "cpuSeconds": 0.1,
                },
            },
        },
        {"path": "/health", "seconds": 0.01, "stages": {}},
    ]

    stages = diagnosis.batch_stages(profiles)

    assert [(item["request"], item["name"], item["seconds"]) for item in stages] == [
        ("run_create", "UPDATE promotion_audience_exclusion_members #cccccc", pytest.approx(30.0)),
        ("run_create", "outside the service call", pytest.approx(10.0)),
    ]
