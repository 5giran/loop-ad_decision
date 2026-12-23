"""Rows the repositories read and write, as immutable values."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar, Literal, Mapping, NamedTuple, Sequence


NextLoopPreparationStatusValue = Literal[
    "awaiting_content_approval",
    "rejected",
    "activated",
]


@dataclass(frozen=True)
class PromotionRecord:
    project_id: str
    campaign_id: str
    promotion_id: str
    channel: str
    goal_metric: str
    goal_target_value: Decimal
    goal_basis: str
    min_sample_size: int
    max_loop_count: int


@dataclass(frozen=True)
class PromotionAnalysisRecord:
    analysis_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    focus_segment_ids_json: Sequence[str] | None
    operator_instruction: str | None
    input_snapshot_json: Mapping[str, Any]
    profile_summary_json: Mapping[str, Any]
    output_json: Mapping[str, Any] | None
    status: str


@dataclass(frozen=True)
class PromotionTargetSegmentRecord:
    analysis_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    segment_id: str
    segment_name: str
    segment_vector_id: str | None
    rule_json: Mapping[str, Any]
    profile_json: Mapping[str, Any]
    content_brief_json: Mapping[str, Any]
    data_evidence_json: Mapping[str, Any]
    estimated_size: int
    priority: str | None
    status: str
    source_audience_snapshot_id: str | None = None
    audience_snapshot_id: str | None = None
    allocation_plan_id: str | None = None
    audience_reservation_state: str | None = None
    audience_snapshot_status: str | None = None
    audience_status: str | None = None
    audience_final_user_count: int | None = None
    audience_actual_member_count: int | None = None
    audience_generation_status: str | None = None
    audience_identity_matches: bool | None = None
    audience_schema_version: str | None = None
    audience_vector_version: str | None = None
    audience_manifest_hash: str | None = None
    audience_calibration_version: str | None = None
    audience_calibration_hash: str | None = None
    audience_resolution_contract: str | None = None
    audience_segment_spec_hash: str | None = None
    audience_query_vector_hash: str | None = None
    audience_query_compiler_version: str | None = None
    audience_query_compiler_hash: str | None = None
    audience_score_threshold: Decimal | None = None
    audience_metadata_json: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class GenerationRunRecord:
    generation_id: str
    analysis_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    content_option_count: int
    operator_instruction: str | None
    input_json: Mapping[str, Any]
    output_json: Mapping[str, Any] | None
    generation_report_json: Mapping[str, Any]
    status: str


@dataclass(frozen=True)
class NextLoopGenerationAttemptRecord:
    generation_id: str
    analysis_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    content_option_count: int
    operator_instruction: str | None
    input_json: Mapping[str, Any]
    status: str
    analysis_input_snapshot_json: Mapping[str, Any] | None
    preparation_analysis_id: str | None = None
    preparation_attempt_no: int | None = None
    preparation_status: str | None = None


@dataclass(frozen=True)
class ContentCandidateRecord:
    content_id: str
    content_option_id: str
    generation_id: str
    analysis_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    segment_id: str
    channel: str
    status: str


@dataclass(frozen=True)
class PromotionRunRecord:
    promotion_run_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    analysis_id: str
    generation_id: str
    loop_count: int
    status: str
    goal_snapshot_json: Mapping[str, Any]
    segment_scope_json: Sequence[str]
    segment_scope_fingerprint: str


@dataclass(frozen=True)
class PromotionRunWrite:
    promotion_run_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    analysis_id: str
    generation_id: str
    loop_count: int
    status: str
    goal_snapshot_json: Mapping[str, Any]
    segment_scope_json: Sequence[str]
    segment_scope_fingerprint: str


@dataclass(frozen=True)
class AdExperimentRecord:
    ad_experiment_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    promotion_run_id: str
    analysis_id: str
    generation_id: str
    segment_id: str
    segment_name: str | None
    content_id: str
    content_option_id: str
    channel: str
    loop_count: int
    status: str
    goal_metric: str
    goal_target_value: Decimal
    goal_basis: str
    parent_ad_experiment_id: str | None = None
    source_evaluation_id: str | None = None


@dataclass(frozen=True)
class AdExperimentWrite:
    ad_experiment_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    promotion_run_id: str
    analysis_id: str
    generation_id: str
    segment_id: str
    segment_name: str | None
    content_id: str
    content_option_id: str
    channel: str
    loop_count: int
    status: str
    goal_metric: str
    goal_target_value: Decimal
    goal_basis: str
    parent_ad_experiment_id: str | None = None
    source_evaluation_id: str | None = None


@dataclass(frozen=True)
class SegmentVectorRecord:
    segment_vector_id: str
    project_id: str
    promotion_id: str | None
    promotion_run_id: str | None
    analysis_id: str | None
    segment_id: str
    vector_dim: int
    vector_values: Any
    vector_version: str
    source: str
    embedding: Any | None = None


@dataclass(frozen=True)
class UserBehaviorVectorRecord:
    project_id: str
    user_id: str
    vector_dim: int
    vector_values: list[float]
    vector_version: str
    source: str


class EvaluationFunnelRecord(NamedTuple):
    response_count: int
    hotel_search_count: int
    hotel_detail_view_count: int
    booking_start_count: int
    booking_complete_count: int
    fixture_response_count: int = 0


class MetricCountRecord(NamedTuple):
    numerator_count: int
    denominator_count: int
    funnel: EvaluationFunnelRecord | None = None


class BookingIntentCohortRecord(NamedTuple):
    ad_click_count: int
    repeat_view_user_count: int
    repeat_view_booking_count: int
    comparison_user_count: int
    comparison_booking_count: int
    booking_abandon_user_count: int
    booking_complete_user_count: int
    booking_abandon_median_revenue: Decimal | None
    booking_complete_median_revenue: Decimal | None
    high_price_booking_start_user_count: int = 0
    high_price_booking_abandon_user_count: int = 0
    high_price_booking_complete_user_count: int = 0
    booking_abandon_median_nightly_price: Decimal | None = None
    booking_complete_median_nightly_price: Decimal | None = None


@dataclass(frozen=True)
class UserSegmentAssignmentWrite:
    project_id: str
    promotion_run_id: str
    user_id: str
    segment_id: str
    ad_experiment_id: str
    content_id: str
    content_option_id: str
    similarity_score: Decimal | None
    fallback: bool
    fallback_reason: str | None
    assignment_source: str
    assigned_at: datetime
    expires_at: datetime | None
    segment_assignment_execution_id: str | None = None


@dataclass(frozen=True)
class UserSegmentAssignmentInsertRecord:
    user_id: str
    segment_id: str
    fallback: bool
    fallback_reason: str | None
    similarity_score: Decimal | None


@dataclass(frozen=True)
class UserSegmentAssignmentSourceRecord:
    user_id: str
    segment_id: str
    ad_experiment_id: str
    similarity_score: Decimal | None


@dataclass(frozen=True)
class PromotionEvaluationWrite:
    evaluation_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    promotion_run_id: str
    ad_experiment_id: str | None
    segment_id: str | None
    content_id: str | None
    content_option_id: str | None
    metric: str
    target_value: Decimal
    actual_value: Decimal
    numerator_count: int
    denominator_count: int
    sample_size: int
    basis: str
    status: str
    feedback: str | None
    next_loop_required: bool
    result_json: Mapping[str, Any]


@dataclass(frozen=True)
class PromotionEvaluationRecord:
    evaluation_id: str
    project_id: str
    campaign_id: str
    promotion_id: str
    promotion_run_id: str
    ad_experiment_id: str | None
    segment_id: str | None
    content_id: str | None
    content_option_id: str | None
    metric: str
    target_value: Decimal
    actual_value: Decimal
    numerator_count: int
    denominator_count: int
    sample_size: int
    basis: str
    status: str
    feedback: str | None
    next_loop_required: bool
    result_json: Mapping[str, Any]


@dataclass(frozen=True)
class NextLoopPreparationRecord:
    next_loop_preparation_id: str
    source_promotion_run_id: str
    analysis_id: str
    generation_id: str
    attempt_no: int
    failed_segment_ids_json: tuple[str, ...]
    failed_ad_experiment_ids_json: tuple[str, ...]
    source_evaluation_ids_json: tuple[str, ...]
    status: NextLoopPreparationStatusValue
    activated_promotion_run_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class NextLoopPreparationWrite:
    status: ClassVar[Literal["awaiting_content_approval"]] = (
        "awaiting_content_approval"
    )
    next_loop_preparation_id: str
    source_promotion_run_id: str
    analysis_id: str
    generation_id: str
    attempt_no: int
    failed_segment_ids_json: tuple[str, ...]
    failed_ad_experiment_ids_json: tuple[str, ...]
    source_evaluation_ids_json: tuple[str, ...]
