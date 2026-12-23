"""Next-loop preparations and the conflicts their unique constraints raise."""

from __future__ import annotations

import json
from typing import Any, Mapping, cast

from psycopg import errors
from psycopg.types.json import Jsonb

from app.decision.repositories.executor import (
    PostgresExecutor,
    _require_non_blank_string,
)
from app.decision.repositories.records import (
    NextLoopPreparationRecord,
    NextLoopPreparationStatusValue,
    NextLoopPreparationWrite,
)


class NextLoopPreparationConflictError(Exception):
    def __init__(self, constraint_name: str | None) -> None:
        self.constraint_name = constraint_name
        detail = constraint_name or "unknown constraint"
        super().__init__(f"next-loop preparation unique conflict: {detail}")


class NextLoopPreparationRepository:
    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def get_active_by_source_run(
        self,
        source_promotion_run_id: str,
    ) -> NextLoopPreparationRecord | None:
        _require_non_blank_string(
            source_promotion_run_id,
            field_name="source_promotion_run_id",
        )
        row = self._db.fetchone(
            """
            SELECT
                next_loop_preparation_id,
                source_promotion_run_id,
                analysis_id,
                generation_id,
                attempt_no,
                failed_segment_ids_json,
                failed_ad_experiment_ids_json,
                source_evaluation_ids_json,
                status,
                activated_promotion_run_id,
                created_at,
                updated_at
            FROM next_loop_preparations
            WHERE source_promotion_run_id = %s
              AND status = 'awaiting_content_approval'
            ORDER BY attempt_no DESC
            LIMIT 1
            FOR UPDATE
            """,
            (source_promotion_run_id,),
        )
        return _next_loop_preparation_record_or_none(row)

    def get_by_id(
        self,
        next_loop_preparation_id: str,
    ) -> NextLoopPreparationRecord | None:
        _require_non_blank_string(
            next_loop_preparation_id,
            field_name="next_loop_preparation_id",
        )
        row = self._db.fetchone(
            """
            SELECT
                next_loop_preparation_id,
                source_promotion_run_id,
                analysis_id,
                generation_id,
                attempt_no,
                failed_segment_ids_json,
                failed_ad_experiment_ids_json,
                source_evaluation_ids_json,
                status,
                activated_promotion_run_id,
                created_at,
                updated_at
            FROM next_loop_preparations
            WHERE next_loop_preparation_id = %s
            """,
            (next_loop_preparation_id,),
        )
        return _next_loop_preparation_record_or_none(row)

    def get_by_id_for_update(
        self,
        next_loop_preparation_id: str,
    ) -> NextLoopPreparationRecord | None:
        _require_non_blank_string(
            next_loop_preparation_id,
            field_name="next_loop_preparation_id",
        )
        row = self._db.fetchone(
            """
            SELECT
                next_loop_preparation_id,
                source_promotion_run_id,
                analysis_id,
                generation_id,
                attempt_no,
                failed_segment_ids_json,
                failed_ad_experiment_ids_json,
                source_evaluation_ids_json,
                status,
                activated_promotion_run_id,
                created_at,
                updated_at
            FROM next_loop_preparations
            WHERE next_loop_preparation_id = %s
            FOR UPDATE
            """,
            (next_loop_preparation_id,),
        )
        return _next_loop_preparation_record_or_none(row)

    def get_next_attempt_no(self, source_promotion_run_id: str) -> int:
        _require_non_blank_string(
            source_promotion_run_id,
            field_name="source_promotion_run_id",
        )
        row = self._db.fetchone(
            """
            SELECT COALESCE(MAX(attempt_no), 0) + 1 AS next_attempt_no
            FROM next_loop_preparations
            WHERE source_promotion_run_id = %s
            """,
            (source_promotion_run_id,),
        )
        if row is None:
            return 1
        return int(row["next_attempt_no"])

    def insert(
        self,
        preparation: NextLoopPreparationWrite,
    ) -> NextLoopPreparationRecord:
        _require_non_blank_string(
            preparation.next_loop_preparation_id,
            field_name="next_loop_preparation_id",
        )
        _require_non_blank_string(
            preparation.source_promotion_run_id,
            field_name="source_promotion_run_id",
        )
        _require_non_blank_string(
            preparation.analysis_id,
            field_name="analysis_id",
        )
        _require_non_blank_string(
            preparation.generation_id,
            field_name="generation_id",
        )
        if preparation.attempt_no < 1:
            raise ValueError("attempt_no must be at least 1")
        failed_segment_ids = _normalize_id_set(
            preparation.failed_segment_ids_json,
            field_name="failed_segment_ids_json",
        )
        failed_ad_experiment_ids = _normalize_id_set(
            preparation.failed_ad_experiment_ids_json,
            field_name="failed_ad_experiment_ids_json",
        )
        source_evaluation_ids = _normalize_id_set(
            preparation.source_evaluation_ids_json,
            field_name="source_evaluation_ids_json",
        )
        try:
            row = self._db.fetchone(
                """
                INSERT INTO next_loop_preparations (
                    next_loop_preparation_id,
                    source_promotion_run_id,
                    analysis_id,
                    generation_id,
                    attempt_no,
                    failed_segment_ids_json,
                    failed_ad_experiment_ids_json,
                    source_evaluation_ids_json,
                    status,
                    activated_promotion_run_id
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    'awaiting_content_approval', NULL
                )
                RETURNING
                    next_loop_preparation_id,
                    source_promotion_run_id,
                    analysis_id,
                    generation_id,
                    attempt_no,
                    failed_segment_ids_json,
                    failed_ad_experiment_ids_json,
                    source_evaluation_ids_json,
                    status,
                    activated_promotion_run_id,
                    created_at,
                    updated_at
                """,
                (
                    preparation.next_loop_preparation_id,
                    preparation.source_promotion_run_id,
                    preparation.analysis_id,
                    preparation.generation_id,
                    preparation.attempt_no,
                    Jsonb(list(failed_segment_ids)),
                    Jsonb(list(failed_ad_experiment_ids)),
                    Jsonb(list(source_evaluation_ids)),
                ),
            )
        except errors.UniqueViolation as exc:
            raise _next_loop_preparation_conflict(exc) from exc
        if row is None:
            raise RuntimeError("next-loop preparation insert returned no row")
        return _next_loop_preparation_record(row)

    def mark_rejected(
        self,
        next_loop_preparation_id: str,
    ) -> NextLoopPreparationRecord | None:
        _require_non_blank_string(
            next_loop_preparation_id,
            field_name="next_loop_preparation_id",
        )
        row = self._db.fetchone(
            """
            UPDATE next_loop_preparations
            SET status = 'rejected',
                updated_at = now()
            WHERE next_loop_preparation_id = %s
              AND status = 'awaiting_content_approval'
            RETURNING
                next_loop_preparation_id,
                source_promotion_run_id,
                analysis_id,
                generation_id,
                attempt_no,
                failed_segment_ids_json,
                failed_ad_experiment_ids_json,
                source_evaluation_ids_json,
                status,
                activated_promotion_run_id,
                created_at,
                updated_at
            """,
            (next_loop_preparation_id,),
        )
        return _next_loop_preparation_record_or_none(row)

    def mark_activated(
        self,
        *,
        next_loop_preparation_id: str,
        activated_promotion_run_id: str,
    ) -> NextLoopPreparationRecord | None:
        _require_non_blank_string(
            next_loop_preparation_id,
            field_name="next_loop_preparation_id",
        )
        _require_non_blank_string(
            activated_promotion_run_id,
            field_name="activated_promotion_run_id",
        )
        try:
            row = self._db.fetchone(
                """
                UPDATE next_loop_preparations
                SET status = 'activated',
                    activated_promotion_run_id = %s,
                    updated_at = now()
                WHERE next_loop_preparation_id = %s
                  AND status = 'awaiting_content_approval'
                RETURNING
                    next_loop_preparation_id,
                    source_promotion_run_id,
                    analysis_id,
                    generation_id,
                    attempt_no,
                    failed_segment_ids_json,
                    failed_ad_experiment_ids_json,
                    source_evaluation_ids_json,
                    status,
                    activated_promotion_run_id,
                    created_at,
                    updated_at
                """,
                (activated_promotion_run_id, next_loop_preparation_id),
            )
        except errors.UniqueViolation as exc:
            conflict = _next_loop_preparation_conflict(exc)
            if (
                conflict.constraint_name
                == "uq_next_loop_preparations_activated_run"
            ):
                raise conflict from exc
            raise
        return _next_loop_preparation_record_or_none(row)


def _next_loop_preparation_record_or_none(
    row: Mapping[str, Any] | None,
) -> NextLoopPreparationRecord | None:
    if row is None:
        return None
    return _next_loop_preparation_record(row)


def _next_loop_preparation_record(
    row: Mapping[str, Any],
) -> NextLoopPreparationRecord:
    return NextLoopPreparationRecord(
        next_loop_preparation_id=str(row["next_loop_preparation_id"]),
        source_promotion_run_id=str(row["source_promotion_run_id"]),
        analysis_id=str(row["analysis_id"]),
        generation_id=str(row["generation_id"]),
        attempt_no=int(row["attempt_no"]),
        failed_segment_ids_json=_normalize_id_set(
            row["failed_segment_ids_json"],
            field_name="failed_segment_ids_json",
        ),
        failed_ad_experiment_ids_json=_normalize_id_set(
            row["failed_ad_experiment_ids_json"],
            field_name="failed_ad_experiment_ids_json",
        ),
        source_evaluation_ids_json=_normalize_id_set(
            row["source_evaluation_ids_json"],
            field_name="source_evaluation_ids_json",
        ),
        status=_next_loop_preparation_status(row["status"]),
        activated_promotion_run_id=row["activated_promotion_run_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _next_loop_preparation_status(value: Any) -> NextLoopPreparationStatusValue:
    allowed_statuses = {
        "awaiting_content_approval",
        "rejected",
        "activated",
    }
    if not isinstance(value, str) or value not in allowed_statuses:
        raise ValueError("status must be a valid next-loop preparation status")
    return cast(NextLoopPreparationStatusValue, value)


def _normalize_id_set(value: Any, *, field_name: str) -> tuple[str, ...]:
    decoded = value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field_name} must be a JSON array") from exc
    if not isinstance(decoded, (list, tuple)):
        raise ValueError(f"{field_name} must be an array")
    if not decoded:
        raise ValueError(f"{field_name} must not be empty")
    if any(not isinstance(item, str) or not item.strip() for item in decoded):
        raise ValueError(f"{field_name} must contain non-empty string IDs")
    return tuple(sorted(set(decoded)))


def _next_loop_preparation_conflict(
    exc: errors.UniqueViolation,
) -> NextLoopPreparationConflictError:
    constraint_name = getattr(getattr(exc, "diag", None), "constraint_name", None)
    return NextLoopPreparationConflictError(constraint_name)
