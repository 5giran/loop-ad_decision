"""The committed batch-profile evidence must follow from its own tables.

The validator recomputes what the summary states from runs.csv, stages.csv
and function-diagnosis.json, without the analysis code.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import shutil
from pathlib import Path

import pytest

import tests.decision_api_perf_support  # noqa: F401  (puts the tools directory on sys.path)
import tests.test_decision_api_batch_profile_analysis as batch

import analyze_assignment_batch_profile as analysis  # noqa: E402
import evidence  # noqa: E402
import validate_evidence  # noqa: E402

EXPERIMENT = "assignment-batch-profile-v1"
INSERT_UNITS = batch.INSERT_UNITS


def _diagnosis(function_seconds: float) -> dict:
    """The insert of the units took 60 s in the diagnosis batch; its trigger function took this long."""
    diagnosis = copy.deepcopy(batch.DIAGNOSIS)
    diagnosis["functions"][0]["totalSeconds"] = function_seconds
    return diagnosis


def _write_tree(tmp_path: Path, *, diagnosis: dict | None, fixed_insert_seconds: float | None = None,
                killed_at: tuple[int, ...] = (), read_seconds: tuple[float, float] | None = None,
                with_plans: bool = False) -> Path:
    """read_seconds makes a statement that only reads tables the largest stage: its time before and after a fix."""
    source = tmp_path / "raw"
    plans = None
    if with_plans:
        plans = {"before-analyzed": tmp_path / "plans.txt"}
        plans["before-analyzed"].write_text("# ref abc, 100000 users\n\n== 1. SELECT x #000000 | 35.000 s\n")
    if read_seconds is None:
        batch._measured(source, killed_at=killed_at)
    else:
        for users in batch.SIZES:
            batch._write_variant(source, "before", users, insert_seconds=5.0, select_seconds=read_seconds[0])
            batch._write_variant(source, "after", users, insert_seconds=5.0, select_seconds=read_seconds[1])
    batch._write_variant(source, "before-plain", 100_000, timers=False)
    if fixed_insert_seconds is not None:
        for users in batch.SIZES:
            batch._write_variant(source, "after", users, insert_seconds=fixed_insert_seconds)
    runs, discarded = analysis.load_runs(source)
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = analysis.write_evidence(
        experiment, runs, invalid=discarded, environment={"hostMachine": "test"}, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], diagnosis=diagnosis, plans=plans,
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")
    return root


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A fix was made: the diagnosis found the time outside the schema, and the insert now takes 25 s."""
    return _write_tree(tmp_path, diagnosis=_diagnosis(6.0), fixed_insert_seconds=25.0)


def _edit_summary(root: Path, change) -> None:
    path = root / "experiments" / EXPERIMENT / "summary.json"
    summary = json.loads(path.read_text())
    change(summary)
    path.write_text(json.dumps(summary, indent=2) + "\n")


def _rehash(root: Path, name: str) -> None:
    digest = hashlib.sha256((root / "experiments" / EXPERIMENT / name).read_bytes()).hexdigest()

    def rehash(summary: dict) -> None:
        for derived in summary["derivedEvidence"]:
            if derived["path"] == name:
                derived["sha256"] = digest

    _edit_summary(root, rehash)


def _edit_rows(root: Path, name: str, change) -> None:
    """Change a table and re-record its hash, as a careless edit would."""
    path = root / "experiments" / EXPERIMENT / name
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    columns = list(rows[0])
    rows = change(rows) or rows
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    _rehash(root, name)


def _rejected(root: Path, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_evidence.validate(evidence_root=root)


def _before(summary: dict, users: int = 100_000) -> dict:
    return next(size for size in summary["variants"]["before"]["sizes"] if size["users"] == users)


# --- what the analysis writes ------------------------------------------------------


def test_evidence_of_a_fix_that_passed_validates(tree: Path):
    assert validate_evidence.validate(evidence_root=tree) == [f"validated {EXPERIMENT} (passed)"]


def test_evidence_of_a_follow_up_validates(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=_diagnosis(45.0), killed_at=(1_000_000,))

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (follow_up_required)"]


def test_evidence_of_a_fix_that_fell_short_validates(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=_diagnosis(6.0), fixed_insert_seconds=40.0)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (fix_incomplete)"]


def test_evidence_of_a_fixed_read_only_statement_validates_without_the_diagnosis(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=None, read_seconds=(45.0, 10.0))

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def test_a_rule_made_without_the_diagnosis_for_a_statement_that_writes_is_rejected(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=None)

    def claim_a_rule(summary: dict) -> None:
        summary["decision"]["fixRule"] = "statement"

    _edit_summary(root, claim_a_rule)

    _rejected(root, "fixRule")


def test_evidence_with_plan_diagnoses_validates(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=None, read_seconds=(45.0, 10.0), with_plans=True)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (passed)"]


def test_a_plan_diagnosis_without_a_recorded_hash_is_rejected(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=None, read_seconds=(45.0, 10.0), with_plans=True)

    def forget_the_hash(summary: dict) -> None:
        summary["derivedEvidence"] = [
            item for item in summary["derivedEvidence"] if not item["path"].startswith("plans-")
        ]

    _edit_summary(root, forget_the_hash)

    _rejected(root, "plans-before-analyzed.txt has no recorded hash")


def test_a_plan_diagnosis_edited_after_the_summary_was_written_is_rejected(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=None, read_seconds=(45.0, 10.0), with_plans=True)
    plans = root / "experiments" / EXPERIMENT / "plans-before-analyzed.txt"
    plans.write_text(plans.read_text().replace("35.000 s", "3.500 s"))

    _rejected(root, "derived evidence changed after the summary was written: plans-before-analyzed.txt")


def test_evidence_without_the_diagnosis_validates_as_incomplete(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=None)

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (incomplete)"]


# --- the tables --------------------------------------------------------------------


def test_a_batch_time_that_is_not_the_sum_of_its_requests_is_rejected(tree: Path):
    def change(rows: list[dict]) -> None:
        rows[0]["batch_seconds"] = "100.000"

    _edit_rows(tree, "runs.csv", change)

    _rejected(tree, "batch_seconds")


def test_a_run_that_counts_although_the_machine_stopped_during_it_is_rejected(tree: Path):
    def change(rows: list[dict]) -> None:
        rows[0]["longest_sample_gap_seconds"] = "800.5"

    _edit_rows(tree, "runs.csv", change)

    _rejected(tree, "the machine stopped during")


def test_a_run_whose_longest_break_between_samples_is_short_counts(tree: Path):
    def change(rows: list[dict]) -> None:
        rows[0]["longest_sample_gap_seconds"] = "0.6"

    _edit_rows(tree, "runs.csv", change)

    validate_evidence.validate(evidence_root=tree)


def test_memory_growth_that_is_not_peak_minus_baseline_is_rejected(tree: Path):
    def change(rows: list[dict]) -> None:
        rows[0]["memory_growth_bytes"] = "1"

    _edit_rows(tree, "runs.csv", change)

    _rejected(tree, "memory_growth_bytes")


def test_a_completed_run_with_the_wrong_number_of_rows_is_rejected(tree: Path):
    def change(rows: list[dict]) -> None:
        rows[0]["experiment_units"] = "66666"

    _edit_rows(tree, "runs.csv", change)

    _rejected(tree, "experiment_units")


def test_stages_that_do_not_add_up_to_their_request_are_rejected(tree: Path):
    def change(rows: list[dict]) -> None:
        row = next(row for row in rows if row["stage"] == INSERT_UNITS)
        row["seconds"] = "20.000000"

    _edit_rows(tree, "stages.csv", change)

    _rejected(tree, "stages add up to")


def test_a_completed_run_without_stages_is_rejected(tree: Path):
    def change(rows: list[dict]) -> list[dict]:
        return [row for row in rows if row["run"] != rows[0]["run"]]

    _edit_rows(tree, "stages.csv", change)

    _rejected(tree, "has no stages")


# --- the summary against the tables ------------------------------------------------


def test_a_run_count_the_table_does_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        _before(summary)["runs"] = 6

    _edit_summary(tree, change)

    _rejected(tree, r"before 100000\.runs")


def test_outcomes_the_table_does_not_support_are_rejected(tree: Path):
    def change(summary: dict) -> None:
        _before(summary, 1_000_000)["outcomes"] = {"out_of_memory": 5}

    _edit_summary(tree, change)

    _rejected(tree, "outcomes")


def test_a_batch_time_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        _before(summary)["batchSeconds"]["median"] = 70.0

    _edit_summary(tree, change)

    _rejected(tree, "batchSeconds.median")


def test_a_largest_stage_the_stages_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        _before(summary)["time"]["topStage"]["name"] = "COMMIT"

    _edit_summary(tree, change)

    _rejected(tree, "topStage")


def test_a_share_of_the_batch_the_stages_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        _before(summary)["time"]["topStage"]["shareOfBatch"]["median"] = 0.6

    _edit_summary(tree, change)

    _rejected(tree, "shareOfBatch")


def test_an_over_half_answer_the_share_does_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        _before(summary)["time"]["overHalf"] = True

    _edit_summary(tree, change)

    _rejected(tree, "overHalf")


def test_a_memory_growth_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        summary["variants"]["before"]["memory"]["sizes"][0]["growthBytes"]["median"] = 1

    _edit_summary(tree, change)

    _rejected(tree, "growthBytes")


def test_a_proportionality_answer_the_growth_does_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        summary["variants"]["before"]["memory"]["proportional"] = True

    _edit_summary(tree, change)

    _rejected(tree, "proportional")


def test_a_transaction_time_the_runs_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        summary["variants"]["before"]["transactions"][0]["requests"]["build"]["transactionSeconds"]["median"] = 1.0

    _edit_summary(tree, change)

    _rejected(tree, "transactionSeconds")


def test_a_timer_cost_the_response_times_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        summary["timerOverhead"]["requests"]["build"]["ratio"] = 1.5

    _edit_summary(tree, change)

    _rejected(tree, "timerOverhead")


def test_a_summary_that_leaves_out_a_measured_variant_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        del summary["variants"]["before-plain"]

    _edit_summary(tree, change)

    _rejected(tree, "variants")


# --- the decision ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value"),
    [("requiredRunsPerSize", 3), ("overHalfShare", 0.3), ("fixedStageRatio", 0.9), ("fixRuleHalf", 0.1)],
)
def test_changed_criteria_are_rejected(tree: Path, key: str, value):
    def change(summary: dict) -> None:
        summary["criteria"][key] = value

    _edit_summary(tree, change)

    _rejected(tree, "criteria differ")


def _restate(tree: Path, status: str) -> None:
    def change(summary: dict) -> None:
        summary["status"] = status
        summary["decision"]["status"] = status

    _edit_summary(tree, change)
    index_path = tree / "experiment-index.json"
    index = json.loads(index_path.read_text())
    index["experiments"][0]["status"] = status
    index["statusCounts"] = {status: 1}
    index_path.write_text(json.dumps(index))


def test_a_status_the_runs_do_not_support_is_rejected(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=_diagnosis(6.0), fixed_insert_seconds=40.0)
    _restate(root, "passed")

    _rejected(root, "status")


def test_a_fix_target_the_stages_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        summary["decision"]["fixTarget"]["stage"] = "COMMIT"

    _edit_summary(tree, change)

    _rejected(tree, "fixTarget")


def test_a_fix_rule_the_target_does_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        summary["decision"]["fixRule"] = "python"

    _edit_summary(tree, change)

    _rejected(tree, "fixRule")


def test_a_schema_share_the_diagnosis_does_not_support_is_rejected(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=_diagnosis(45.0))

    def change(summary: dict) -> None:
        summary["decision"]["schemaFunctionShare"] = 0.1

    _edit_summary(root, change)

    _rejected(root, "schemaFunctionShare")


def test_a_diagnosis_edited_after_the_fact_changes_the_decision_and_is_rejected(tmp_path: Path):
    root = _write_tree(tmp_path, diagnosis=_diagnosis(45.0))
    path = root / "experiments" / EXPERIMENT / "function-diagnosis.json"
    diagnosis = json.loads(path.read_text())
    diagnosis["functions"][0]["totalSeconds"] = 1.0
    path.write_text(json.dumps(diagnosis))
    _rehash(root, "function-diagnosis.json")

    _rejected(root, "schemaFunctionShare")


def test_a_comparison_the_stages_do_not_support_is_rejected(tree: Path):
    def change(summary: dict) -> None:
        summary["decision"]["comparison"][0]["afterSeconds"] = 5.0

    _edit_summary(tree, change)

    _rejected(tree, "comparison")


def test_a_comparison_marked_as_the_same_result_despite_different_rows_is_rejected(tmp_path: Path):
    source = tmp_path / "raw"
    batch._measured(source)
    for users in batch.SIZES:
        batch._write_variant(source, "after", users, insert_seconds=25.0, fingerprint="changed")
    runs, discarded = analysis.load_runs(source)
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = analysis.write_evidence(
        experiment, runs, invalid=discarded, environment=None, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], diagnosis=_diagnosis(6.0),
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")
    assert summary["status"] == "fix_incomplete"

    def change(summary: dict) -> None:
        for item in summary["decision"]["comparison"]:
            item["sameResult"] = item["passed"] = True

    _edit_summary(root, change)

    _rejected(root, "comparison")


# --- choosing between candidate statements -----------------------------------------


@pytest.fixture
def chosen(tmp_path: Path) -> Path:
    """Two candidates were diagnosed; "except" was chosen and measured as the fix, "count" was discarded."""
    source = tmp_path / "raw"
    batch.measured_with_a_slow_read(source)
    batch.measured_with_the_statement_replaced(source)
    runs, discarded = analysis.load_runs(source)
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = analysis.write_evidence(
        experiment, runs, invalid=discarded, environment={"hostMachine": "test"}, recorded_at="2026-12-24",
        harness_commit=None, code=[], sources=[], after_stage=batch.CANDIDATE,
        candidates=batch.two_candidates(tmp_path),
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-24")
    return root


def _slow_row(row: dict) -> bool:
    """The one time that put "count" over the limit."""
    return (row["candidate"], row["users"], row["statistics"], row["request"]) == (
        "count", "100000", "none", "run_create",
    )


def test_evidence_with_a_chosen_candidate_validates(chosen: Path):
    assert validate_evidence.validate(evidence_root=chosen) == [f"validated {EXPERIMENT} (passed)"]


def test_a_candidate_time_that_no_longer_matches_its_verdict_is_rejected(chosen: Path):
    def shorten(rows: list[dict]) -> None:
        next(row for row in rows if _slow_row(row))["seconds"] = "1.0"

    _edit_rows(chosen, "candidates.csv", shorten)

    _rejected(chosen, "count 100000 none run_create.within_limit")


def test_a_candidate_cleared_in_the_table_but_discarded_in_the_summary_is_rejected(chosen: Path):
    def clear(rows: list[dict]) -> None:
        row = next(row for row in rows if _slow_row(row))
        row["seconds"], row["within_limit"] = "1.0", "True"

    _edit_rows(chosen, "candidates.csv", clear)

    _rejected(chosen, "candidateSelection.count.discarded")


def test_a_limit_that_is_not_half_of_the_time_before_is_rejected(chosen: Path):
    def loosen(rows: list[dict]) -> None:
        row = next(row for row in rows if _slow_row(row))
        row["limit_seconds"], row["within_limit"] = "16.0", "True"

    _edit_rows(chosen, "candidates.csv", loosen)

    _rejected(chosen, "count 100000 none run_create.limit_seconds")


def test_a_time_before_that_the_runs_do_not_support_is_rejected(chosen: Path):
    def inflate(rows: list[dict]) -> None:
        row = next(row for row in rows if _slow_row(row))
        row["before_median_seconds"], row["limit_seconds"], row["within_limit"] = "40.0", "20.0", "True"

    _edit_rows(chosen, "candidates.csv", inflate)

    _rejected(chosen, "count 100000 none run_create.before_median_seconds")


def test_a_candidate_without_one_of_its_diagnoses_in_the_table_is_rejected(chosen: Path):
    def drop(rows: list[dict]) -> list[dict]:
        return [row for row in rows if (row["candidate"], row["users"], row["statistics"]) != ("except", "500000", "none")]

    _edit_rows(chosen, "candidates.csv", drop)

    _rejected(chosen, "except has 0 times for run_create at 500000 users, statistics none")


def test_a_choice_the_table_does_not_support_is_rejected(chosen: Path):
    def choose_the_other(summary: dict) -> None:
        summary["candidateSelection"]["chosen"] = "count"

    _edit_summary(chosen, choose_the_other)

    _rejected(chosen, "candidateSelection.chosen")


def test_a_changed_selection_rule_is_rejected(chosen: Path):
    def loosen(summary: dict) -> None:
        summary["candidateSelection"]["rule"]["limitRatio"] = 0.9

    _edit_summary(chosen, loosen)

    _rejected(chosen, "candidateSelection.rule")


def test_a_candidate_table_without_a_recorded_hash_is_rejected(chosen: Path):
    def forget_the_hash(summary: dict) -> None:
        summary["derivedEvidence"] = [item for item in summary["derivedEvidence"] if item["path"] != "candidates.csv"]

    _edit_summary(chosen, forget_the_hash)

    _rejected(chosen, "candidates.csv has no recorded hash")


def test_a_candidate_table_the_summary_does_not_mention_is_rejected(chosen: Path):
    def forget_the_selection(summary: dict) -> None:
        del summary["candidateSelection"]

    _edit_summary(chosen, forget_the_selection)

    _rejected(chosen, "candidates.csv is not explained by the summary")


def test_evidence_written_while_the_fix_is_still_being_measured_validates(tmp_path: Path):
    source = tmp_path / "raw"
    batch.measured_with_a_slow_read(source)
    batch.measured_with_the_statement_replaced(source)
    for unfinished in source.glob("after-u*-0[345]"):
        shutil.rmtree(unfinished)
    runs, discarded = analysis.load_runs(source)
    root = tmp_path / "evidence"
    experiment = root / "experiments" / EXPERIMENT
    summary = analysis.write_evidence(
        experiment, runs, invalid=discarded, environment={"hostMachine": "test"}, recorded_at="2026-12-25",
        harness_commit=None, code=[], sources=[], after_stage=batch.CANDIDATE,
        candidates=batch.two_candidates(tmp_path),
    )
    (experiment / "report.md").write_text("# report\n")
    evidence.update_index(root, summary, generated_at="2026-12-25")

    assert validate_evidence.validate(evidence_root=root) == [f"validated {EXPERIMENT} (incomplete)"]


def test_a_measured_fix_that_is_not_the_chosen_candidate_is_rejected(chosen: Path):
    def another_commit(rows: list[dict]) -> None:
        for row in rows:
            if row["variant"] == "after":
                row["commit"] = "d" * 40

    _edit_rows(chosen, "runs.csv", another_commit)

    _rejected(chosen, "the measured fix is commit dddddddddddd, the chosen candidate except is commit cccccccccccc")


def test_a_candidate_statement_the_table_does_not_support_is_rejected(chosen: Path):
    def rename(summary: dict) -> None:
        for item in summary["candidateSelection"]["candidates"]:
            item["stage"] = "SELECT something_else #000000"

    _edit_summary(chosen, rename)

    _rejected(chosen, "candidateSelection.except.stage")
