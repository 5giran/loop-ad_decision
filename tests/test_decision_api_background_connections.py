"""Reading PostgreSQL's connection log for the background-connection diagnosis."""
from __future__ import annotations

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import diagnose_background_connections as diagnosis  # noqa: E402

POOL = "loopad-decision-pool"
LOG = """\
postgres-1  | 2026-12-23 12:00:00.000 UTC [50] LOG:  connection received: host=172.18.0.5 port=40000
postgres-1  | 2026-12-23 12:00:00.010 UTC [50] LOG:  connection authorized: user=loopad database=loopad application_name=loopad-decision-pool
postgres-1  | 2026-12-23 12:00:30.000 UTC [60] LOG:  connection received: host=172.18.0.5 port=40010
postgres-1  | 2026-12-23 12:00:30.004 UTC [61] LOG:  connection received: host=172.18.0.5 port=40011
postgres-1  | 2026-12-23 12:00:30.005 UTC [60] LOG:  connection authenticated: identity="loopad" method=scram-sha-256 (/var/lib/postgresql/data/pg_hba.conf:128)
postgres-1  | 2026-12-23 12:00:30.006 UTC [60] LOG:  connection authorized: user=loopad database=loopad
postgres-1  | 2026-12-23 12:00:30.008 UTC [61] LOG:  connection authorized: user=loopad database=loopad
postgres-1  | 2026-12-23 12:00:30.009 UTC [60] LOG:  statement: BEGIN
postgres-1  | 2026-12-23 12:00:30.010 UTC [60] LOG:  statement: UPDATE content_generation_jobs SET lease_owner = $1
postgres-1  | 	WHERE job_id = (SELECT job_id FROM content_generation_jobs LIMIT 1)
postgres-1  | 2026-12-23 12:00:30.011 UTC [61] LOG:  execute <unnamed>: 
postgres-1  | 	        SELECT job_id
postgres-1  | 	        FROM content_generation_jobs WHERE lease_expires_at < now()
postgres-1  | 2026-12-23 12:00:30.012 UTC [61] DETAIL:  parameters: $1 = 'worker'
postgres-1  | 2026-12-23 12:00:30.020 UTC [60] LOG:  disconnection: session time: 0:00:00.020 user=loopad database=loopad host=172.18.0.5 port=40010
postgres-1  | 2026-12-23 12:00:30.030 UTC [61] LOG:  disconnection: session time: 0:00:00.026 user=loopad database=loopad host=172.18.0.5 port=40011
postgres-1  | 2026-12-23 12:00:40.000 UTC [60] LOG:  connection received: host=[local]
postgres-1  | 2026-12-23 12:00:40.001 UTC [60] LOG:  connection authorized: user=loopad database=loopad application_name=psql
postgres-1  | 2026-12-23 12:00:40.002 UTC [60] LOG:  statement: SELECT 1
postgres-1  | 2026-12-23 12:00:40.003 UTC [60] LOG:  disconnection: session time: 0:00:00.003 user=loopad database=loopad host=[local]
postgres-1  | 2026-12-23 12:00:41.000 UTC [1] LOG:  checkpoint starting: time
"""


def test_sessions_are_read_with_who_opened_them_and_for_how_long():
    sessions = diagnosis.parse_sessions(LOG)

    assert [(item["pid"], item["host"], item["application"]) for item in sessions] == [
        (50, "172.18.0.5", POOL),
        (60, "172.18.0.5", None),
        (61, "172.18.0.5", None),
        (60, "[local]", "psql"),
    ]
    worker = sessions[1]
    assert worker["closed"] - worker["opened"] == pytest.approx(0.020)
    # The pool's session was still open when the log ended.
    assert sessions[0]["closed"] is None


def test_a_session_is_described_by_its_first_statement_that_is_not_transaction_control():
    sessions = diagnosis.parse_sessions(LOG)

    # A statement written over several lines is read as one, whether or not it starts on the first.
    assert sessions[1]["statement"] == (
        "UPDATE content_generation_jobs SET lease_owner = $1 "
        "WHERE job_id = (SELECT job_id FROM content_generation_jobs LIMIT 1)"
    )
    assert sessions[2]["statement"] == "SELECT job_id FROM content_generation_jobs WHERE lease_expires_at < now()"
    assert sessions[0]["statement"] is None


def test_a_long_statement_is_cut_short():
    log = (
        "postgres-1  | 2026-12-23 12:00:30.000 UTC [60] LOG:  connection received: host=172.18.0.5 port=40010\n"
        "postgres-1  | 2026-12-23 12:00:30.010 UTC [60] LOG:  statement: SELECT " + "column_name, " * 40 + "1\n"
    )

    (session,) = diagnosis.parse_sessions(log)

    assert len(session["statement"]) == diagnosis.STATEMENT_LIMIT
    assert session["statement"].endswith("...")


def test_a_reused_process_id_is_a_new_session():
    sessions = diagnosis.parse_sessions(LOG)

    assert [item["statement"].split()[0] for item in sessions if item["pid"] == 60] == ["UPDATE", "SELECT"]


def test_background_sessions_are_those_of_the_api_that_the_pool_did_not_open():
    background = diagnosis.background_sessions(diagnosis.parse_sessions(LOG), pool_name=POOL)

    # Not the pool's own session, and not the psql session opened inside the database container.
    assert [item["pid"] for item in background] == [60, 61]


def test_the_most_sessions_open_at_once_counts_overlapping_ones():
    sessions = diagnosis.background_sessions(diagnosis.parse_sessions(LOG), pool_name=POOL)

    assert diagnosis.most_at_once(sessions) == 2
    assert diagnosis.most_at_once(sessions[:1]) == 1
    assert diagnosis.most_at_once([]) == 0


def test_sessions_that_follow_each_other_do_not_overlap():
    def session(opened: float, closed: float | None) -> dict:
        return {"opened": opened, "closed": closed}

    assert diagnosis.most_at_once([session(0.0, 1.0), session(1.0, 2.0), session(2.5, None), session(3.0, 4.0)]) == 2


def test_the_report_groups_background_sessions_that_were_opened_together():
    report = diagnosis.render(diagnosis.parse_sessions(LOG), pool_name=POOL, watched_seconds=100)

    assert "pool sessions opened: 1" in report
    assert "background sessions opened: 2" in report
    assert "most background sessions open at once: 2" in report
    lines = report.splitlines()
    table = lines[lines.index("opened_at_s\tsession_ms\tapplication\tfirst_statement") + 1:]
    assert table == [
        "0.000\t20\t-\tUPDATE content_generation_jobs SET lease_owner = $1 "
        "WHERE job_id = (SELECT job_id FROM content_generation_jobs LIMIT 1)",
        "0.004\t26\t-\tSELECT job_id FROM content_generation_jobs WHERE lease_expires_at < now()",
    ]
