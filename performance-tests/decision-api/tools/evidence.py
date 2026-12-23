"""Record keeping shared by the experiment analyses: hashes, provenance, the index.

Committed evidence lives under performance-tests/decision-api/evidence/. Each
experiment has a summary.json that names the raw files it was derived from
(by size and SHA-256), the measurement code (by the commit it ran at) and the
derived files committed next to it. validate_evidence.py checks all three.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE_ROOT = ROOT / "performance-tests" / "decision-api" / "evidence"
# What every experiment here can claim: a before/after comparison on one local
# machine. Nothing in this directory is a production measurement.
CLAIM_SCOPE = "local_single_node_before_after_only"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_record(path: Path, *, root: Path) -> dict[str, object]:
    """A raw file, identified so a local copy can be checked against the evidence."""
    return {
        "path": path.relative_to(root).as_posix(),
        "bytes": path.stat().st_size,
        "sha256": sha256(path),
    }


def derived_record(path: Path, *, directory: Path) -> dict[str, str]:
    """A committed file derived from the raw measurements."""
    return {"path": path.relative_to(directory).as_posix(), "sha256": sha256(path)}


def blob_sha256(commit: str, path: str, *, root: Path = ROOT) -> str | None:
    """SHA-256 of a file as it was at a commit, or None if this clone lacks it."""
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"{commit}:{path}"], capture_output=True, check=False
    )
    if result.returncode != 0:
        return None
    return hashlib.sha256(result.stdout).hexdigest()


def code_records(paths: list[str], commit: str, *, root: Path = ROOT) -> list[dict[str, str]]:
    """The measurement code as it was at the commit the measurement ran at."""
    records = []
    for path in paths:
        digest = blob_sha256(commit, path, root=root)
        if digest is None:
            raise ValueError(f"{path} does not exist at {commit}")
        records.append({"path": path, "sha256AtMeasurement": digest})
    return records


def write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def update_index(evidence_root: Path, summary: dict, *, generated_at: str) -> None:
    """Add or replace one experiment's entry in experiment-index.json."""
    index_path = evidence_root / "experiment-index.json"
    entries = []
    if index_path.exists():
        entries = json.loads(index_path.read_text(encoding="utf-8"))["experiments"]
    entry = {
        "id": summary["id"],
        "experimentVersion": summary["experimentVersion"],
        "status": summary["status"],
        "claimScope": summary["claimScope"],
        "summary": f"experiments/{summary['id']}/summary.json",
        "report": f"experiments/{summary['id']}/report.md",
    }
    entries = [existing for existing in entries if existing["id"] != entry["id"]] + [entry]
    status_counts: dict[str, int] = {}
    for existing in entries:
        status_counts[existing["status"]] = status_counts.get(existing["status"], 0) + 1
    write_json(
        index_path,
        {
            "schemaVersion": 1,
            "generatedAt": generated_at,
            "experimentCount": len(entries),
            "statusCounts": status_counts,
            "experiments": entries,
        },
    )
