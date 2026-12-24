"""What each service needs from a repository, as structural types."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, Sequence

from app.decision.repositories.records import (
    AdExperimentRecord,
    AdExperimentWrite,
    BookingIntentCohortRecord,
    ContentCandidateRecord,
    GenerationRunRecord,
    MetricCountRecord,
    NextLoopGenerationAttemptRecord,
    NextLoopPreparationRecord,
    NextLoopPreparationWrite,
    PromotionAnalysisRecord,
    PromotionEvaluationRecord,
    PromotionEvaluationWrite,
    PromotionRecord,
    PromotionRunRecord,
    PromotionRunWrite,
    PromotionTargetSegmentRecord,
    SegmentVectorRecord,
    UserBehaviorVectorRecord,
    UserSegmentAssignmentInsertRecord,
    UserSegmentAssignmentSourceRecord,
    UserSegmentAssignmentWrite,
)


class PromotionReader(Protocol):
    def get_by_id(self, promotion_id: str) -> PromotionRecord | None:
        ...


class PromotionAnalysisReader(Protocol):
    def get_by_id(self, analysis_id: str) -> PromotionAnalysisRecord | None:
        ...

    def get_latest_completed_for_promotion(
        self,
        promotion_id: str,
    ) -> PromotionAnalysisRecord | None:
        ...


class PromotionTargetSegmentReader(Protocol):
    def list_for_analysis(
        self,
        analysis_id: str,
    ) -> list[PromotionTargetSegmentRecord]:
        ...

    def list_approved_for_analysis(
        self,
        analysis_id: str,
        segment_ids: Sequence[str] | None = None,
    ) -> list[PromotionTargetSegmentRecord]:
        ...

    def transition_status(
        self,
        *,
        analysis_id: str,
        segment_id: str,
        expected_status: str,
        next_status: str,
    ) -> bool:
        ...


class GenerationRunReader(Protocol):
    def get_by_id(self, generation_id: str) -> GenerationRunRecord | None:
        ...

    def list_next_loop_generation_attempts(
        self,
        source_promotion_run_id: str,
    ) -> list[NextLoopGenerationAttemptRecord]:
        ...

    def get_latest_completed_for_promotion(
        self,
        promotion_id: str,
    ) -> GenerationRunRecord | None:
        ...


class ContentCandidateReader(Protocol):
    def list_approved_or_active_for_generation(
        self,
        generation_id: str,
    ) -> list[ContentCandidateRecord]:
        ...


class PromotionRunWriter(Protocol):
    def lock_activation_scope(
        self,
        *,
        project_id: str,
        promotion_id: str,
        analysis_id: str,
        generation_id: str,
        segment_scope_fingerprint: str,
        loop_count: int,
    ) -> None:
        ...

    def insert_if_absent(self, run: PromotionRunWrite) -> bool:
        ...

    def get_by_id(self, promotion_run_id: str) -> PromotionRunRecord | None:
        ...

    def get_by_id_for_update(
        self,
        promotion_run_id: str,
    ) -> PromotionRunRecord | None:
        ...

    def get_by_scope(
        self,
        *,
        project_id: str,
        promotion_id: str,
        analysis_id: str,
        generation_id: str,
        segment_scope_fingerprint: str,
        loop_count: int,
    ) -> PromotionRunRecord | None:
        ...

    def update_status(self, *, promotion_run_id: str, status: str) -> None:
        ...


class AdExperimentReader(Protocol):
    def list_by_run(self, promotion_run_id: str) -> list[AdExperimentRecord]:
        ...


class AdExperimentWriter(AdExperimentReader, Protocol):
    def get_by_id(self, ad_experiment_id: str) -> AdExperimentRecord | None:
        ...

    def insert_many(self, experiments: Sequence[AdExperimentWrite]) -> None:
        ...

    def exists_for_run_segment(
        self,
        *,
        promotion_run_id: str,
        segment_id: str,
    ) -> bool:
        ...

    def update_status(self, *, ad_experiment_id: str, status: str) -> None:
        ...


class SegmentVectorReader(Protocol):
    def list_for_run_segments(
        self,
        *,
        project_id: str,
        promotion_id: str,
        analysis_id: str,
        segment_ids: Sequence[str],
        vector_version: str,
    ) -> list[SegmentVectorRecord]:
        ...

    def configure_ann_search(self) -> None:
        ...

    def list_ann_candidates(
        self,
        *,
        project_id: str,
        promotion_id: str,
        analysis_id: str,
        segment_vector_ids: Sequence[str],
        vector_version: str,
        query_vector: Sequence[float],
        limit: int,
    ) -> list[SegmentVectorRecord]:
        ...

    def list_ann_candidates_for_users(
        self,
        *,
        project_id: str,
        promotion_id: str,
        analysis_id: str,
        segment_vector_ids: Sequence[str],
        vector_version: str,
        user_ids: Sequence[str],
        query_vectors: Sequence[Sequence[float]],
        limit: int,
    ) -> dict[str, list[SegmentVectorRecord]]:
        ...


class UserBehaviorVectorReader(Protocol):
    def list_by_user_ids(
        self,
        *,
        project_id: str,
        user_ids: Sequence[str],
        vector_version: str,
        source: str | None = None,
    ) -> list[UserBehaviorVectorRecord]:
        ...

    def list_for_project(
        self,
        *,
        project_id: str,
        vector_version: str,
        limit: int,
        source: str | None = None,
        after_user_id: str | None = None,
    ) -> list[UserBehaviorVectorRecord]:
        ...


class UserSegmentAssignmentWriter(Protocol):
    def list_source_page(
        self,
        *,
        promotion_run_id: str,
        ad_experiment_ids: Sequence[str],
        after_user_id: str | None,
        limit: int,
    ) -> list[UserSegmentAssignmentSourceRecord]:
        ...

    def list_existing_user_ids(
        self,
        *,
        promotion_run_id: str,
        user_ids: Sequence[str],
    ) -> set[str]:
        ...

    def insert_many(
        self,
        assignments: Sequence[UserSegmentAssignmentWrite],
    ) -> list[UserSegmentAssignmentInsertRecord]:
        ...


class PromotionEvaluationWriter(Protocol):
    def insert(self, evaluation: PromotionEvaluationWrite) -> None:
        ...

    def list_latest_by_run_ad_experiments(
        self,
        promotion_run_id: str,
    ) -> list[PromotionEvaluationRecord]:
        ...


class NextLoopPreparationWriter(Protocol):
    def get_active_by_source_run(
        self,
        source_promotion_run_id: str,
    ) -> NextLoopPreparationRecord | None:
        ...

    def get_by_id(
        self,
        next_loop_preparation_id: str,
    ) -> NextLoopPreparationRecord | None:
        ...

    def get_by_id_for_update(
        self,
        next_loop_preparation_id: str,
    ) -> NextLoopPreparationRecord | None:
        ...

    def get_next_attempt_no(self, source_promotion_run_id: str) -> int:
        ...

    def insert(
        self,
        preparation: NextLoopPreparationWrite,
    ) -> NextLoopPreparationRecord:
        ...

    def mark_rejected(
        self,
        next_loop_preparation_id: str,
    ) -> NextLoopPreparationRecord | None:
        ...

    def mark_activated(
        self,
        *,
        next_loop_preparation_id: str,
        activated_promotion_run_id: str,
    ) -> NextLoopPreparationRecord | None:
        ...


class EvaluationMetricReader(Protocol):
    def list_successful_user_ids(
        self,
        experiment: AdExperimentRecord,
        *,
        user_ids: Sequence[str],
        evaluation_cutoff_at: datetime,
    ) -> set[str]:
        ...

    def count_inflow_rate(
        self,
        experiment: AdExperimentRecord,
        *,
        evaluation_cutoff_at: datetime,
    ) -> MetricCountRecord:
        ...

    def count_booking_conversion_rate(
        self,
        experiment: AdExperimentRecord,
        *,
        evaluation_cutoff_at: datetime,
    ) -> MetricCountRecord:
        ...

    def analyze_booking_intent_cohorts(
        self,
        experiment: AdExperimentRecord,
        *,
        destination_ids: Sequence[str],
        evaluation_cutoff_at: datetime,
        lookback_days: int,
    ) -> BookingIntentCohortRecord:
        ...
