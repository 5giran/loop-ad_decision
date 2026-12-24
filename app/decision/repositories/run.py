"""Promotion runs and the ad experiments created with them."""

from __future__ import annotations

import json
from typing import Sequence

from psycopg.types.json import Jsonb

from app.decision.repositories.executor import (
    PostgresExecutor,
    _require_non_blank_string,
)
from app.decision.repositories.records import (
    AdExperimentRecord,
    AdExperimentWrite,
    PromotionRunRecord,
    PromotionRunWrite,
)


class PromotionRunRepository:
    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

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
        identity_parts = (
            _require_non_blank_string(project_id, field_name="project_id"),
            _require_non_blank_string(promotion_id, field_name="promotion_id"),
            _require_non_blank_string(analysis_id, field_name="analysis_id"),
            _require_non_blank_string(generation_id, field_name="generation_id"),
            _require_non_blank_string(
                segment_scope_fingerprint,
                field_name="segment_scope_fingerprint",
            ),
        )
        if loop_count < 1:
            raise ValueError("loop_count must be at least 1")
        identity_key = json.dumps(
            [*identity_parts, loop_count],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self._db.execute(
            """
            SELECT pg_advisory_xact_lock(
                hashtext('promotion-run-activation-v1'),
                hashtext(%s)
            )
            """,
            (identity_key,),
        )

    def insert_if_absent(self, run: PromotionRunWrite) -> bool:
        row = self._db.fetchone(
            """
            INSERT INTO promotion_runs (
                promotion_run_id,
                project_id,
                campaign_id,
                promotion_id,
                analysis_id,
                generation_id,
                loop_count,
                status,
                goal_snapshot_json,
                segment_scope_json,
                segment_scope_fingerprint
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING promotion_run_id
            """,
            (
                run.promotion_run_id,
                run.project_id,
                run.campaign_id,
                run.promotion_id,
                run.analysis_id,
                run.generation_id,
                run.loop_count,
                run.status,
                run.goal_snapshot_json,
                Jsonb(list(run.segment_scope_json)),
                run.segment_scope_fingerprint,
            ),
        )
        return row is not None

    def get_by_id(self, promotion_run_id: str) -> PromotionRunRecord | None:
        row = self._db.fetchone(
            """
            SELECT
                promotion_run_id,
                project_id,
                campaign_id,
                promotion_id,
                analysis_id,
                generation_id,
                loop_count,
                status,
                goal_snapshot_json,
                segment_scope_json,
                segment_scope_fingerprint
            FROM promotion_runs
            WHERE promotion_run_id = %s
            """,
            (promotion_run_id,),
        )
        if row is None:
            return None
        return PromotionRunRecord(**row)

    def get_by_id_for_update(
        self,
        promotion_run_id: str,
    ) -> PromotionRunRecord | None:
        row = self._db.fetchone(
            """
            SELECT
                promotion_run_id,
                project_id,
                campaign_id,
                promotion_id,
                analysis_id,
                generation_id,
                loop_count,
                status,
                goal_snapshot_json,
                segment_scope_json,
                segment_scope_fingerprint
            FROM promotion_runs
            WHERE promotion_run_id = %s
            FOR UPDATE
            """,
            (promotion_run_id,),
        )
        if row is None:
            return None
        return PromotionRunRecord(**row)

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
        row = self._db.fetchone(
            """
            SELECT
                promotion_run_id,
                project_id,
                campaign_id,
                promotion_id,
                analysis_id,
                generation_id,
                loop_count,
                status,
                goal_snapshot_json,
                segment_scope_json,
                segment_scope_fingerprint
            FROM promotion_runs
            WHERE project_id = %s
              AND promotion_id = %s
              AND analysis_id = %s
              AND generation_id = %s
              AND segment_scope_fingerprint = %s
              AND loop_count = %s
            LIMIT 1
            """,
            (
                project_id,
                promotion_id,
                analysis_id,
                generation_id,
                segment_scope_fingerprint,
                loop_count,
            ),
        )
        if row is None:
            return None
        return PromotionRunRecord(**row)

    def update_status(self, *, promotion_run_id: str, status: str) -> None:
        self._db.execute(
            """
            UPDATE promotion_runs
            SET status = %s,
                updated_at = now()
            WHERE promotion_run_id = %s
            """,
            (status, promotion_run_id),
        )


class AdExperimentRepository:
    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def get_by_id(self, ad_experiment_id: str) -> AdExperimentRecord | None:
        row = self._db.fetchone(
            """
            SELECT
                ad_experiment_id,
                project_id,
                campaign_id,
                promotion_id,
                promotion_run_id,
                analysis_id,
                generation_id,
                segment_id,
                segment_name,
                content_id,
                content_option_id,
                parent_ad_experiment_id,
                source_evaluation_id,
                channel,
                loop_count,
                status,
                goal_metric,
                goal_target_value,
                goal_basis
            FROM ad_experiments
            WHERE ad_experiment_id = %s
            """,
            (ad_experiment_id,),
        )
        if row is None:
            return None
        return AdExperimentRecord(**row)

    def insert_many(self, experiments: Sequence[AdExperimentWrite]) -> None:
        for experiment in experiments:
            self._db.execute(
                """
                INSERT INTO ad_experiments (
                    ad_experiment_id,
                    project_id,
                    campaign_id,
                    promotion_id,
                    promotion_run_id,
                    analysis_id,
                    generation_id,
                    segment_id,
                    segment_name,
                    content_id,
                    content_option_id,
                    parent_ad_experiment_id,
                    source_evaluation_id,
                    channel,
                    loop_count,
                    status,
                    goal_metric,
                    goal_target_value,
                    goal_basis
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    experiment.ad_experiment_id,
                    experiment.project_id,
                    experiment.campaign_id,
                    experiment.promotion_id,
                    experiment.promotion_run_id,
                    experiment.analysis_id,
                    experiment.generation_id,
                    experiment.segment_id,
                    experiment.segment_name,
                    experiment.content_id,
                    experiment.content_option_id,
                    experiment.parent_ad_experiment_id,
                    experiment.source_evaluation_id,
                    experiment.channel,
                    experiment.loop_count,
                    experiment.status,
                    experiment.goal_metric,
                    experiment.goal_target_value,
                    experiment.goal_basis,
                ),
            )

    def list_by_run(self, promotion_run_id: str) -> list[AdExperimentRecord]:
        rows = self._db.fetchall(
            """
            SELECT
                ad_experiment_id,
                project_id,
                campaign_id,
                promotion_id,
                promotion_run_id,
                analysis_id,
                generation_id,
                segment_id,
                segment_name,
                content_id,
                content_option_id,
                parent_ad_experiment_id,
                source_evaluation_id,
                channel,
                loop_count,
                status,
                goal_metric,
                goal_target_value,
                goal_basis
            FROM ad_experiments
            WHERE promotion_run_id = %s
            ORDER BY segment_id ASC
            """,
            (promotion_run_id,),
        )
        return [AdExperimentRecord(**row) for row in rows]

    def exists_for_run_segment(
        self,
        *,
        promotion_run_id: str,
        segment_id: str,
    ) -> bool:
        row = self._db.fetchone(
            """
            SELECT 1
            FROM ad_experiments
            WHERE promotion_run_id = %s
              AND segment_id = %s
            LIMIT 1
            """,
            (promotion_run_id, segment_id),
        )
        return row is not None

    def update_status(self, *, ad_experiment_id: str, status: str) -> None:
        self._db.execute(
            """
            UPDATE ad_experiments
            SET status = %s,
                updated_at = now()
            WHERE ad_experiment_id = %s
            """,
            (status, ad_experiment_id),
        )
