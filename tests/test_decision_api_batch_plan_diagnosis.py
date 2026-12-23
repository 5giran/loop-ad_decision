"""Reading the plans auto_explain logged during the batch plan diagnosis."""
from __future__ import annotations

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import diagnose_batch_plans as diagnosis  # noqa: E402
import stage_timers  # noqa: E402

# What `docker compose logs --no-log-prefix postgres` gives with auto_explain
# on: one header line for each plan, then lines that start with a tab.
LOG = (
    "2026-12-23 21:02:40.100 UTC [61] LOG:  duration: 5100.250 ms  plan:\n"
    "\tQuery Text: INSERT INTO segment_audience_members SELECT 1\n"
    "\tInsert on segment_audience_members  (cost=0.00..0.01 rows=0 width=0) (actual rows=0 loops=1)\n"
    "2026-12-23 21:02:44.000 UTC [1] LOG:  checkpoint starting: wal\n"
    "2026-12-23 21:03:20.281 UTC [137] LOG:  duration: 711.809 ms  plan:\n"
    "\tQuery Text: \n"
    "\t            UPDATE promotion_audience_exclusion_members\n"
    "\t            SET state = 'consumed', revision = $1\n"
    "\t            WHERE project_id = $2 AND state = 'reserved'\n"
    "\t            \n"
    "\tUpdate on promotion_audience_exclusion_members  (cost=0.29..8.32 rows=0 width=0) (actual rows=0 loops=1)\n"
    "\t  Buffers: shared hit=676439 dirtied=1957 written=1956\n"
    "\t  ->  Index Scan using idx_plan_segment on promotion_audience_exclusion_members"
    "  (cost=0.29..8.32 rows=1 width=148) (actual rows=33334 loops=1)\n"
    "\t        Index Cond: ((state)::text = 'reserved'::text)\n"
    "2026-12-23 21:03:20.300 UTC [137] LOG:  statement: COMMIT\n"
    "2026-12-23 21:03:56.042 UTC [137] LOG:  duration: 35031.364 ms  plan:\n"
    "\tQuery Text: SELECT count(*) FROM segment_audience_members WHERE snapshot_id = $1\n"
    "\tQuery Parameters: $1 = 'snapshot (cost=1.00..2.00 rows=1 width=1)'\n"
    "\tAggregate  (cost=434.85..434.86 rows=1 width=8) (actual rows=1 loops=1)\n"
    "\t  ->  Seq Scan on segment_audience_members  (cost=0.00..5262.00 rows=33333 width=28) (actual rows=33334 loops=1)\n"
)


def test_every_logged_plan_is_read_with_its_time_statement_and_plan():
    plans = diagnosis.parse_plans(LOG)

    assert [(plan["loggedAt"], plan["pid"]) for plan in plans] == [
        ("2026-12-23 21:02:40.100", 61),
        ("2026-12-23 21:03:20.281", 137),
        ("2026-12-23 21:03:56.042", 137),
    ]
    assert [plan["durationSeconds"] for plan in plans] == [
        pytest.approx(5.10025), pytest.approx(0.711809), pytest.approx(35.031364),
    ]


def test_a_statement_keeps_its_lines_without_the_indentation_it_was_sent_with():
    update = diagnosis.parse_plans(LOG)[1]

    assert update["statement"] == (
        "UPDATE promotion_audience_exclusion_members\n"
        "SET state = 'consumed', revision = $1\n"
        "WHERE project_id = $2 AND state = 'reserved'"
    )


def test_a_plan_keeps_its_own_indentation_and_stops_at_the_next_log_line():
    update = diagnosis.parse_plans(LOG)[1]

    assert update["plan"].splitlines() == [
        "Update on promotion_audience_exclusion_members  (cost=0.29..8.32 rows=0 width=0) (actual rows=0 loops=1)",
        "  Buffers: shared hit=676439 dirtied=1957 written=1956",
        "  ->  Index Scan using idx_plan_segment on promotion_audience_exclusion_members"
        "  (cost=0.29..8.32 rows=1 width=148) (actual rows=33334 loops=1)",
        "        Index Cond: ((state)::text = 'reserved'::text)",
    ]


def test_logged_parameters_are_left_out_of_both_the_statement_and_the_plan():
    # A parameter value can be anything, including text that looks like a plan line.
    count = diagnosis.parse_plans(LOG)[2]

    assert count["statement"] == "SELECT count(*) FROM segment_audience_members WHERE snapshot_id = $1"
    assert count["plan"].splitlines()[0].startswith("Aggregate  (cost=434.85..434.86")
    assert "Query Parameters" not in count["plan"]


def test_only_plans_logged_from_the_start_of_the_batch_are_kept():
    # The seed runs with auto_explain on too; its statements are not the batch's.
    plans = diagnosis.since(diagnosis.parse_plans(LOG), "2026-12-23 21:03:00.000")

    assert [plan["pid"] for plan in plans] == [137, 137]


def test_a_plan_is_named_like_the_stage_the_timers_report_for_its_statement():
    # The API sends placeholders as %s; the server logs them as $1, $2, ...
    sent = """
        UPDATE promotion_audience_exclusion_members
        SET state = 'consumed', revision = %s
        WHERE project_id = %s AND state = 'reserved'
    """
    update = diagnosis.parse_plans(LOG)[1]

    assert diagnosis.stage_name(update["statement"]) == stage_timers.statement_key(sent)
    assert diagnosis.stage_name(update["statement"]).startswith("UPDATE promotion_audience_exclusion_members #")


def test_the_report_lists_each_plan_under_its_stage_name_and_time():
    plans = diagnosis.since(diagnosis.parse_plans(LOG), "2026-12-23 21:03:00.000")

    report = diagnosis.render(plans, title="ref abc123, 100000 users")

    lines = report.splitlines()
    assert lines[0] == "# ref abc123, 100000 users"
    update_name = diagnosis.stage_name(plans[0]["statement"])
    assert f"== 1. {update_name} | 0.712 s | logged 2026-12-23 21:03:20.281 UTC" in lines
    count_name = diagnosis.stage_name(plans[1]["statement"])
    assert f"== 2. {count_name} | 35.031 s | logged 2026-12-23 21:03:56.042 UTC" in lines
    assert "  ->  Seq Scan on segment_audience_members  (cost=0.00..5262.00 rows=33333 width=28)" \
        " (actual rows=33334 loops=1)" in lines


def test_the_report_prints_a_repeated_statement_once():
    twice = diagnosis.parse_plans(LOG)[1:2] * 2

    report = diagnosis.render(twice, title="t")

    assert report.count("SET state = 'consumed', revision = $1") == 1
    assert "(statement as in 1)" in report
    assert report.count("Update on promotion_audience_exclusion_members  (cost=") == 2


def test_the_settings_log_plans_with_row_counts_and_without_per_node_clocks():
    settings = dict(diagnosis.AUTO_EXPLAIN_SETTINGS)

    assert settings["auto_explain.log_analyze"] == "on"
    # Reading the clock twice per row of every plan node would slow the batch further.
    assert settings["auto_explain.log_timing"] == "off"
    # The insert statements carry a thousand user ids each as parameters.
    assert settings["auto_explain.log_parameter_max_length"] == "0"
    assert settings["auto_explain.log_nested_statements"] == "on"
