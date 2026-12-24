"""Promotions, their analyses and their approved target segments."""

from __future__ import annotations

from typing import Any, Sequence

from app.decision.repositories.executor import PostgresExecutor
from app.decision.repositories.records import (
    PromotionAnalysisRecord,
    PromotionRecord,
    PromotionTargetSegmentRecord,
)


class PromotionRepository:
    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def get_by_id(self, promotion_id: str) -> PromotionRecord | None:
        row = self._db.fetchone(
            """
            SELECT
                project_id,
                campaign_id,
                promotion_id,
                channel,
                goal_metric,
                goal_target_value,
                goal_basis,
                min_sample_size,
                max_loop_count
            FROM promotions
            WHERE promotion_id = %s
            """,
            (promotion_id,),
        )
        if row is None:
            return None
        return PromotionRecord(**row)


class PromotionAnalysisRepository:
    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def get_by_id(self, analysis_id: str) -> PromotionAnalysisRecord | None:
        row = self._db.fetchone(
            """
            SELECT
                analysis_id,
                project_id,
                campaign_id,
                promotion_id,
                focus_segment_ids_json,
                operator_instruction,
                input_snapshot_json,
                profile_summary_json,
                output_json,
                status
            FROM promotion_analyses
            WHERE analysis_id = %s
            """,
            (analysis_id,),
        )
        if row is None:
            return None
        return PromotionAnalysisRecord(**row)

    def get_latest_completed_for_promotion(
        self,
        promotion_id: str,
    ) -> PromotionAnalysisRecord | None:
        row = self._db.fetchone(
            """
            SELECT
                analysis_id,
                project_id,
                campaign_id,
                promotion_id,
                focus_segment_ids_json,
                operator_instruction,
                input_snapshot_json,
                profile_summary_json,
                output_json,
                status
            FROM promotion_analyses
            WHERE promotion_id = %s
              AND status = 'completed'
            ORDER BY updated_at DESC, created_at DESC, analysis_id DESC
            LIMIT 1
            """,
            (promotion_id,),
        )
        if row is None:
            return None
        return PromotionAnalysisRecord(**row)


class PromotionTargetSegmentRepository:
    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def list_for_analysis(
        self,
        analysis_id: str,
    ) -> list[PromotionTargetSegmentRecord]:
        rows = self._db.fetchall(
            """
            SELECT
                target.analysis_id,
                target.project_id,
                target.campaign_id,
                target.promotion_id,
                target.segment_id,
                target.segment_name,
                target.segment_vector_id,
                target.rule_json,
                target.profile_json,
                target.content_brief_json,
                target.data_evidence_json,
                target.estimated_size,
                target.priority,
                target.status,
                snapshot.source_snapshot_id AS source_audience_snapshot_id,
                target.audience_snapshot_id,
                target.allocation_plan_id,
                target.audience_reservation_state,
                snapshot.status AS audience_snapshot_status,
                snapshot.audience_status,
                snapshot.final_user_count AS audience_final_user_count,
                snapshot.schema_version AS audience_schema_version,
                snapshot.vector_version AS audience_vector_version,
                snapshot.manifest_hash AS audience_manifest_hash,
                snapshot.calibration_version AS audience_calibration_version,
                snapshot.calibration_hash AS audience_calibration_hash,
                snapshot.audience_resolution_contract,
                snapshot.segment_audience_spec_hash
                    AS audience_segment_spec_hash,
                snapshot.query_vector_hash AS audience_query_vector_hash,
                snapshot.query_compiler_version
                    AS audience_query_compiler_version,
                snapshot.query_compiler_hash AS audience_query_compiler_hash,
                snapshot.score_threshold AS audience_score_threshold,
                snapshot.metadata_json AS audience_metadata_json,
                generation.status AS audience_generation_status,
                snapshot.project_id = target.project_id
                    AND snapshot.campaign_id = target.campaign_id
                    AND snapshot.promotion_id = target.promotion_id
                    AND snapshot.segment_id = target.segment_id
                    AS audience_identity_matches,
                (SELECT count(*)
                 FROM segment_audience_members AS member
                 WHERE member.snapshot_id = snapshot.snapshot_id)
                    AS audience_actual_member_count
            FROM promotion_target_segments AS target
            LEFT JOIN segment_audience_snapshots AS snapshot
              ON snapshot.snapshot_id = target.audience_snapshot_id
            LEFT JOIN user_behavior_vector_search_generations AS generation
              ON generation.vector_generation_id = snapshot.vector_generation_id
            WHERE target.analysis_id = %s
            ORDER BY target.id ASC
            """,
            (analysis_id,),
        )
        return [PromotionTargetSegmentRecord(**row) for row in rows]

    def list_approved_for_analysis(
        self,
        analysis_id: str,
        segment_ids: Sequence[str] | None = None,
    ) -> list[PromotionTargetSegmentRecord]:
        segment_filter = ""
        params: Sequence[Any] = (analysis_id,)
        if segment_ids is not None:
            segment_filter = "AND target.segment_id = ANY(%s)"
            params = (analysis_id, list(segment_ids))
        rows = self._db.fetchall(
            f"""
            SELECT
                target.analysis_id,
                target.project_id,
                target.campaign_id,
                target.promotion_id,
                target.segment_id,
                target.segment_name,
                target.segment_vector_id,
                target.rule_json,
                target.profile_json,
                target.content_brief_json,
                target.data_evidence_json,
                target.estimated_size,
                target.priority,
                target.status,
                snapshot.source_snapshot_id AS source_audience_snapshot_id,
                target.audience_snapshot_id,
                target.allocation_plan_id,
                target.audience_reservation_state,
                snapshot.status AS audience_snapshot_status,
                snapshot.audience_status,
                snapshot.final_user_count AS audience_final_user_count,
                snapshot.schema_version AS audience_schema_version,
                snapshot.vector_version AS audience_vector_version,
                snapshot.manifest_hash AS audience_manifest_hash,
                snapshot.calibration_version AS audience_calibration_version,
                snapshot.calibration_hash AS audience_calibration_hash,
                snapshot.audience_resolution_contract,
                snapshot.segment_audience_spec_hash
                    AS audience_segment_spec_hash,
                snapshot.query_vector_hash AS audience_query_vector_hash,
                snapshot.query_compiler_version
                    AS audience_query_compiler_version,
                snapshot.query_compiler_hash AS audience_query_compiler_hash,
                snapshot.score_threshold AS audience_score_threshold,
                snapshot.metadata_json AS audience_metadata_json,
                generation.status AS audience_generation_status,
                snapshot.project_id = target.project_id
                    AND snapshot.campaign_id = target.campaign_id
                    AND snapshot.promotion_id = target.promotion_id
                    AND snapshot.segment_id = target.segment_id
                    AS audience_identity_matches,
                (SELECT count(*)
                 FROM segment_audience_members AS member
                 WHERE member.snapshot_id = snapshot.snapshot_id)
                    AS audience_actual_member_count
            FROM promotion_target_segments AS target
            LEFT JOIN segment_audience_snapshots AS snapshot
              ON snapshot.snapshot_id = target.audience_snapshot_id
            LEFT JOIN user_behavior_vector_search_generations AS generation
              ON generation.vector_generation_id = snapshot.vector_generation_id
            WHERE target.analysis_id = %s
              AND target.status = 'approved'
              {segment_filter}
            ORDER BY target.id ASC
            """,
            params,
        )
        return [PromotionTargetSegmentRecord(**row) for row in rows]

    def transition_status(
        self,
        *,
        analysis_id: str,
        segment_id: str,
        expected_status: str,
        next_status: str,
    ) -> bool:
        row = self._db.fetchone(
            """
            UPDATE promotion_target_segments
            SET status = %s
            WHERE analysis_id = %s
              AND segment_id = %s
              AND status = %s
            RETURNING status
            """,
            (next_status, analysis_id, segment_id, expected_status),
        )
        return row is not None
