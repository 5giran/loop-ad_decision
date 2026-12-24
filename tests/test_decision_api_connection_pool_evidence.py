"""The committed connection-pool evidence must be recomputable from its own table.

validate_evidence.py recomputes every flag, aggregate and decision of
connection-pool-v1 from runs.csv with its own copy of the rules. These tests
write evidence from synthetic runs and then tamper with it.
"""
from __future__ import annotations

import copy
import csv
import functools
import hashlib
import json
from pathlib import Path

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)

import analyze_connection_pool as pool  # noqa: E402
import evidence  # noqa: E402
import latency  # noqa: E402
import validate_evidence  # noqa: E402

EXPERIMENT = "connection-pool-v1"
START = 1_800_000_000.0
# Successful responses per second of each variant in the synthetic set.
SPEED = {
    "baseline": 50, "eager-pool-10": 4, "lazy-no-pool": 52, "pool-5": 70, "pool-10": 71, "pool-20": 60,
}
POOL_SIZE = {"baseline": None, "eager-pool-10": 10, "lazy-no-pool": 0, "pool-5": 5, "pool-10": 10, "pool-20": 20}


def _metrics(**arguments) -> dict:
    # The same few cells are built for every tree; each caller gets its own copy.
    return copy.deepcopy(_cached_metrics(**arguments))


@functools.cache
def _cached_metrics(*, vus: int, pool_size: int | None, per_second: int, failed: int = 0, peak: int | None = None,
                    health_max: float = 12.0) -> dict:
    ok = per_second * 30
    load = [
        pool.LoadRequest(
            status=200, sent_at=START + index * 29.0 / ok, latency_ms=20.0 + index % 11, error_code=None,
            target=str(index % vus + 1),
        )
        for index in range(ok)
    ] + [
        pool.LoadRequest(status=500, sent_at=START + 1.0, latency_ms=5.0, error_code=1500, target="1")
        for _ in range(failed)
    ]
    health = [
        latency.Request(name="health", status=200, sent_at=START + tick / 10, latency_ms=2.0) for tick in range(299)
    ] + [latency.Request(name="health", status=200, sent_at=START + 29.9, latency_ms=health_max)]
    if peak is None:
        peak = pool_size if pool_size else min(vus, 99)
    return pool.analyze_cell(
        {"endpoint": "run_create", "vus": vus},
        pool_size=pool_size,
        duration_seconds=30,
        points=pool.CellPoints(load=load, health=health, dropped_health=0),
        samples=[(START, peak, min(peak, 40), 0, peak if pool_size else 0)],
        log={"http500": failed, "http503": 0, "connectionLimitErrors": failed},
    )


def _run(variant: str, repetition: int, *, cells: dict[str, dict] | None = None, skip: tuple[str, ...] = ()) -> dict:
    """One synthetic run of every cell. `cells` overrides the metrics arguments of single cells."""
    pool_size = POOL_SIZE[variant]
    items = []
    for endpoint in pool.ENDPOINTS:
        for vus in pool.LEVELS:
            key = pool.cell_key(endpoint, vus)
            if key in skip:
                continue
            arguments = {"per_second": SPEED[variant] + repetition}
            if variant == "baseline" and vus == 200:
                arguments |= {"failed": 100, "health_max": 7000.0}
            if variant == "eager-pool-10":
                arguments |= {"failed": 50}
            arguments |= (cells or {}).get(key, {})
            items.append(
                {
                    "cell": {"endpoint": endpoint, "vus": vus, "name": f"{endpoint}-c{vus:03d}"},
                    "metrics": _metrics(vus=vus, pool_size=pool_size, **arguments),
                    "reasons": [],
                }
            )
    record = {
        "variant": variant,
        "commit": hashlib.sha1(variant.encode()).hexdigest(),
        "poolSize": pool_size,
        "repetition": repetition,
        "usersPerPromotion": 300,
        "k6Env": {"DURATION_SECONDS": "30", "REQUEST_TIMEOUT_SECONDS": "60", "HEALTH_RATE": "10"},
        "stackStarts": [{"seedSeconds": 20.0, "prepareSeconds": 19.0, "maxConnections": 100}],
    }
    return {"name": f"{variant}-{repetition:02d}", "record": record, "cells": items, "reasons": []}


def _runs(**replace: dict) -> list[dict]:
    runs = {
        f"{variant}-{repetition:02d}": _run(variant, repetition)
        for variant in pool.VARIANTS
        for repetition in range(1, 6)
    }
    return list((runs | replace).values())


def _write_tree(tmp_path: Path, runs: list[dict]) -> Path:
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = pool.write_evidence(
        experiment,
        runs,
        invalid=[],
        environment={"hostMachine": "test"},
        recorded_at="2026-12-23",
        harness_commit=None,
        code=[],
        sources=[],
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-23")
    return root


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return _write_tree(tmp_path, _runs())


def _summary(root: Path) -> dict:
    return json.loads((root / "experiments" / EXPERIMENT / "summary.json").read_text())


def _edit_summary(root: Path, change) -> None:
    path = root / "experiments" / EXPERIMENT / "summary.json"
    summary = json.loads(path.read_text())
    change(summary)
    path.write_text(json.dumps(summary, indent=2) + "\n")


def _edit_rows(root: Path, change) -> None:
    """Change the table and re-record its hash, as a careless edit would."""
    path = root / "experiments" / EXPERIMENT / "runs.csv"
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    columns = list(rows[0])
    rows = change(rows) or rows
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def rehash(summary: dict) -> None:
        summary["derivedEvidence"][0]["sha256"] = digest

    _edit_summary(root, rehash)


def _row(rows: list[dict], run: str, endpoint: str = "run_create", vus: int = 10) -> dict:
    return next(row for row in rows if row["run"] == run and row["endpoint"] == endpoint and row["vus"] == str(vus))


def _rejected(root: Path, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_evidence.validate(evidence_root=root)


# --- what the analysis writes ------------------------------------------------


def test_evidence_written_by_the_analysis_validates(tree: Path):
    assert validate_evidence.validate(evidence_root=tree) == [f"validated {EXPERIMENT} (passed)"]


def test_the_summary_states_the_decision(tree: Path):
    summary = _summary(tree)

    assert summary["status"] == "passed"
    assert summary["decision"] == {
        "status": "passed",
        "baselineMeetsCriteria": False,
        "poolSizeChosen": 5,
        "cellsWherePoolIsClearlyFaster": 8,
        "poolAdopted": True,
        "selectedVariant": "pool-5",
        "selectedMeetsCriteria": True,
        "cellsComparedWithBaseline": [key for key in pool.CELL_KEYS if not key.endswith("/200")],
        "selectedNotSlowerThanBaseline": True,
    }
    assert sorted(summary["variants"]) == sorted(pool.VARIANTS)
    assert summary["variants"]["pool-5"]["poolSize"] == 5
    assert summary["variants"]["baseline"]["cells"]["evaluate/200"]["passedRuns"] == 0
    assert summary["variants"]["baseline"]["cells"]["evaluate/200"]["connectionLimitErrors"] == 500


def test_the_table_has_one_row_per_cell_of_each_run(tree: Path):
    with (tree / "experiments" / EXPERIMENT / "runs.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 6 * 5 * 8
    first = rows[0]
    assert (first["run"], first["variant"], first["pool_size"], first["endpoint"], first["vus"]) == (
        "baseline-01", "baseline", "", "run_create", "10",
    )
    assert _row(rows, "lazy-no-pool-01")["pool_size"] == "0"
    assert _row(rows, "lazy-no-pool-01")["connections_within_pool"] == ""
    assert _row(rows, "pool-10-03")["connections_within_pool"] == "True"


def test_a_set_short_of_five_runs_is_recorded_as_incomplete(tmp_path: Path):
    runs = [run for run in _runs() if run["name"] != "pool-20-05"]

    root = _write_tree(tmp_path, runs)

    assert _summary(root)["status"] == "incomplete"
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (incomplete)"]


def test_a_restarted_stack_is_listed_in_the_summary(tmp_path: Path):
    restarted = _run("eager-pool-10", 2)
    restarted["record"]["stackStarts"].append({"seedSeconds": 21.0, "before": "evaluate-c010", "reason": {}})

    root = _write_tree(tmp_path, _runs(**{"eager-pool-10-02": restarted}))

    assert _summary(root)["stackRestarts"] == [{"run": "eager-pool-10-02", "before": "evaluate-c010"}]


# --- per-row flags -----------------------------------------------------------


def test_a_row_marked_all_answered_despite_failed_responses_is_rejected(tree: Path):
    def change(rows):
        _row(rows, "baseline-01", vus=200)["all_answered_200"] = "True"

    _edit_rows(tree, change)

    _rejected(tree, "baseline-01 run_create/200.all_answered_200")


def test_responses_that_do_not_add_up_to_the_requests_are_rejected(tree: Path):
    def change(rows):
        _row(rows, "pool-5-01")["status_200"] = "1"

    _edit_rows(tree, change)

    _rejected(tree, "pool-5-01 run_create/10.requests")


def test_a_row_marked_within_the_pool_despite_more_connections_is_rejected(tree: Path):
    def change(rows):
        _row(rows, "pool-5-01")["peak_pool_connections"] = "6"
        _row(rows, "pool-5-01")["peak_connections"] = "6"

    _edit_rows(tree, change)

    _rejected(tree, "pool-5-01 run_create/10.connections_within_pool")


def test_a_connection_bound_on_a_variant_without_a_pool_is_rejected(tree: Path):
    def change(rows):
        _row(rows, "lazy-no-pool-01")["connections_within_pool"] = "True"

    _edit_rows(tree, change)

    _rejected(tree, "lazy-no-pool-01 run_create/10.connections_within_pool")


def test_a_row_marked_healthy_despite_a_slow_health_check_is_rejected(tree: Path):
    def change(rows):
        _row(rows, "baseline-01", vus=200)["health_within_timeout"] = "True"

    _edit_rows(tree, change)

    _rejected(tree, "baseline-01 run_create/200.health_within_timeout")


def test_a_row_marked_passed_while_a_criterion_is_false_is_rejected(tree: Path):
    def change(rows):
        _row(rows, "baseline-01", vus=200)["passed"] = "True"

    _edit_rows(tree, change)

    _rejected(tree, "baseline-01 run_create/200.passed")


def test_a_throughput_above_what_the_successful_responses_allow_is_rejected(tree: Path):
    def change(rows):
        row = _row(rows, "pool-5-01")
        row["throughput_per_second"] = str(int(row["status_200"]) / 30 + 1)

    _edit_rows(tree, change)

    _rejected(tree, "pool-5-01 run_create/10.throughput_per_second")


def test_an_error_rate_the_responses_do_not_support_is_rejected(tree: Path):
    def change(rows):
        _row(rows, "baseline-01", vus=200)["error_rate_percent"] = "0.0"

    _edit_rows(tree, change)

    _rejected(tree, "baseline-01 run_create/200.error_rate_percent")


def test_a_pool_size_that_is_not_the_variants_is_rejected(tree: Path):
    def change(rows):
        for row in rows:
            if row["variant"] == "pool-5":
                row["pool_size"] = "20"

    _edit_rows(tree, change)

    _rejected(tree, "pool-5-01 run_create/10.pool_size")


def test_a_run_with_a_missing_cell_is_rejected(tree: Path):
    def change(rows):
        return [row for row in rows if not (row["run"] == "pool-10-02" and row["vus"] == "100")]

    _edit_rows(tree, change)

    _rejected(tree, "pool-10-02 does not have every cell exactly once")


# --- aggregates --------------------------------------------------------------


def test_a_cell_pass_count_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary):
        summary["variants"]["baseline"]["cells"]["run_create/200"]["passedRuns"] = 5

    _edit_summary(tree, change)

    _rejected(tree, "baseline run_create/200.passedRuns")


def test_a_median_throughput_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary):
        summary["variants"]["pool-5"]["cells"]["evaluate/50"]["throughputPerSecond"]["median"] += 5

    _edit_summary(tree, change)

    _rejected(tree, "pool-5 evaluate/50.throughputPerSecond.median")


@pytest.mark.parametrize(
    "aggregate",
    ["latencyP50Ms", "latencyP95Ms", "latencyP99Ms", "errorRatePercent", "peakConnections", "peakPoolConnections",
     "peakOtherConnections", "healthP99Ms", "healthMaxMs"],
)
def test_any_other_aggregate_the_runs_do_not_support_is_rejected(tree: Path, aggregate: str):
    def change(summary):
        summary["variants"]["baseline"]["cells"]["evaluate/200"][aggregate]["max"] += 1

    _edit_summary(tree, change)

    _rejected(tree, f"baseline evaluate/200.{aggregate}.max")


def test_a_response_total_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary):
        summary["variants"]["baseline"]["cells"]["evaluate/200"]["responses"]["500"] = 0

    _edit_summary(tree, change)

    _rejected(tree, "baseline evaluate/200.responses")


def test_a_refused_connection_count_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary):
        summary["variants"]["baseline"]["cells"]["evaluate/200"]["connectionLimitErrors"] = 0

    _edit_summary(tree, change)

    _rejected(tree, "baseline evaluate/200.connectionLimitErrors")


def test_a_summary_that_leaves_out_a_measured_variant_is_rejected(tree: Path):
    def change(summary):
        del summary["variants"]["eager-pool-10"]

    _edit_summary(tree, change)

    _rejected(tree, "variants")


def test_a_summary_that_leaves_out_a_measured_cell_is_rejected(tree: Path):
    def change(summary):
        del summary["variants"]["pool-20"]["cells"]["evaluate/200"]

    _edit_summary(tree, change)

    _rejected(tree, "pool-20.cells")


def test_a_latency_claimed_for_a_cell_without_successful_responses_is_rejected(tmp_path: Path):
    dead = {key: {"per_second": 0, "failed": 40} for key in pool.CELL_KEYS}
    runs = _runs(**{f"eager-pool-10-{n:02d}": _run("eager-pool-10", n, cells=dead) for n in range(1, 6)})
    root = _write_tree(tmp_path, runs)
    assert _summary(root)["variants"]["eager-pool-10"]["cells"]["evaluate/10"]["latencyP50Ms"] is None
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]

    def change(summary):
        summary["variants"]["eager-pool-10"]["cells"]["evaluate/10"]["latencyP50Ms"] = {
            "median": 1.0, "min": 1.0, "max": 1.0,
        }

    _edit_summary(root, change)

    _rejected(root, "eager-pool-10 evaluate/10.latencyP50Ms")


# --- the decision ------------------------------------------------------------


def test_a_status_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary):
        summary["status"] = summary["decision"]["status"] = "no_issue_found"

    _edit_summary(tree, change)
    index = tree / "experiment-index.json"
    index.write_text(index.read_text().replace('"passed"', '"no_issue_found"'))

    _rejected(tree, "decision")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("poolSizeChosen", 20),
        ("poolAdopted", False),
        ("selectedVariant", "lazy-no-pool"),
        ("baselineMeetsCriteria", True),
        ("selectedMeetsCriteria", False),
        ("selectedNotSlowerThanBaseline", False),
        ("cellsWherePoolIsClearlyFaster", 3),
        ("cellsComparedWithBaseline", []),
    ],
)
def test_a_decision_the_runs_do_not_support_is_rejected(tree: Path, field: str, value):
    def change(summary):
        summary["decision"][field] = value

    _edit_summary(tree, change)

    _rejected(tree, "decision")


def test_a_status_that_is_not_the_decisions_is_rejected(tree: Path):
    def change(summary):
        summary["status"] = "fix_incomplete"

    _edit_summary(tree, change)
    index = tree / "experiment-index.json"
    index.write_text(index.read_text().replace('"passed"', '"fix_incomplete"'))

    _rejected(tree, "status")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("healthTimeoutMs", 60000), ("connectionsBeyondPoolAllowed", 1), ("requiredRunsPerCell", 1),
        ("closeEnoughRatio", 0.5), ("clearlyFasterRatio", 1.0), ("durationSeconds", 5),
    ],
)
def test_changed_criteria_are_rejected(tree: Path, key: str, value):
    def change(summary):
        summary["criteria"][key] = value

    _edit_summary(tree, change)

    _rejected(tree, "criteria differ from the pre-registered values")


# --- the validator decides for itself ----------------------------------------


def test_the_validator_recomputes_a_pool_that_is_too_slow_to_be_chosen(tmp_path: Path):
    # pool-5 is more than 5 % behind the fastest pool in one cell: 10 is chosen.
    slow = {"evaluate/100": {"per_second": 40}}
    runs = _runs(**{f"pool-5-{n:02d}": _run("pool-5", n, cells=slow) for n in range(1, 6)})

    root = _write_tree(tmp_path, runs)

    assert _summary(root)["decision"]["poolSizeChosen"] == 10
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def _pools_at(speed) -> dict[str, dict]:
    """Every pool variant replaced; speed(key, repetition) gives its responses per second."""
    return {
        f"{name}-{n:02d}": _run(name, n, cells={key: {"per_second": speed(key, n)} for key in pool.CELL_KEYS})
        for name in pool.POOL_VARIANTS
        for n in range(1, 6)
    }


def test_the_validator_recomputes_a_pool_that_is_not_worth_adopting(tmp_path: Path):
    # Every pool is exactly as fast as one connection per request: never
    # slower, but not clearly faster in any cell.
    root = _write_tree(tmp_path, _runs(**_pools_at(lambda key, n: SPEED["lazy-no-pool"] + n)))

    decision = _summary(root)["decision"]
    assert decision["cellsWherePoolIsClearlyFaster"] == 0
    assert (decision["poolAdopted"], decision["selectedVariant"]) == (False, "lazy-no-pool")
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def test_the_validator_recomputes_a_pool_that_is_slower_in_one_cell(tmp_path: Path):
    # Clearly faster in seven cells, 20 % slower in the eighth: not adopted.
    def speed(key: str, n: int) -> int:
        return 44 if key == "evaluate/10" else 70 + n

    root = _write_tree(tmp_path, _runs(**_pools_at(speed)))

    decision = _summary(root)["decision"]
    assert decision["cellsWherePoolIsClearlyFaster"] == 7
    assert (decision["poolAdopted"], decision["selectedVariant"]) == (False, "lazy-no-pool")
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def test_the_validator_recomputes_a_fix_that_is_slower_than_the_old_code(tmp_path: Path):
    # Nothing fails any more, but every new variant answers fewer requests than
    # the old code did in the cells where the old code answered them all.
    slow = _pools_at(lambda key, n: 40 + n) | {
        f"lazy-no-pool-{n:02d}": _run("lazy-no-pool", n, cells={key: {"per_second": 40 + n} for key in pool.CELL_KEYS})
        for n in range(1, 6)
    }

    root = _write_tree(tmp_path, _runs(**slow))

    decision = _summary(root)["decision"]
    assert (decision["selectedMeetsCriteria"], decision["selectedNotSlowerThanBaseline"]) == (True, False)
    assert _summary(root)["status"] == "fix_incomplete"
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (fix_incomplete)"]


def test_the_validator_recomputes_an_incomplete_fix(tmp_path: Path):
    failing = {"evaluate/200": {"failed": 3}}
    runs = _runs(
        **{
            f"{name}-{n:02d}": _run(name, n, cells=failing)
            for name in (*pool.POOL_VARIANTS, "lazy-no-pool")
            for n in range(1, 6)
        }
    )

    root = _write_tree(tmp_path, runs)

    assert _summary(root)["status"] == "fix_incomplete"
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (fix_incomplete)"]


def test_the_validator_recomputes_no_issue(tmp_path: Path):
    clean = {key: {"failed": 0, "health_max": 12.0} for key in pool.CELL_KEYS}
    runs = _runs(**{f"baseline-{n:02d}": _run("baseline", n, cells=clean) for n in range(1, 6)})

    root = _write_tree(tmp_path, runs)

    assert _summary(root)["status"] == "no_issue_found"
    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (no_issue_found)"]


def test_more_pool_sessions_than_connections_are_rejected(tree: Path):
    def change(rows):
        _row(rows, "pool-5-01")["peak_pool_connections"] = "5"
        _row(rows, "pool-5-01")["peak_connections"] = "4"

    _edit_rows(tree, change)

    _rejected(tree, "pool-5-01 run_create/10.peak_pool_connections")


def test_pool_sessions_claimed_for_a_variant_without_a_pool_are_rejected(tree: Path):
    def change(rows):
        _row(rows, "lazy-no-pool-01")["peak_pool_connections"] = "3"

    _edit_rows(tree, change)

    _rejected(tree, "lazy-no-pool-01 run_create/10.peak_pool_connections")


# --- an earlier measurement that was replaced --------------------------------------


def _earlier(tmp_path: Path) -> dict:
    """What the analysis of the first measurement wrote, as the amended analysis is given it."""
    directory = tmp_path / "earlier"
    directory.mkdir()
    (directory / "runs.csv").write_text("run,variant,passed\npool-5-01,pool-5,False\npool-5-02,pool-5,True\n")
    summary = {
        "status": "fix_incomplete",
        "harnessCommit": "c" * 40,
        "criteria": {"connectionsBeyondPoolAllowed": 1},
        "decision": {"status": "fix_incomplete", "poolSizeChosen": None},
    }
    (directory / "summary.json").write_text(json.dumps(summary))
    return {"directory": directory, "reason": "the connection criterion counted sessions the pool did not open"}


def _write_tree_with_earlier(tmp_path: Path) -> Path:
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = pool.write_evidence(
        experiment, _runs(), invalid=[], environment={"hostMachine": "test"}, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], superseded=_earlier(tmp_path),
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")
    return root


def test_a_replaced_measurement_is_kept_next_to_the_one_that_counts(tmp_path: Path):
    root = _write_tree_with_earlier(tmp_path)
    experiment = root / "experiments" / EXPERIMENT
    summary = _summary(root)

    assert (experiment / "superseded-runs.csv").read_text() == (tmp_path / "earlier" / "runs.csv").read_text()
    assert summary["supersededMeasurement"] == {
        "path": "superseded-runs.csv",
        "runs": 2,
        "harnessCommit": "c" * 40,
        "status": "fix_incomplete",
        "criteria": {"connectionsBeyondPoolAllowed": 1},
        "decision": {"status": "fix_incomplete", "poolSizeChosen": None},
        "reason": "the connection criterion counted sessions the pool did not open",
    }
    assert [item["path"] for item in summary["derivedEvidence"]] == ["runs.csv", "superseded-runs.csv"]
    # The verdict comes from the runs that count.
    assert summary["status"] == "passed"


def test_evidence_with_a_replaced_measurement_validates(tmp_path: Path):
    root = _write_tree_with_earlier(tmp_path)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def test_a_replaced_measurement_edited_after_the_fact_is_rejected(tmp_path: Path):
    root = _write_tree_with_earlier(tmp_path)
    path = root / "experiments" / EXPERIMENT / "superseded-runs.csv"
    path.write_text(path.read_text().replace("False", "True"))

    _rejected(root, "derived evidence changed after the summary was written: superseded-runs.csv")


def test_without_a_replaced_measurement_nothing_is_said_about_one(tree: Path):
    assert "supersededMeasurement" not in _summary(tree)
    assert not (tree / "experiments" / EXPERIMENT / "superseded-runs.csv").exists()


def test_a_diagnosis_is_kept_with_the_results_and_protected_by_its_hash(tmp_path: Path):
    captured = tmp_path / "background-connections.txt"
    captured.write_text("background sessions opened: 12\n")
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = pool.write_evidence(
        experiment, _runs(), invalid=[], environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], diagnosis=captured,
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")

    kept = experiment / "background-connections-diagnosis.txt"
    assert kept.read_text() == "background sessions opened: 12\n"
    assert [item["path"] for item in summary["derivedEvidence"]] == ["runs.csv", "background-connections-diagnosis.txt"]
    assert summary["status"] == "passed"  # the diagnosis does not enter the decision

    kept.write_text("background sessions opened: 0\n")
    _rejected(root, "derived evidence changed after the summary was written: background-connections-diagnosis.txt")


# --- the burst of experiment 2, repeated with the chosen configuration -------

BURST_COLUMNS = (
    "run,variant,commit,concurrency,repetition,requests,status_200,status_500,no_response,connection_errors,"
    "status_other,all_answered_200,same_run_id,rows_complete,alive_after_burst,passed"
)


def _burst(variant: str, repetition: int, *, answered: int, requests: int = 200) -> str:
    failed = requests - answered
    all_answered = failed == 0
    return (
        f"{variant}-c{requests:03d}-{repetition:02d},{variant},{'a' * 12 if variant == 'main' else 'b' * 12},{requests},"
        f"{repetition},{requests},{answered},{failed},0,0,0,{all_answered},True,True,True,{all_answered}"
    )


def _burst_table(tmp_path: Path) -> Path:
    path = tmp_path / "bursts.csv"
    rows = [_burst("main", 1, answered=99), _burst("main", 2, answered=101),
            _burst("pool-5", 1, answered=200), _burst("pool-5", 2, answered=200)]
    path.write_text("\n".join([BURST_COLUMNS, *rows]) + "\n")
    return path


def _write_tree_with_burst_check(tmp_path: Path) -> Path:
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = pool.write_evidence(
        experiment, _runs(), invalid=[], environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], burst_check={"table": _burst_table(tmp_path), "harnessCommit": "d" * 40},
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")
    return root


def test_a_burst_check_is_kept_with_the_results_and_counted_per_variant(tmp_path: Path):
    root = _write_tree_with_burst_check(tmp_path)
    summary = _summary(root)

    kept = root / "experiments" / EXPERIMENT / "duplicate-burst-check.csv"
    assert kept.read_text() == (tmp_path / "bursts.csv").read_text()
    assert summary["burstCheck"] == {
        "path": "duplicate-burst-check.csv",
        "harnessCommit": "d" * 40,
        "variants": {
            "main": {"commit": "a" * 12, "concurrency": [200], "bursts": 2, "passedBursts": 0,
                     "requests": 400, "non200Responses": 200},
            "pool-5": {"commit": "b" * 12, "concurrency": [200], "bursts": 2, "passedBursts": 2,
                       "requests": 400, "non200Responses": 0},
        },
    }
    assert [item["path"] for item in summary["derivedEvidence"]] == ["runs.csv", "duplicate-burst-check.csv"]
    assert summary["status"] == "passed"  # the check does not enter the decision


def test_evidence_with_a_burst_check_validates(tmp_path: Path):
    root = _write_tree_with_burst_check(tmp_path)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def test_a_burst_count_the_table_does_not_support_is_rejected(tmp_path: Path):
    root = _write_tree_with_burst_check(tmp_path)
    _edit_summary(root, lambda summary: summary["burstCheck"]["variants"]["main"].update(passedBursts=2))

    _rejected(root, "burstCheck.variants")


def test_a_burst_marked_passed_despite_failed_responses_is_rejected(tmp_path: Path):
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    table = _burst_table(tmp_path)
    # 99 of 200 answered, yet marked as all answered and passed.
    table.write_text(table.read_text().replace("200,99,101,0,0,0,False,True,True,True,False",
                                               "200,99,101,0,0,0,True,True,True,True,True"))
    summary = pool.write_evidence(
        experiment, _runs(), invalid=[], environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], burst_check={"table": table, "harnessCommit": "d" * 40},
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")

    _rejected(root, r"main-c200-01\.all_answered_200")


def test_without_a_burst_check_nothing_is_said_about_one(tree: Path):
    assert "burstCheck" not in _summary(tree)


# --- the first request after every pool session was dropped -------------------

RECOVERY_COLUMNS = "variant,commit,trial,dropped_sessions,first_status,first_seconds,next_status,next_seconds"
RECOVERY_TRIALS = (
    f"before,{'a' * 12},1,5,503,10.012,200,0.031",
    f"before,{'a' * 12},2,5,503,10.02,200,0.027",
    f"after,{'b' * 12},1,5,200,0.061,200,0.025",
    f"after,{'b' * 12},2,5,200,0.049,200,0.026",
)


def _recovery_table(tmp_path: Path, trials: tuple[str, ...] = RECOVERY_TRIALS) -> Path:
    path = tmp_path / "trials.csv"
    path.write_text("\n".join([RECOVERY_COLUMNS, *trials]) + "\n")
    return path


def _write_tree_with_recovery_check(tmp_path: Path, trials: tuple[str, ...] = RECOVERY_TRIALS) -> Path:
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = pool.write_evidence(
        experiment, _runs(), invalid=[], environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[],
        recovery_check={"table": _recovery_table(tmp_path, trials), "harnessCommit": "e" * 40, "poolSize": 5},
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")
    return root


def test_a_recovery_check_is_kept_with_the_results_and_counted_per_variant(tmp_path: Path):
    root = _write_tree_with_recovery_check(tmp_path)
    summary = _summary(root)

    kept = root / "experiments" / EXPERIMENT / "pool-recovery-check.csv"
    assert kept.read_text() == (tmp_path / "trials.csv").read_text()
    assert summary["recoveryCheck"] == {
        "path": "pool-recovery-check.csv",
        "harnessCommit": "e" * 40,
        "poolSize": 5,
        "variants": {
            "before": {"commit": "a" * 12, "trials": 2, "firstAnswered200": 0, "firstSecondsMedian": 10.016,
                       "firstSecondsMin": 10.012, "firstSecondsMax": 10.02, "nextAnswered200": 2},
            "after": {"commit": "b" * 12, "trials": 2, "firstAnswered200": 2, "firstSecondsMedian": 0.055,
                      "firstSecondsMin": 0.049, "firstSecondsMax": 0.061, "nextAnswered200": 2},
        },
    }
    assert [item["path"] for item in summary["derivedEvidence"]] == ["runs.csv", "pool-recovery-check.csv"]
    assert summary["status"] == "passed"  # the check does not enter the decision


def test_evidence_with_a_recovery_check_validates(tmp_path: Path):
    root = _write_tree_with_recovery_check(tmp_path)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def test_a_recovery_count_the_table_does_not_support_is_rejected(tmp_path: Path):
    root = _write_tree_with_recovery_check(tmp_path)
    _edit_summary(root, lambda summary: summary["recoveryCheck"]["variants"]["before"].update(firstAnswered200=2))

    _rejected(root, "recoveryCheck.variants")


def test_a_recovery_time_the_table_does_not_support_is_rejected(tmp_path: Path):
    root = _write_tree_with_recovery_check(tmp_path)
    _edit_summary(root, lambda summary: summary["recoveryCheck"]["variants"]["after"].update(firstSecondsMedian=0.01))

    _rejected(root, "recoveryCheck.variants")


def test_a_recovery_trial_that_did_not_drop_the_whole_pool_is_rejected(tmp_path: Path):
    # Four of five sessions dropped: the request may have been served by the one that survived.
    trials = (RECOVERY_TRIALS[0], RECOVERY_TRIALS[1], RECOVERY_TRIALS[2], f"after,{'b' * 12},2,4,200,0.049,200,0.026")
    root = _write_tree_with_recovery_check(tmp_path, trials)

    _rejected(root, "after trial 2 dropped 4 of 5 pool sessions")


def test_without_a_recovery_check_nothing_is_said_about_one(tree: Path):
    assert "recoveryCheck" not in _summary(tree)
