"""The parts of the connection-pool experiment runner that decide something."""
from __future__ import annotations

import argparse

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import run_connection_pool as runner  # noqa: E402


def test_a_variant_is_a_name_a_git_ref_and_optionally_a_pool_size():
    assert runner.parse_variant("baseline=main") == runner.Variant("baseline", "main", None)
    assert runner.parse_variant("pool-10=HEAD,pool=10") == runner.Variant("pool-10", "HEAD", 10)
    assert runner.parse_variant("lazy-no-pool=HEAD,pool=0") == runner.Variant("lazy-no-pool", "HEAD", 0)


@pytest.mark.parametrize("value", ["baseline", "=main", "baseline=", "pool=HEAD,size=5", "pool=HEAD,pool=many", "pool=HEAD,pool=-1"])
def test_a_malformed_variant_is_rejected(value: str):
    with pytest.raises(argparse.ArgumentTypeError):
        runner.parse_variant(value)


def test_each_repetition_starts_with_a_different_variant():
    # So that drift over a long session does not always fall on the same variant.
    variants = ["a", "b", "c"]

    assert runner.order_for(variants, repetition=1) == ["a", "b", "c"]
    assert runner.order_for(variants, repetition=2) == ["b", "c", "a"]
    assert runner.order_for(variants, repetition=3) == ["c", "a", "b"]
    assert runner.order_for(variants, repetition=4) == ["a", "b", "c"]


def test_cells_run_one_endpoint_at_a_time_from_the_lightest_load_up():
    assert runner.cells(("run_create", "evaluate"), (50, 10)) == [
        ("run_create", 10), ("run_create", 50), ("evaluate", 10), ("evaluate", 50),
    ]


def test_idle_pool_connections_do_not_count_as_work_in_progress():
    assert runner.busy_sessions({"idle/Client": 10}) == {}
    assert runner.busy_sessions({}) == {}


def test_a_session_inside_a_transaction_or_running_a_query_is_work_in_progress():
    sessions = {"idle/Client": 9, "idle in transaction/Client": 1, "active/Lock": 2, "active/-": 1}

    assert runner.busy_sessions(sessions) == {
        "idle in transaction/Client": 1, "active/Lock": 2, "active/-": 1,
    }
