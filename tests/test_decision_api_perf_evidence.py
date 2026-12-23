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


def _summary_path(root: Path) -> Path:
    return root / "experiments" / EXPERIMENT / "summary.json"


def _edit_summary(root: Path, change) -> None:
    path = _summary_path(root)
    summary = json.loads(path.read_text())
    change(summary)
    path.write_text(json.dumps(summary, indent=2) + "\n")


def _edit_csv(root: Path, name: str, change) -> None:
    """Change a derived table and re-record its hash, as a careless edit would."""
    path = root / "experiments" / EXPERIMENT / name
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

    _edit_summary(root, rehash)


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
