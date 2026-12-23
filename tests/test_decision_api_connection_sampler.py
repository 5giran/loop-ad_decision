"""The query the connection sampler repeats, and that the analysis can read what it prints."""
from __future__ import annotations

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import perf_stack  # noqa: E402
from app.db import DECISION_POSTGRES_POOL_APPLICATION_NAME  # noqa: E402


def test_the_sampler_counts_connections_busy_ones_and_lock_waits():
    query = perf_stack.connection_sample_query(interval_seconds=0.1)

    selected = query.split(" FROM pg_stat_activity ")[0]
    assert selected.count("count(*)") == 3
    assert "application_name NOT IN ('psql', 'perf-connection-sampler')" in query
    assert query.endswith("\\watch 0.1\n")


def test_the_sampler_can_count_the_pools_own_sessions_as_a_fifth_value():
    query = perf_stack.connection_sample_query(interval_seconds=0.1, pool_sessions=True)

    selected = query.split(" FROM pg_stat_activity ")[0]
    assert selected.count("count(*)") == 4
    assert selected.endswith("count(*) FILTER (WHERE application_name = 'loopad-decision-pool')")


def test_the_harness_looks_for_the_name_the_api_gives_its_pool_sessions():
    # The harness cannot import the application, so the name is written twice.
    assert perf_stack.POOL_SESSION_NAME == DECISION_POSTGRES_POOL_APPLICATION_NAME
