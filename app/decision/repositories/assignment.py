"""Segment vectors, user behaviour vectors and user-to-segment assignments."""

from __future__ import annotations

import math
from typing import Any, Sequence, TypeVar

from app.decision.matcher import (
    HNSW_EF_SEARCH as DEFAULT_HNSW_EF_SEARCH,
    HNSW_MAX_SCAN_TUPLES as DEFAULT_HNSW_MAX_SCAN_TUPLES,
)
from app.decision.repositories.executor import (
    ClickHouseClient,
    PostgresExecutor,
    _clickhouse_rows,
    _clickhouse_value,
)
from app.decision.repositories.records import (
    SegmentVectorRecord,
    UserBehaviorVectorRecord,
    UserSegmentAssignmentInsertRecord,
    UserSegmentAssignmentSourceRecord,
    UserSegmentAssignmentWrite,
)


_T = TypeVar("_T")


class SegmentVectorRepository:
    VECTOR_DIM = 64
    HNSW_EF_SEARCH = DEFAULT_HNSW_EF_SEARCH
    HNSW_MAX_SCAN_TUPLES = DEFAULT_HNSW_MAX_SCAN_TUPLES

    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def configure_ann_search(self) -> None:
        self._db.execute(
            "SELECT set_config('hnsw.ef_search', %s, true)",
            (str(self.HNSW_EF_SEARCH),),
        )
        self._db.execute("SELECT set_config('hnsw.iterative_scan', 'strict_order', true)")
        self._db.execute(
            "SELECT set_config('hnsw.max_scan_tuples', %s, true)",
            (str(self.HNSW_MAX_SCAN_TUPLES),),
        )

    def list_for_run_segments(
        self,
        *,
        project_id: str,
        promotion_id: str,
        analysis_id: str,
        segment_ids: Sequence[str],
        vector_version: str,
    ) -> list[SegmentVectorRecord]:
        if not segment_ids:
            return []

        rows = self._db.fetchall(
            """
            SELECT
                segment_vector_id,
                project_id,
                promotion_id,
                promotion_run_id,
                analysis_id,
                segment_id,
                vector_dim,
                vector_values,
                vector_version,
                source,
                embedding::text AS embedding
            FROM segment_vectors
            WHERE project_id = %s
              AND promotion_id = %s
              AND analysis_id = %s
              AND segment_id = ANY(%s)
              AND vector_version = %s
              AND vector_dim = %s
            ORDER BY segment_id ASC, created_at DESC, segment_vector_id DESC
            """,
            (
                project_id,
                promotion_id,
                analysis_id,
                list(segment_ids),
                vector_version,
                self.VECTOR_DIM,
            ),
        )
        return [SegmentVectorRecord(**row) for row in rows]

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
        if not segment_vector_ids:
            return []

        vector_literal = _vector_literal(query_vector, self.VECTOR_DIM)
        rows = self._db.fetchall(
            """
            SELECT
                segment_vector_id,
                project_id,
                promotion_id,
                promotion_run_id,
                analysis_id,
                segment_id,
                vector_dim,
                vector_values,
                vector_version,
                source,
                embedding::text AS embedding
            FROM segment_vectors
            WHERE project_id = %s
              AND promotion_id = %s
              AND analysis_id = %s
              AND segment_vector_id = ANY(%s)
              AND vector_version = %s
              AND vector_dim = %s
            ORDER BY embedding <=> %s::vector, segment_id ASC
            LIMIT %s
            """,
            (
                project_id,
                promotion_id,
                analysis_id,
                list(segment_vector_ids),
                vector_version,
                self.VECTOR_DIM,
                vector_literal,
                limit,
            ),
        )
        return [SegmentVectorRecord(**row) for row in rows]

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
        if len(user_ids) != len(query_vectors):
            raise ValueError("user_ids and query_vectors must have the same length")
        if len(set(user_ids)) != len(user_ids):
            raise ValueError("user_ids must not contain duplicates")

        candidates_by_user = {user_id: [] for user_id in user_ids}
        if not user_ids or not segment_vector_ids:
            return candidates_by_user

        query_vector_literals = [
            _vector_literal(query_vector, self.VECTOR_DIM)
            for query_vector in query_vectors
        ]
        rows = self._db.fetchall(
            """
            WITH query_users AS (
                SELECT
                    user_id,
                    query_vector,
                    query_ordinal
                FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY
                    AS q(user_id, query_vector, query_ordinal)
            )
            SELECT
                q.user_id AS query_user_id,
                q.query_ordinal AS query_ordinal,
                sv.segment_vector_id,
                sv.project_id,
                sv.promotion_id,
                sv.promotion_run_id,
                sv.analysis_id,
                sv.segment_id,
                sv.vector_dim,
                sv.vector_values,
                sv.vector_version,
                sv.source,
                sv.embedding::text AS embedding
            FROM query_users q
            CROSS JOIN LATERAL (
                SELECT
                    segment_vector_id,
                    project_id,
                    promotion_id,
                    promotion_run_id,
                    analysis_id,
                    segment_id,
                    vector_dim,
                    vector_values,
                    vector_version,
                    source,
                    embedding
                FROM segment_vectors
                WHERE project_id = %s
                  AND promotion_id = %s
                  AND analysis_id = %s
                  AND segment_vector_id = ANY(%s)
                  AND vector_version = %s
                  AND vector_dim = %s
                ORDER BY embedding <=> q.query_vector::vector, segment_id ASC
                LIMIT %s
            ) sv
            ORDER BY q.query_ordinal ASC, sv.segment_id ASC
            """,
            (
                list(user_ids),
                query_vector_literals,
                project_id,
                promotion_id,
                analysis_id,
                list(segment_vector_ids),
                vector_version,
                self.VECTOR_DIM,
                limit,
            ),
        )
        for row in rows:
            query_user_id = str(row["query_user_id"])
            if query_user_id not in candidates_by_user:
                raise ValueError("unexpected query_user_id returned by ANN query")
            candidates_by_user[query_user_id].append(
                SegmentVectorRecord(
                    segment_vector_id=row["segment_vector_id"],
                    project_id=row["project_id"],
                    promotion_id=row["promotion_id"],
                    promotion_run_id=row["promotion_run_id"],
                    analysis_id=row["analysis_id"],
                    segment_id=row["segment_id"],
                    vector_dim=row["vector_dim"],
                    vector_values=row["vector_values"],
                    vector_version=row["vector_version"],
                    source=row["source"],
                    embedding=row["embedding"],
                )
            )
        return candidates_by_user


class UserSegmentAssignmentRepository:
    INSERT_BATCH_SIZE = 1000

    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def list_source_page(
        self,
        *,
        promotion_run_id: str,
        ad_experiment_ids: Sequence[str],
        after_user_id: str | None,
        limit: int,
    ) -> list[UserSegmentAssignmentSourceRecord]:
        if not ad_experiment_ids:
            return []
        if limit < 1:
            raise ValueError("limit must be at least 1")

        rows = self._db.fetchall(
            """
            SELECT
                user_id,
                segment_id,
                ad_experiment_id,
                similarity_score
            FROM user_segment_assignments
            WHERE promotion_run_id = %s
              AND ad_experiment_id = ANY(%s)
              AND (%s::text IS NULL OR user_id > %s)
            ORDER BY user_id ASC
            LIMIT %s
            """,
            (
                promotion_run_id,
                list(ad_experiment_ids),
                after_user_id,
                after_user_id,
                limit,
            ),
        )
        return [
            UserSegmentAssignmentSourceRecord(
                user_id=str(row["user_id"]),
                segment_id=str(row["segment_id"]),
                ad_experiment_id=str(row["ad_experiment_id"]),
                similarity_score=row["similarity_score"],
            )
            for row in rows
        ]

    def list_existing_user_ids(
        self,
        *,
        promotion_run_id: str,
        user_ids: Sequence[str],
    ) -> set[str]:
        if not user_ids:
            return set()

        rows = self._db.fetchall(
            """
            SELECT user_id
            FROM user_segment_assignments
            WHERE promotion_run_id = %s
              AND user_id = ANY(%s)
            """,
            (promotion_run_id, list(user_ids)),
        )
        return {str(row["user_id"]) for row in rows}

    def insert_many(
        self,
        assignments: Sequence[UserSegmentAssignmentWrite],
    ) -> list[UserSegmentAssignmentInsertRecord]:
        inserted_records: list[UserSegmentAssignmentInsertRecord] = []
        for chunk in _chunks(assignments, self.INSERT_BATCH_SIZE):
            rows = self._db.fetchall(
                """
                WITH assignment_rows AS (
                    SELECT
                        project_id,
                        promotion_run_id,
                        user_id,
                        segment_id,
                        ad_experiment_id,
                        content_id,
                        content_option_id,
                        similarity_score,
                        fallback_value,
                        fallback_reason,
                        assignment_source,
                        assigned_at,
                        expires_at,
                        segment_assignment_execution_id,
                        row_ordinal
                    FROM unnest(
                        %s::text[],
                        %s::text[],
                        %s::text[],
                        %s::text[],
                        %s::text[],
                        %s::text[],
                        %s::text[],
                        %s::numeric[],
                        %s::boolean[],
                        %s::text[],
                        %s::text[],
                        %s::timestamptz[],
                        %s::timestamptz[],
                        %s::text[]
                    ) WITH ORDINALITY AS assignment_input(
                        project_id,
                        promotion_run_id,
                        user_id,
                        segment_id,
                        ad_experiment_id,
                        content_id,
                        content_option_id,
                        similarity_score,
                        fallback_value,
                        fallback_reason,
                        assignment_source,
                        assigned_at,
                        expires_at,
                        segment_assignment_execution_id,
                        row_ordinal
                    )
                )
                INSERT INTO user_segment_assignments (
                    project_id,
                    promotion_run_id,
                    user_id,
                    segment_id,
                    ad_experiment_id,
                    content_id,
                    content_option_id,
                    similarity_score,
                    fallback,
                    fallback_reason,
                    assignment_source,
                    assigned_at,
                    expires_at,
                    segment_assignment_execution_id
                )
                SELECT
                    project_id,
                    promotion_run_id,
                    user_id,
                    segment_id,
                    ad_experiment_id,
                    content_id,
                    content_option_id,
                    similarity_score,
                    fallback_value,
                    fallback_reason,
                    assignment_source,
                    assigned_at,
                    expires_at,
                    segment_assignment_execution_id
                FROM assignment_rows
                ORDER BY row_ordinal ASC
                ON CONFLICT (promotion_run_id, user_id) DO NOTHING
                RETURNING
                    user_id,
                    segment_id,
                    fallback,
                    fallback_reason,
                    similarity_score
                """,
                (
                    [assignment.project_id for assignment in chunk],
                    [assignment.promotion_run_id for assignment in chunk],
                    [assignment.user_id for assignment in chunk],
                    [assignment.segment_id for assignment in chunk],
                    [assignment.ad_experiment_id for assignment in chunk],
                    [assignment.content_id for assignment in chunk],
                    [assignment.content_option_id for assignment in chunk],
                    [assignment.similarity_score for assignment in chunk],
                    [assignment.fallback for assignment in chunk],
                    [assignment.fallback_reason for assignment in chunk],
                    [assignment.assignment_source for assignment in chunk],
                    [assignment.assigned_at for assignment in chunk],
                    [assignment.expires_at for assignment in chunk],
                    [
                        assignment.segment_assignment_execution_id
                        for assignment in chunk
                    ],
                ),
            )
            inserted_records.extend(
                UserSegmentAssignmentInsertRecord(
                    user_id=str(row["user_id"]),
                    segment_id=str(row["segment_id"]),
                    fallback=bool(row["fallback"]),
                    fallback_reason=(
                        str(row["fallback_reason"])
                        if row["fallback_reason"] is not None
                        else None
                    ),
                    similarity_score=row["similarity_score"],
                )
                for row in rows
            )
        return inserted_records


class UserBehaviorVectorRepository:
    VECTOR_DIM = 64

    def __init__(self, client: ClickHouseClient) -> None:
        self._client = client

    def list_by_user_ids(
        self,
        *,
        project_id: str,
        user_ids: Sequence[str],
        vector_version: str,
        source: str | None = None,
    ) -> list[UserBehaviorVectorRecord]:
        if not user_ids:
            return []

        source_filter = (
            "                  AND source = {source:String}\n"
            if source is not None
            else ""
        )
        parameters: dict[str, Any] = {
            "project_id": project_id,
            "vector_version": vector_version,
            "vector_dim": self.VECTOR_DIM,
            "user_ids": list(user_ids),
        }
        if source is not None:
            parameters["source"] = source

        query = (
            """
            SELECT
                project_id,
                user_id,
                argMax(vector_dim, updated_at) AS vector_dim,
                argMax(vector_values, updated_at) AS vector_values,
                vector_version,
                argMax(source, updated_at) AS source
            FROM (
                SELECT
                    project_id,
                    user_id,
                    vector_dim,
                    vector_values,
                    vector_version,
                    source,
                    updated_at
                FROM user_behavior_vectors
                WHERE project_id = {project_id:String}
                  AND vector_version = {vector_version:String}
                  AND vector_dim = {vector_dim:UInt16}
            """
            + source_filter
            + """
                  AND user_id IN {user_ids:Array(String)}
            )
            GROUP BY project_id, user_id, vector_version
            ORDER BY user_id ASC
            """
        )
        result = self._client.query(
            query,
            parameters=parameters,
        )
        return self._records_from_result(result)

    def list_for_project(
        self,
        *,
        project_id: str,
        vector_version: str,
        limit: int,
        source: str | None = None,
        after_user_id: str | None = None,
    ) -> list[UserBehaviorVectorRecord]:
        source_filter = (
            "                  AND source = {source:String}\n"
            if source is not None
            else ""
        )
        cursor_filter = (
            "                  AND user_id > {after_user_id:String}\n"
            if after_user_id is not None
            else ""
        )
        parameters: dict[str, Any] = {
            "project_id": project_id,
            "vector_version": vector_version,
            "vector_dim": self.VECTOR_DIM,
            "limit": limit,
        }
        if source is not None:
            parameters["source"] = source
        if after_user_id is not None:
            parameters["after_user_id"] = after_user_id

        query = (
            """
            SELECT
                project_id,
                user_id,
                argMax(vector_dim, updated_at) AS vector_dim,
                argMax(vector_values, updated_at) AS vector_values,
                vector_version,
                argMax(source, updated_at) AS source
            FROM (
                SELECT
                    project_id,
                    user_id,
                    vector_dim,
                    vector_values,
                    vector_version,
                    source,
                    updated_at
                FROM user_behavior_vectors
                WHERE project_id = {project_id:String}
                  AND vector_version = {vector_version:String}
                  AND vector_dim = {vector_dim:UInt16}
            """
            + source_filter
            + cursor_filter
            + """
            )
            GROUP BY project_id, user_id, vector_version
            ORDER BY user_id ASC
            LIMIT {limit:UInt32}
            """
        )
        result = self._client.query(
            query,
            parameters=parameters,
        )
        return self._records_from_result(result)

    def _records_from_result(self, result: Any) -> list[UserBehaviorVectorRecord]:
        return [
            UserBehaviorVectorRecord(
                project_id=_clickhouse_value(row, "project_id", 0),
                user_id=_clickhouse_value(row, "user_id", 1),
                vector_dim=int(_clickhouse_value(row, "vector_dim", 2)),
                vector_values=[
                    float(value)
                    for value in _clickhouse_value(row, "vector_values", 3)
                ],
                vector_version=_clickhouse_value(row, "vector_version", 4),
                source=_clickhouse_value(row, "source", 5),
            )
            for row in _clickhouse_rows(result)
        ]


def _vector_literal(values: Sequence[float], vector_dim: int) -> str:
    if len(values) != vector_dim:
        raise ValueError("vector literal must contain 64 values")
    numeric_values = [float(value) for value in values]
    if not all(math.isfinite(value) for value in numeric_values):
        raise ValueError("vector literal values must be finite")
    return "[" + ",".join(str(value) for value in numeric_values) + "]"


def _chunks(items: Sequence[_T], size: int) -> list[Sequence[_T]]:
    return [items[index : index + size] for index in range(0, len(items), size)]
