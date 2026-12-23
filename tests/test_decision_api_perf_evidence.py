"""The committed load-experiment evidence must match what was measured.

The validator recomputes every verdict from the committed per-run table, so a
summary or report cannot claim more than the runs show.
"""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest

from tests.decision_api_perf_support import blocked_run, responsive_run, run_record

import analyze_event_loop_blocking as elb  # noqa: E402  (support puts the tools on sys.path)
import evidence  # noqa: E402
import validate_evidence  # noqa: E402

EXPERIMENT = "event-loop-blocking-v1"


def _run(variant: str, number: int, requests) -> dict:
    metrics = elb.analyze_run(requests)
    metrics["droppedProbeIterations"] = {}
    return {
        "name": f"{variant}-{number:02d}",
        "record": run_record(variant=variant, commit=("a" if variant == "before" else "b") * 40),
        "metrics": metrics,
        "requests": requests,
    }


def _runs() -> list[dict]:
    """Five blocked runs before the fix, five responsive runs after it."""
    before = [_run("before", n, blocked_run(60 + n)) for n in range(1, 6)]
    after = [_run("after", n, responsive_run(60 + n, health_ms=2.0 + n)) for n in range(1, 6)]
    return before + after


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """An evidence root holding one experiment written by the analysis itself."""
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = elb.write_evidence(
        experiment,
        _runs(),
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


def _summary_path(root: Path, experiment: str = EXPERIMENT) -> Path:
    return root / "experiments" / experiment / "summary.json"


def _edit_summary(root: Path, change, experiment: str = EXPERIMENT) -> None:
    path = _summary_path(root, experiment)
    summary = json.loads(path.read_text())
    change(summary)
    path.write_text(json.dumps(summary, indent=2) + "\n")


def _edit_csv(root: Path, name: str, change, experiment: str = EXPERIMENT) -> None:
    """Change a derived table and re-record its hash, as a careless edit would."""
    path = root / "experiments" / experiment / name
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    change(rows)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def rehash(summary: dict) -> None:
        for entry in summary["derivedEvidence"]:
            if entry["path"] == name:
                entry["sha256"] = digest

    _edit_summary(root, rehash, experiment)


def test_evidence_written_by_the_analysis_validates(tree: Path):
    assert validate_evidence.validate(evidence_root=tree) == [f"validated {EXPERIMENT} (passed)"]


def test_the_written_summary_states_the_verdict_and_both_variants(tree: Path):
    summary = json.loads(_summary_path(tree).read_text())

    assert summary["status"] == "passed"
    assert summary["claimScope"] == "local_single_node_before_after_only"
    assert summary["variants"]["before"]["passedRuns"] == 0
    assert summary["variants"]["after"]["passedRuns"] == 5
    # Blocked for 61..65 s: the slowest /health answer of the median run waited 63 s.
    assert summary["variants"]["before"]["healthDuringMaxMs"]["median"] == pytest.approx(63_000.0)
    assert summary["variants"]["after"]["healthDuringMaxMs"] == {"median": 5.0, "min": 3.0, "max": 7.0}
    assert summary["decision"] == {"blockingObservedBeforeFix": True, "fixMeetsCriteria": True}


def test_a_pass_count_the_runs_do_not_support_is_rejected(tree: Path):
    _edit_summary(tree, lambda summary: summary["variants"]["after"].update(passedRuns=4))

    with pytest.raises(ValueError, match="after.passedRuns"):
        validate_evidence.validate(evidence_root=tree)


def test_a_median_the_runs_do_not_support_is_rejected(tree: Path):
    _edit_summary(
        tree, lambda summary: summary["variants"]["before"]["healthDuringMaxMs"].update(median=900.0)
    )

    with pytest.raises(ValueError, match="before.healthDuringMaxMs.median"):
        validate_evidence.validate(evidence_root=tree)


def test_a_status_the_runs_do_not_support_is_rejected(tree: Path):
    def claim_no_issue(summary: dict) -> None:
        summary["status"] = "no_issue_found"

    _edit_summary(tree, claim_no_issue)
    index_path = tree / "experiment-index.json"
    index = json.loads(index_path.read_text())
    index["experiments"][0]["status"] = "no_issue_found"
    index["statusCounts"] = {"no_issue_found": 1}
    index_path.write_text(json.dumps(index))

    with pytest.raises(ValueError, match="status"):
        validate_evidence.validate(evidence_root=tree)


def test_a_run_marked_passed_against_its_own_numbers_is_rejected(tree: Path):
    def mark_blocked_run_passed(rows: list[dict]) -> None:
        rows[0]["passed"] = "True"

    _edit_csv(tree, "runs.csv", mark_blocked_run_passed)

    with pytest.raises(ValueError, match="before-01"):
        validate_evidence.validate(evidence_root=tree)


def test_a_plotted_series_that_is_not_the_tabled_run_is_rejected(tree: Path):
    def flatten_the_stall(rows: list[dict]) -> None:
        for row in rows:
            if row["variant"] == "before" and row["request"] == "health":
                row["latency_ms"] = "1.000"

    _edit_csv(tree, "health-timeseries.csv", flatten_the_stall)

    with pytest.raises(ValueError, match="before-03.health_during_max_ms"):
        validate_evidence.validate(evidence_root=tree)


def test_loosened_criteria_are_rejected(tree: Path):
    _edit_summary(tree, lambda summary: summary["criteria"].update(healthMaxMsBelow=120_000))

    with pytest.raises(ValueError, match="criteria"):
        validate_evidence.validate(evidence_root=tree)


def test_a_widened_claim_scope_is_rejected(tree: Path):
    _edit_summary(tree, lambda summary: summary.update(claimScope="production"))

    with pytest.raises(ValueError, match="claim scope"):
        validate_evidence.validate(evidence_root=tree)


def test_a_derived_file_that_changed_after_the_summary_is_rejected(tree: Path):
    chart = tree / "experiments" / EXPERIMENT / "health-latency.svg"
    chart.write_text(chart.read_text().replace("</svg>", "<!-- edited --></svg>"))

    with pytest.raises(ValueError, match="health-latency.svg"):
        validate_evidence.validate(evidence_root=tree)


def test_an_index_that_disagrees_with_the_summary_is_rejected(tree: Path):
    index_path = tree / "experiment-index.json"
    index = json.loads(index_path.read_text())
    index["experiments"][0]["status"] = "fix_incomplete"
    index["statusCounts"] = {"fix_incomplete": 1}
    index_path.write_text(json.dumps(index))

    with pytest.raises(ValueError, match="index status does not match the summary"):
        validate_evidence.validate(evidence_root=tree)


def test_an_index_whose_counts_disagree_with_its_entries_is_rejected(tree: Path):
    index_path = tree / "experiment-index.json"
    index = json.loads(index_path.read_text())
    index["statusCounts"] = {"passed": 2}
    index_path.write_text(json.dumps(index))

    with pytest.raises(ValueError, match="statusCounts"):
        validate_evidence.validate(evidence_root=tree)


def test_a_missing_report_is_rejected(tree: Path):
    (tree / "experiments" / EXPERIMENT / "report.md").unlink()

    with pytest.raises(ValueError, match="missing report"):
        validate_evidence.validate(evidence_root=tree)


def test_local_raw_files_are_checked_only_on_request(tree: Path, tmp_path: Path):
    raw = tmp_path / "raw" / "points.json"
    raw.parent.mkdir()
    raw.write_text('{"metric":"http_req_duration"}\n')
    record = evidence.file_record(raw, root=tmp_path)
    _edit_summary(tree, lambda summary: summary.update(sourceEvidence=[record]))
    assert record == {
        "path": "raw/points.json",
        "bytes": 31,
        "sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
    }

    validate_evidence.validate(evidence_root=tree, repository_root=tmp_path, verify_local_artifacts=True)

    # Same length, different content: only the hash can tell.
    raw.write_text('{"metric":"http_req_duratioN"}\n')
    validate_evidence.validate(evidence_root=tree, repository_root=tmp_path)
    with pytest.raises(ValueError, match="hash mismatch: raw/points.json"):
        validate_evidence.validate(evidence_root=tree, repository_root=tmp_path, verify_local_artifacts=True)

    raw.write_text("{}\n")
    with pytest.raises(ValueError, match="size mismatch: raw/points.json"):
        validate_evidence.validate(evidence_root=tree, repository_root=tmp_path, verify_local_artifacts=True)

    raw.unlink()
    with pytest.raises(ValueError, match="missing local raw file: raw/points.json"):
        validate_evidence.validate(evidence_root=tree, repository_root=tmp_path, verify_local_artifacts=True)


# --- concurrent-duplicate-runs-v1 --------------------------------------------

import analyze_duplicate_run_create as dup  # noqa: E402

DUPLICATES = "concurrent-duplicate-runs-v1"
RUN_ID = "prun_demo_promotion_loop_1_aaaa"


def _burst(
    variant: str, concurrency: int, repetition: int, *, ok: int, failed: int = 0, unanswered: int = 0,
    split: bool = False, unexplained: int = 0, closed: int = 0,
) -> dict:
    """One synthetic burst: `ok` callers got the run, `failed` got 500, `unanswered` got nothing.

    `split` gives one caller a second run; `unexplained` of the 500s have no
    connection-limit error behind them; `closed` callers lost their connection.
    """
    hung = unanswered > 0
    record = {
        "variant": variant,
        "commit": ("a" if variant == "before" else "b") * 40,
        "concurrency": concurrency,
        "repetition": repetition,
        "users": 300,
        "maxConnections": 100,
        "seedSeconds": 1.6,
        "healthAfterBurst": not hung,
        "sessionsAfterBurst": {"active/Lock": 1, "idle in transaction/Client": 1} if hung else {},
        "database": (
            {"promotionRunIds": [], "adExperiments": 0, "runTargetBindings": 0}
            if hung
            else {"promotionRunIds": [RUN_ID, RUN_ID + "_2"], "adExperiments": 4, "runTargetBindings": 4}
            if split
            else {"promotionRunIds": [RUN_ID], "adExperiments": 2, "runTargetBindings": 2}
        ),
        "apiContainer": {"status": "running", "oomKilled": False, "restartCount": 0},
    }
    outcomes = (
        [dup.Outcome(status=200, run_id=RUN_ID, latency_ms=100.0 + repetition) for _ in range(ok)]
        + [dup.Outcome(status=500, run_id=None, latency_ms=40.0, error_code=1500) for _ in range(failed)]
        + [dup.Outcome(status=0, run_id=None, latency_ms=120_000.0, error_code=1050) for _ in range(unanswered)]
        + [dup.Outcome(status=0, run_id=None, latency_ms=0.6, error_code=1000) for _ in range(closed)]
    )
    if split:
        outcomes[0] = dup.Outcome(status=200, run_id=RUN_ID + "_2", latency_ms=100.0)
    exceptions = {}
    if failed - unexplained:
        exceptions["psycopg.OperationalError"] = failed - unexplained
    if unexplained:
        exceptions["psycopg.errors.UniqueViolation"] = unexplained
    log = {
        "prepared": min(concurrency, 3),
        "created": 2 if split else 1,
        "reused": max(ok - 1, 0),
        "http500": failed,
        "connectionLimitErrors": failed - unexplained,
        "exceptions": exceptions,
    }
    samples = [(1.0, min(concurrency, 99), 2, 1 if hung else 0)]
    return {
        "name": f"{variant}-c{concurrency:03d}-{repetition:02d}",
        "record": record,
        "metrics": dup.analyze_burst(record, outcomes, samples=samples, log=log),
        "reasons": [],
    }


def _duplicate_bursts() -> list[dict]:
    """The old code stops answering from 50; the new code converges and loses responses only at 200."""
    bursts = []
    for repetition in range(1, 6):
        for concurrency in (1, 10):
            bursts.append(_burst("before", concurrency, repetition, ok=concurrency))
            bursts.append(_burst("after", concurrency, repetition, ok=concurrency))
        bursts.append(_burst("before", 50, repetition, ok=0, unanswered=50))
        bursts.append(_burst("before", 200, repetition, ok=0, unanswered=200))
        bursts.append(_burst("after", 50, repetition, ok=50))
        bursts.append(_burst("after", 200, repetition, ok=99, failed=101))
    return bursts


def _write_duplicate_tree(
    tmp_path: Path, bursts: list[dict], *, diagnosis: Path | None = None, superseded: dict | None = None
) -> Path:
    root = tmp_path / "evidence"
    experiment = root / "experiments" / DUPLICATES
    summary = dup.write_evidence(
        experiment,
        bursts,
        diagnosis=diagnosis,
        superseded=superseded,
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


def _duplicate_bursts_with(replacement: dict) -> list[dict]:
    return [burst for burst in _duplicate_bursts() if burst["name"] != replacement["name"]] + [replacement]


@pytest.fixture
def duplicate_tree(tmp_path: Path) -> Path:
    return _write_duplicate_tree(tmp_path, _duplicate_bursts())


def test_duplicate_run_evidence_written_by_the_analysis_validates(duplicate_tree: Path):
    assert validate_evidence.validate(evidence_root=duplicate_tree) == [
        f"validated {DUPLICATES} (follow_up_required)"
    ]


def test_an_attached_hang_diagnosis_is_copied_and_hash_checked(tmp_path: Path):
    captured = tmp_path / "captured.txt"
    captured.write_text("Thread 1 (active): MainThread\n    insert_if_absent\n")

    root = _write_duplicate_tree(tmp_path, _duplicate_bursts(), diagnosis=captured)

    copy = root / "experiments" / DUPLICATES / "hang-diagnosis.txt"
    summary = json.loads(_summary_path(root, DUPLICATES).read_text())
    assert copy.read_text() == captured.read_text()
    assert [item["path"] for item in summary["derivedEvidence"]] == ["runs.csv", "hang-diagnosis.txt"]
    copy.write_text("Thread 1 (idle)\n")
    with pytest.raises(ValueError, match="derived evidence changed.*hang-diagnosis.txt"):
        validate_evidence.validate(evidence_root=root)


def test_without_a_diagnosis_only_the_table_is_derived_evidence(duplicate_tree: Path):
    summary = json.loads(_summary_path(duplicate_tree, DUPLICATES).read_text())

    assert [item["path"] for item in summary["derivedEvidence"]] == ["runs.csv"]


def _first_pass() -> dict:
    """An earlier pass that was measured and then replaced."""
    return {
        "bursts": [
            _burst("after", 1, 1, ok=0, closed=1),
            _burst("after", 200, 1, ok=99, failed=98, closed=3),
            _burst("before", 10, 1, ok=10),
        ],
        "harnessCommit": "c" * 40,
        "reason": "the tool let connections idle into the keep-alive timeout",
    }


def test_a_superseded_pass_is_kept_as_a_table_of_its_own(tmp_path: Path):
    root = _write_duplicate_tree(tmp_path, _duplicate_bursts(), superseded=_first_pass())

    experiment = root / "experiments" / DUPLICATES
    summary = json.loads((experiment / "summary.json").read_text())
    with (experiment / "superseded-runs.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["run"] for row in rows] == ["before-c010-01", "after-c001-01", "after-c200-01"]
    assert [row["connection_errors"] for row in rows] == ["0", "1", "3"]
    assert summary["supersededMeasurement"] == {
        "table": "superseded-runs.csv",
        "runs": 3,
        "harnessCommit": "c" * 40,
        "reason": "the tool let connections idle into the keep-alive timeout",
    }
    assert "superseded-runs.csv" in [item["path"] for item in summary["derivedEvidence"]]
    assert validate_evidence.validate(evidence_root=root) == [f"validated {DUPLICATES} (follow_up_required)"]


def test_a_superseded_pass_takes_no_part_in_the_verdict(tmp_path: Path):
    root = _write_duplicate_tree(tmp_path, _duplicate_bursts(), superseded=_first_pass())

    summary = json.loads(_summary_path(root, DUPLICATES).read_text())
    assert summary["status"] == "follow_up_required"
    assert summary["variants"]["after"]["levels"]["1"]["runs"] == 5


def test_a_superseded_run_count_the_table_does_not_support_is_rejected(tmp_path: Path):
    root = _write_duplicate_tree(tmp_path, _duplicate_bursts(), superseded=_first_pass())
    _edit_summary(root, lambda summary: summary["supersededMeasurement"].update(runs=40), DUPLICATES)

    with pytest.raises(ValueError, match="supersededMeasurement.runs"):
        validate_evidence.validate(evidence_root=root)


def test_a_superseded_table_without_a_recorded_hash_is_rejected(tmp_path: Path):
    root = _write_duplicate_tree(tmp_path, _duplicate_bursts(), superseded=_first_pass())

    def drop_the_hash(summary: dict) -> None:
        summary["derivedEvidence"] = [
            item for item in summary["derivedEvidence"] if item["path"] != "superseded-runs.csv"
        ]

    _edit_summary(root, drop_the_hash, DUPLICATES)

    with pytest.raises(ValueError, match="superseded table"):
        validate_evidence.validate(evidence_root=root)


def test_a_closed_connection_makes_it_an_issue_even_next_to_connection_limit_failures(tmp_path: Path):
    root = _write_duplicate_tree(
        tmp_path, _duplicate_bursts_with(_burst("after", 200, 2, ok=99, failed=100, closed=1))
    )

    assert validate_evidence.validate(evidence_root=root) == [f"validated {DUPLICATES} (issue_found)"]


def test_response_counts_that_do_not_add_up_to_the_requests_are_rejected(duplicate_tree: Path):
    def lose_a_response(rows: list[dict]) -> None:
        row = next(row for row in rows if row["run"] == "after-c200-01")
        row["status_500"] = "100"
        row["logged_http_500"] = row["logged_connection_limit_errors"] = row["logged_exceptions"] = "100"

    _edit_csv(duplicate_tree, "runs.csv", lose_a_response, DUPLICATES)

    with pytest.raises(ValueError, match="after-c200-01.requests"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_one_burst_of_the_current_code_that_does_not_converge_makes_it_an_issue(tmp_path: Path):
    root = _write_duplicate_tree(tmp_path, _duplicate_bursts_with(_burst("after", 50, 1, ok=50, split=True)))

    assert validate_evidence.validate(evidence_root=root) == [f"validated {DUPLICATES} (issue_found)"]


def test_a_failure_the_connection_limit_does_not_explain_makes_it_an_issue(tmp_path: Path):
    root = _write_duplicate_tree(
        tmp_path, _duplicate_bursts_with(_burst("after", 200, 2, ok=99, failed=101, unexplained=1))
    )

    assert validate_evidence.validate(evidence_root=root) == [f"validated {DUPLICATES} (issue_found)"]


def test_current_code_that_meets_every_criterion_is_recorded_as_no_issue(tmp_path: Path):
    bursts = [burst for burst in _duplicate_bursts() if not burst["name"].startswith("after-c200")]
    bursts += [_burst("after", 200, repetition, ok=200) for repetition in range(1, 6)]

    root = _write_duplicate_tree(tmp_path, bursts)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {DUPLICATES} (no_issue_found)"]


def test_a_cell_short_of_five_bursts_is_recorded_as_incomplete(tmp_path: Path):
    bursts = [burst for burst in _duplicate_bursts() if burst["name"] != "after-c010-05"]

    root = _write_duplicate_tree(tmp_path, bursts)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {DUPLICATES} (incomplete)"]


def test_the_duplicate_run_summary_reports_each_cell_of_each_variant(duplicate_tree: Path):
    summary = json.loads(_summary_path(duplicate_tree, DUPLICATES).read_text())
    before, after = summary["variants"]["before"]["levels"], summary["variants"]["after"]["levels"]

    assert summary["status"] == "follow_up_required"
    assert [after[level]["passedRuns"] for level in ("1", "10", "50", "200")] == [5, 5, 5, 0]
    assert after["200"]["convergedAndAliveRuns"] == 5
    assert after["200"]["responses"] == {
        "200": 495, "500": 505, "noResponse": 0, "connectionError": 0, "other": 0,
    }
    assert after["200"]["non200Causes"] == ["connection_limit"]
    assert [before[level]["passedRuns"] for level in ("1", "10", "50", "200")] == [5, 5, 0, 0]
    assert before["50"]["aliveAfterBurstRuns"] == 0
    assert before["50"]["responses"]["noResponse"] == 250
    assert before["50"]["non200Causes"] == ["no_response"]


def test_a_cell_pass_count_the_bursts_do_not_support_is_rejected(duplicate_tree: Path):
    _edit_summary(
        duplicate_tree,
        lambda summary: summary["variants"]["after"]["levels"]["200"].update(passedRuns=5),
        DUPLICATES,
    )

    with pytest.raises(ValueError, match="after.200.passedRuns"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_response_total_the_bursts_do_not_support_is_rejected(duplicate_tree: Path):
    _edit_summary(
        duplicate_tree,
        lambda summary: summary["variants"]["after"]["levels"]["200"]["responses"].update({"500": 0}),
        DUPLICATES,
    )

    with pytest.raises(ValueError, match="after.200.responses"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_duplicate_run_status_the_bursts_do_not_support_is_rejected(duplicate_tree: Path):
    def claim_no_issue(summary: dict) -> None:
        summary["status"] = "no_issue_found"

    _edit_summary(duplicate_tree, claim_no_issue, DUPLICATES)
    index_path = duplicate_tree / "experiment-index.json"
    index = json.loads(index_path.read_text())
    index["experiments"][0]["status"] = "no_issue_found"
    index["statusCounts"] = {"no_issue_found": 1}
    index_path.write_text(json.dumps(index))

    with pytest.raises(ValueError, match="status"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_burst_marked_passed_despite_failed_responses_is_rejected(duplicate_tree: Path):
    def mark_passed(rows: list[dict]) -> None:
        row = next(row for row in rows if row["run"] == "after-c200-01")
        row["all_answered_200"] = row["passed"] = "True"

    _edit_csv(duplicate_tree, "runs.csv", mark_passed, DUPLICATES)

    with pytest.raises(ValueError, match="after-c200-01"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_failure_blamed_on_the_connection_limit_without_logged_errors_is_rejected(duplicate_tree: Path):
    def drop_the_logged_errors(rows: list[dict]) -> None:
        row = next(row for row in rows if row["run"] == "after-c200-03")
        row["logged_connection_limit_errors"] = "40"

    _edit_csv(duplicate_tree, "runs.csv", drop_the_logged_errors, DUPLICATES)

    with pytest.raises(ValueError, match="after-c200-03.*non_200_cause"):
        validate_evidence.validate(evidence_root=duplicate_tree)


@pytest.mark.parametrize("column", ["logged_http_500", "logged_exceptions"])
def test_a_connection_limit_cause_needs_every_log_count_to_agree(duplicate_tree: Path, column: str):
    def change_one_count(rows: list[dict]) -> None:
        row = next(row for row in rows if row["run"] == "after-c200-05")
        row[column] = "102"

    _edit_csv(duplicate_tree, "runs.csv", change_one_count, DUPLICATES)

    with pytest.raises(ValueError, match="after-c200-05.non_200_cause"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_burst_marked_complete_with_the_wrong_rows_is_rejected(duplicate_tree: Path):
    def two_runs(rows: list[dict]) -> None:
        row = next(row for row in rows if row["run"] == "after-c050-02")
        row["db_promotion_runs"] = "2"

    _edit_csv(duplicate_tree, "runs.csv", two_runs, DUPLICATES)

    with pytest.raises(ValueError, match="after-c050-02.*rows_complete"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_burst_marked_converged_with_two_run_ids_is_rejected(duplicate_tree: Path):
    def two_ids(rows: list[dict]) -> None:
        row = next(row for row in rows if row["run"] == "after-c050-04")
        row["distinct_run_ids"] = "2"

    _edit_csv(duplicate_tree, "runs.csv", two_ids, DUPLICATES)

    with pytest.raises(ValueError, match="after-c050-04.same_run_id"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_burst_marked_passed_while_a_criterion_is_false_is_rejected(duplicate_tree: Path):
    def mark_passed(rows: list[dict]) -> None:
        row = next(row for row in rows if row["run"] == "before-c050-01")
        row["passed"] = "True"

    _edit_csv(duplicate_tree, "runs.csv", mark_passed, DUPLICATES)

    with pytest.raises(ValueError, match="before-c050-01.passed"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_latency_figure_the_bursts_do_not_support_is_rejected(duplicate_tree: Path):
    _edit_summary(
        duplicate_tree,
        lambda summary: summary["variants"]["after"]["levels"]["50"]["latencyMaxMs"].update(median=1.0),
        DUPLICATES,
    )

    with pytest.raises(ValueError, match="after.50.latencyMaxMs.median"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_variant_verdict_the_bursts_do_not_support_is_rejected(duplicate_tree: Path):
    _edit_summary(duplicate_tree, lambda summary: summary["variants"]["after"].update(passed=True), DUPLICATES)

    with pytest.raises(ValueError, match="after.passed"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_summary_that_leaves_out_a_measured_level_is_rejected(duplicate_tree: Path):
    _edit_summary(duplicate_tree, lambda summary: summary["variants"]["before"]["levels"].pop("50"), DUPLICATES)

    with pytest.raises(ValueError, match="before.50"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_summary_level_without_any_burst_is_rejected(duplicate_tree: Path):
    def invent_a_level(summary: dict) -> None:
        levels = summary["variants"]["after"]["levels"]
        levels["100"] = levels["50"]

    _edit_summary(duplicate_tree, invent_a_level, DUPLICATES)

    with pytest.raises(ValueError, match="after.levels"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_a_summary_that_leaves_out_a_measured_variant_is_rejected(duplicate_tree: Path):
    _edit_summary(duplicate_tree, lambda summary: summary["variants"].pop("before"), DUPLICATES)

    with pytest.raises(ValueError, match="variants"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_changed_duplicate_run_criteria_are_rejected(duplicate_tree: Path):
    _edit_summary(
        duplicate_tree,
        lambda summary: summary["criteria"]["expectedRows"].update(promotionRuns=2),
        DUPLICATES,
    )

    with pytest.raises(ValueError, match="criteria"):
        validate_evidence.validate(evidence_root=duplicate_tree)


def test_committed_decision_api_evidence_is_self_consistent():
    index = json.loads(validate_evidence.INDEX_PATH.read_text(encoding="utf-8"))

    messages = validate_evidence.validate()

    assert index["experiments"], "the index lists no experiment"
    for entry in index["experiments"]:
        assert f"validated {entry['id']} ({entry['status']})" in messages


def test_local_decision_api_raw_files_match_recorded_hashes():
    index = json.loads(validate_evidence.INDEX_PATH.read_text(encoding="utf-8"))
    sources = [
        validate_evidence.ROOT / source["path"]
        for entry in index["experiments"]
        for source in json.loads(
            (validate_evidence.EVIDENCE_ROOT / entry["summary"]).read_text(encoding="utf-8")
        )["sourceEvidence"]
    ]
    if not any(path.exists() for path in sources):
        pytest.skip("optional local raw measurements are not present")

    validate_evidence.validate(verify_local_artifacts=True)
