"""The names the rest of the code imports from ``app.decision.repositories``.

This list was written down from the single 3,143-line module before it was
split into a package, and the tests passed against that file first. A name
that stops being importable, or a new import of a name that was never
public, fails here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import app.decision.repositories as repositories

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

PUBLIC_NAMES = [
    "AdExperimentReader",
    "AdExperimentRecord",
    "AdExperimentRepository",
    "AdExperimentWrite",
    "AdExperimentWriter",
    "BookingIntentCohortRecord",
    "ClickHouseClient",
    "ContentCandidateReader",
    "ContentCandidateRecord",
    "ContentCandidateRepository",
    "EMAIL_CHANNEL",
    "EvaluationFunnelRecord",
    "EvaluationMetricReader",
    "EvaluationMetricRepository",
    "GenerationRunReader",
    "GenerationRunRecord",
    "GenerationRunRepository",
    "MetricCountRecord",
    "NextLoopGenerationAttemptRecord",
    "NextLoopPreparationConflictError",
    "NextLoopPreparationRecord",
    "NextLoopPreparationRepository",
    "NextLoopPreparationStatusValue",
    "NextLoopPreparationWrite",
    "NextLoopPreparationWriter",
    "PostgresExecutor",
    "PromotionAnalysisReader",
    "PromotionAnalysisRecord",
    "PromotionAnalysisRepository",
    "PromotionEvaluationRecord",
    "PromotionEvaluationRepository",
    "PromotionEvaluationWrite",
    "PromotionEvaluationWriter",
    "PromotionReader",
    "PromotionRecord",
    "PromotionRepository",
    "PromotionRunRecord",
    "PromotionRunRepository",
    "PromotionRunWrite",
    "PromotionRunWriter",
    "PromotionTargetSegmentReader",
    "PromotionTargetSegmentRecord",
    "PromotionTargetSegmentRepository",
    "PsycopgPostgresExecutor",
    "SegmentVectorReader",
    "SegmentVectorRecord",
    "SegmentVectorRepository",
    "UserBehaviorVectorReader",
    "UserBehaviorVectorRecord",
    "UserBehaviorVectorRepository",
    "UserSegmentAssignmentInsertRecord",
    "UserSegmentAssignmentRepository",
    "UserSegmentAssignmentSourceRecord",
    "UserSegmentAssignmentWrite",
    "UserSegmentAssignmentWriter",
]


def _names_imported_from_repositories() -> dict[str, set[str]]:
    imported: dict[str, set[str]] = {}
    for directory in ("app", "tests", "scripts", "tools", "performance-tests"):
        for path in sorted((REPOSITORY_ROOT / directory).rglob("*.py")):
            if "app/decision/repositories" in path.as_posix():
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "app.decision.repositories"
                ):
                    for alias in node.names:
                        imported.setdefault(alias.name, set()).add(
                            path.relative_to(REPOSITORY_ROOT).as_posix()
                        )
    return imported


def test_every_public_name_is_importable_from_the_package() -> None:
    missing = [name for name in PUBLIC_NAMES if not hasattr(repositories, name)]

    assert missing == []


def test_other_modules_import_only_the_public_names() -> None:
    imported = _names_imported_from_repositories()

    assert imported, "expected the scan to find the imports that exist today"
    unknown = {
        name: sorted(paths)
        for name, paths in imported.items()
        if name not in PUBLIC_NAMES
    }
    assert unknown == {}


def test_the_package_exports_exactly_the_public_names() -> None:
    assert sorted(getattr(repositories, "__all__", [])) == PUBLIC_NAMES
