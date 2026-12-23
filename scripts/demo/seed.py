"""Seed one synthetic promotion into the local demo stack.

The rows are the state the Decision API expects *before* a run is created:
a promotion, three confirmed segments with their audience snapshots, and one
approved content candidate per segment. In the real product these rows are
written by the analysis and generation steps, which need ClickHouse history,
OpenAI, Gemini and S3. The demo skips those steps and writes their result
directly, so that run creation, assignment and evaluation can be exercised
without any key.

The row shapes follow tests/run_contract_gate/seed.py, the seed the Run
Contract Gate verifies against the pinned contract schema. The final
snapshots and allocation plans are not hand-written: they are produced by the
production allocation code (PostgresAudienceAllocationRepository).

Everything here is synthetic. No real user, hotel or credential is involved.

--fast-load exists for large audiences. The contract schema validates a final
snapshot with a deferred trigger that fires once per member row, and every
firing re-counts the whole snapshot, so COMMIT time grows with the square of
the audience size. With --fast-load that one trigger is disabled inside the
seeding transaction and the same validation function is called once per
final snapshot instead. Foreign keys and every other trigger stay active.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass

from psycopg import sql
from psycopg.types.json import Jsonb

from app.analysis.repositories import PsycopgPostgresExecutor
from app.analysis.segment_audience_templates import RegisteredSegmentAudienceBinder
from app.analysis.semantic_selection import (
    compile_registered_segment_audience,
    semantic_query_vector_hash,
)
from app.audience_allocation import PostgresAudienceAllocationRepository
from app.audience_contract import contract_score_threshold
from app.audience_exclusions import PromotionAudienceExclusionContext
from app.config import load_settings
from app.db import create_postgres_connection

PROJECT = "demo_project"
CAMPAIGN = "demo_campaign"
VECTOR_GENERATION = "demo_vector_generation"


@dataclass(frozen=True)
class PromotionIds:
    promotion: str
    source_analysis: str
    analysis: str
    generation: str
    segments: tuple[str, str, str]


def promotion_ids(index: int = 1) -> PromotionIds:
    """Ids of the index-th seeded promotion. The first keeps the plain demo_ names."""
    if index < 1:
        raise ValueError("promotion index starts at 1")
    prefix = "demo" if index == 1 else f"demo{index:04d}"
    return PromotionIds(
        promotion=f"{prefix}_promotion",
        source_analysis=f"{prefix}_source_analysis",
        analysis=f"{prefix}_analysis",
        generation=f"{prefix}_generation",
        segments=(f"{prefix}_segment_a", f"{prefix}_segment_b", f"{prefix}_segment_c"),
    )


_FIRST = promotion_ids(1)
PROMOTION = _FIRST.promotion
SOURCE_ANALYSIS = _FIRST.source_analysis
ANALYSIS = _FIRST.analysis
GENERATION = _FIRST.generation
SEGMENTS = _FIRST.segments
MEMBER_VALIDATION_TRIGGER = "trg_validate_final_audience_member"
CHANNEL = "onsite_banner"
GOAL_METRIC = "booking_conversion_rate"
GOAL_TARGET_VALUE = 0.1
MIN_SAMPLE_SIZE = 20
DEFAULT_USERS = 2_000

WINDOW_START = "2026-01-01T00:00:00Z"
WINDOW_END = "2026-01-31T00:00:00Z"


class _NoExclusions:
    """A brand new promotion has no earlier run, so nobody is excluded yet."""

    def load_active_exclusion_context(self, *, project_id, campaign_id, promotion_id):
        return PromotionAudienceExclusionContext(
            project_id=project_id,
            campaign_id=campaign_id,
            promotion_id=promotion_id,
            revision=0,
            excluded_user_count=0,
            projection_revision=0,
        )


def _insert(connection, table: str, **row) -> None:
    values = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in row.values()]
    connection.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(table),
            sql.SQL(",").join(map(sql.Identifier, row)),
            sql.SQL(",").join(sql.Placeholder() for _ in row),
        ),
        values,
    )


def user_id(segment_id: str, rank: int) -> str:
    return f"{segment_id}_user_{rank:07d}"


def split_users(total: int, segments: tuple[str, ...] = SEGMENTS) -> dict[str, int]:
    """Split the requested user count evenly; the first segments take the remainder."""
    base, remainder = divmod(total, len(segments))
    return {
        segment: base + (1 if index < remainder else 0)
        for index, segment in enumerate(segments)
    }


def already_seeded(connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM projects WHERE project_id = %s", (PROJECT,)
    ).fetchone()
    return row is not None


def _segment_rule() -> dict:
    return dict(
        audience_resolution_contract="segment_audience.v1",
        segment_audience_spec=dict(
            RegisteredSegmentAudienceBinder().bind(candidate_type="intent_matched")
        ),
    )


def seed_project(connection, *, total_users: int) -> None:
    """Rows shared by every promotion: project, campaign and the active vector generation."""
    _insert(
        connection,
        "projects",
        project_id=PROJECT,
        project_name="Local demo",
        domain="hotel",
        write_key="demo-not-a-credential",
    )
    _insert(connection, "campaigns", campaign_id=CAMPAIGN, project_id=PROJECT, name="Local demo")
    compiled = compile_registered_segment_audience(
        segment_id=SEGMENTS[0], rule_json=_segment_rule()
    )
    _insert(
        connection,
        "user_behavior_vector_search_generations",
        vector_generation_id=VECTOR_GENERATION,
        project_id=PROJECT,
        vector_version=compiled.vector_version,
        manifest_hash=compiled.manifest_hash,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        source_revision_cutoff=WINDOW_END,
        expected_user_count=total_users,
        synced_user_count=total_users,
        status="activated",
        is_active=True,
        activated_at=WINDOW_END,
    )


def seed_promotion(connection, ids: PromotionIds, *, total_users: int) -> dict[str, int]:
    """One promotion with three confirmed segments and approved content."""
    users_per_segment = split_users(total_users, ids.segments)
    identity = dict(project_id=PROJECT, campaign_id=CAMPAIGN, promotion_id=ids.promotion)
    rule = _segment_rule()

    _insert(
        connection,
        "promotions",
        **identity,
        channel=CHANNEL,
        goal_metric=GOAL_METRIC,
        goal_target_value=GOAL_TARGET_VALUE,
        goal_basis="all_segments",
        min_sample_size=MIN_SAMPLE_SIZE,
    )
    for analysis, created_at in (
        (ids.source_analysis, "2026-01-31T00:00:00Z"),
        (ids.analysis, "2026-02-01T00:00:00Z"),
    ):
        _insert(
            connection,
            "promotion_analyses",
            **identity,
            analysis_id=analysis,
            status="completed",
            created_at=created_at,
        )

    for segment in ids.segments:
        member_count = users_per_segment[segment]
        compiled = compile_registered_segment_audience(segment_id=segment, rule_json=rule)
        snapshot_id = f"{segment}_source"
        _insert(
            connection,
            "segment_definitions",
            **identity,
            segment_id=segment,
            segment_name=f"Demo {segment}",
            source="ai_suggested",
            rule_json=rule,
        )
        _insert(
            connection,
            "segment_vectors",
            project_id=PROJECT,
            promotion_id=ids.promotion,
            segment_id=segment,
            segment_vector_id=f"{segment}_vector",
            analysis_id=ids.source_analysis,
            vector_values=list(compiled.query_vector),
            embedding=json.dumps(list(compiled.query_vector)),
            vector_version=compiled.vector_version,
            source="behavior_query",
        )
        metadata = {
            key: getattr(compiled, key)
            for key in (
                "template_id",
                "template_version",
                "template_semantic_hash",
                "semantic_selection_policy_id",
                "semantic_anchor_policy_id",
                "semantic_anchor_hash",
                "semantic_margin",
                "semantic_selection_status",
                "business_lift_status",
                "user_vectorizer_version",
                "user_vectorizer_semantic_hash",
            )
        }
        metadata.update(
            candidate_type="intent_matched",
            hard_predicate_keys=list(compiled.hard_predicate_keys),
            predicate_parameters={
                key: list(value) for key, value in compiled.predicate_parameters.items()
            },
        )
        _insert(
            connection,
            "segment_audience_snapshots",
            **identity,
            snapshot_id=snapshot_id,
            analysis_id=ids.source_analysis,
            segment_id=segment,
            segment_vector_id=f"{segment}_vector",
            vector_generation_id=VECTOR_GENERATION,
            schema_version=compiled.schema_version,
            vector_version=compiled.vector_version,
            manifest_hash=compiled.manifest_hash,
            audience_resolution_contract=compiled.audience_resolution_contract,
            segment_audience_spec_hash=compiled.segment_audience_spec_hash,
            query_vector_hash=semantic_query_vector_hash(compiled),
            query_compiler_version=compiled.query_compiler_version,
            query_compiler_hash=compiled.query_compiler_hash,
            matcher_version="demo-exact-v1",
            search_policy_version="demo-exact-v1",
            calibration_version=compiled.calibration_version,
            calibration_hash=compiled.calibration_hash,
            score_threshold=contract_score_threshold(compiled.score_threshold),
            source_cutoff=WINDOW_END,
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            eligible_user_count=member_count,
            behavior_match_count=member_count,
            final_user_count=member_count,
            min_sample_size=1,
            audience_status="targetable",
            selection_method="exact",
            estimated_recall=1.0,
            recall_lower_bound=1.0,
            recall_target=0.95,
            input_fingerprint=f"{segment}_demo",
            meets_min_sample_size=True,
            status="completed",
            metadata_json=metadata,
            snapshot_kind="source",
        )
        with connection.cursor() as cursor:
            with cursor.copy(
                "COPY segment_audience_members "
                "(snapshot_id, user_id, behavior_fit_score, retrieval_source, retrieval_rank) "
                "FROM STDIN"
            ) as copy:
                for rank in range(1, member_count + 1):
                    copy.write_row((snapshot_id, user_id(segment, rank), 0.8, "exact", rank))

    PostgresAudienceAllocationRepository(
        postgres=PsycopgPostgresExecutor(connection),
        exclusion_reader=_NoExclusions(),
    ).confirm_selection(
        confirmation_analysis_id=ids.analysis,
        **identity,
        segment_ids=list(ids.segments),
        min_sample_size=1,
        source_analysis_id=ids.source_analysis,
    )
    connection.execute(
        "UPDATE promotion_target_segments SET status = 'approved' WHERE promotion_id = %s",
        (ids.promotion,),
    )
    _insert(
        connection,
        "generation_runs",
        **identity,
        generation_id=ids.generation,
        analysis_id=ids.analysis,
        status="completed",
        started_at="2026-02-01T00:00:00Z",
        finished_at="2026-02-01T00:01:00Z",
        input_json={"target_segment_ids": list(ids.segments)},
    )
    for segment in ids.segments:
        _insert(
            connection,
            "content_candidates",
            **identity,
            generation_id=ids.generation,
            analysis_id=ids.analysis,
            segment_id=segment,
            content_id=f"{segment}_content",
            content_option_id=f"{segment}_option",
            channel=CHANNEL,
            status="approved",
        )
    return users_per_segment


def disable_member_validation_trigger(connection) -> None:
    """Start of a fast load. Must run before the transaction touches the member table."""
    connection.execute(
        sql.SQL("ALTER TABLE segment_audience_members DISABLE TRIGGER {}").format(
            sql.Identifier(MEMBER_VALIDATION_TRIGGER)
        )
    )


def validate_final_snapshots_and_enable_trigger(connection) -> int:
    """End of a fast load: run the trigger's own check once per final snapshot."""
    snapshot_ids = [
        row[0]
        for row in connection.execute(
            "SELECT snapshot_id FROM segment_audience_snapshots "
            "WHERE project_id = %s AND snapshot_kind = 'final' ORDER BY snapshot_id",
            (PROJECT,),
        ).fetchall()
    ]
    for snapshot_id in snapshot_ids:
        connection.execute("SELECT assert_final_audience_snapshot(%s)", (snapshot_id,))
    connection.execute(
        sql.SQL("ALTER TABLE segment_audience_members ENABLE TRIGGER {}").format(
            sql.Identifier(MEMBER_VALIDATION_TRIGGER)
        )
    )
    return len(snapshot_ids)


def seed(
    connection,
    *,
    users_by_promotion: dict[int, int],
    fast_load: bool = False,
) -> dict[str, dict[str, int]]:
    """Seed the project and the promotions given as {promotion index: user count}."""
    if fast_load:
        disable_member_validation_trigger(connection)
    seed_project(connection, total_users=sum(users_by_promotion.values()))
    seeded = {}
    for index, total_users in sorted(users_by_promotion.items()):
        ids = promotion_ids(index)
        seeded[ids.promotion] = seed_promotion(connection, ids, total_users=total_users)
    if fast_load:
        validate_final_snapshots_and_enable_trigger(connection)
    connection.commit()
    return seeded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--users",
        type=int,
        default=DEFAULT_USERS,
        help=f"total synthetic users across the three segments (default {DEFAULT_USERS})",
    )
    parser.add_argument(
        "--extra-promotions",
        type=int,
        default=0,
        help="also seed this many additional promotions (used by the load experiments)",
    )
    parser.add_argument(
        "--extra-users",
        type=int,
        default=300,
        help="users in each additional promotion (default 300)",
    )
    parser.add_argument(
        "--fast-load",
        action="store_true",
        help="validate each final snapshot once instead of once per member row; "
        "use for large audiences",
    )
    args = parser.parse_args()
    if min(args.users, args.extra_users) < len(SEGMENTS):
        parser.error(f"--users and --extra-users must be at least {len(SEGMENTS)}")
    if args.extra_promotions < 0:
        parser.error("--extra-promotions must not be negative")
    users_by_promotion = {1: args.users} | {
        index: args.extra_users for index in range(2, args.extra_promotions + 2)
    }

    connection = create_postgres_connection(load_settings())
    try:
        if already_seeded(connection):
            print(f"already seeded: project {PROJECT} exists (run `make demo-down` to reset)")
            return 0
        seeded = seed(connection, users_by_promotion=users_by_promotion, fast_load=args.fast_load)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    first, *extra = seeded.items()
    print(f"seeded promotion {first[0]}")
    for segment, count in first[1].items():
        print(f"  {segment}: {count} users")
    if extra:
        print(f"seeded {len(extra)} additional promotions with {args.extra_users} users each")
    return 0


if __name__ == "__main__":
    sys.exit(main())
