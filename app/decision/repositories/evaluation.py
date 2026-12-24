"""Stored evaluations and the ClickHouse metrics they are computed from."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Sequence

from app.analysis.behavior_manifest import clickhouse_canonical_destination_sql
from app.decision.repositories.executor import (
    ClickHouseClient,
    PostgresExecutor,
    _clickhouse_rows,
    _clickhouse_value,
)
from app.decision.repositories.records import (
    AdExperimentRecord,
    BookingIntentCohortRecord,
    EvaluationFunnelRecord,
    MetricCountRecord,
    PromotionEvaluationRecord,
    PromotionEvaluationWrite,
)


EMAIL_CHANNEL = "email"


class PromotionEvaluationRepository:
    def __init__(self, db: PostgresExecutor) -> None:
        self._db = db

    def insert(self, evaluation: PromotionEvaluationWrite) -> None:
        self._db.execute(
            """
            INSERT INTO promotion_evaluations (
                evaluation_id,
                project_id,
                campaign_id,
                promotion_id,
                promotion_run_id,
                ad_experiment_id,
                segment_id,
                content_id,
                content_option_id,
                metric,
                target_value,
                actual_value,
                numerator_count,
                denominator_count,
                sample_size,
                basis,
                status,
                feedback,
                next_loop_required,
                result_json
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            """,
            (
                evaluation.evaluation_id,
                evaluation.project_id,
                evaluation.campaign_id,
                evaluation.promotion_id,
                evaluation.promotion_run_id,
                evaluation.ad_experiment_id,
                evaluation.segment_id,
                evaluation.content_id,
                evaluation.content_option_id,
                evaluation.metric,
                evaluation.target_value,
                evaluation.actual_value,
                evaluation.numerator_count,
                evaluation.denominator_count,
                evaluation.sample_size,
                evaluation.basis,
                evaluation.status,
                evaluation.feedback,
                evaluation.next_loop_required,
                evaluation.result_json,
            ),
        )

    def list_latest_by_run_ad_experiments(
        self,
        promotion_run_id: str,
    ) -> list[PromotionEvaluationRecord]:
        rows = self._db.fetchall(
            """
            SELECT DISTINCT ON (ad_experiment_id)
                evaluation_id,
                project_id,
                campaign_id,
                promotion_id,
                promotion_run_id,
                ad_experiment_id,
                segment_id,
                content_id,
                content_option_id,
                metric,
                target_value,
                actual_value,
                numerator_count,
                denominator_count,
                sample_size,
                basis,
                status,
                feedback,
                next_loop_required,
                result_json
            FROM promotion_evaluations
            WHERE promotion_run_id = %s
              AND ad_experiment_id IS NOT NULL
            ORDER BY ad_experiment_id ASC, created_at DESC, evaluation_id DESC
            """,
            (promotion_run_id,),
        )
        return [PromotionEvaluationRecord(**row) for row in rows]


class EvaluationMetricRepository:
    def __init__(self, client: ClickHouseClient) -> None:
        self._client = client

    def list_successful_user_ids(
        self,
        experiment: AdExperimentRecord,
        *,
        user_ids: Sequence[str],
        evaluation_cutoff_at: datetime,
    ) -> set[str]:
        if not user_ids:
            return set()
        if experiment.goal_metric == "inflow_rate":
            table = "promotion_touch_events"
            success_event = "campaign_landing"
        elif experiment.goal_metric == "booking_conversion_rate":
            table = "booking_outcome_events"
            success_event = "booking_complete"
        else:
            raise ValueError(
                f"unsupported goal metric: {experiment.goal_metric}"
            )

        result = self._client.query(
            f"""
            SELECT DISTINCT user_id
            FROM {table}
            WHERE project_id = {{project_id:String}}
              AND promotion_run_id = {{promotion_run_id:String}}
              AND ad_experiment_id = {{ad_experiment_id:String}}
              AND event_name = {{success_event:String}}
              AND event_time <= {{evaluation_cutoff_at:DateTime64(3, 'UTC')}}
              AND user_id IN {{user_ids:Array(String)}}
              AND notEmpty(user_id)
            ORDER BY user_id ASC
            """,
            parameters={
                "project_id": experiment.project_id,
                "promotion_run_id": experiment.promotion_run_id,
                "ad_experiment_id": experiment.ad_experiment_id,
                "success_event": success_event,
                "evaluation_cutoff_at": evaluation_cutoff_at,
                "user_ids": list(user_ids),
            },
        )
        return {
            str(_clickhouse_value(row, "user_id", 0))
            for row in _clickhouse_rows(result)
        }

    def count_inflow_rate(
        self,
        experiment: AdExperimentRecord,
        *,
        evaluation_cutoff_at: datetime,
    ) -> MetricCountRecord:
        result = self._client.query(
            """
            WITH
                if(
                    notEmpty(ifNull(redirect_id, '')),
                    concat('redirect:', ifNull(redirect_id, '')),
                    concat('user:', user_id)
                ) AS attribution_key
            SELECT
                countDistinctIf(attribution_key, event_name = 'campaign_landing') AS numerator_count,
                countDistinctIf(attribution_key, event_name = 'campaign_redirect_click') AS denominator_count
            FROM promotion_touch_events
            WHERE project_id = {project_id:String}
              AND promotion_run_id = {promotion_run_id:String}
              AND ad_experiment_id = {ad_experiment_id:String}
              AND event_name IN ('campaign_redirect_click', 'campaign_landing')
              AND event_time <= {evaluation_cutoff_at:DateTime64(3, 'UTC')}
              AND (notEmpty(ifNull(redirect_id, '')) OR notEmpty(user_id))
            """,
            parameters={
                "project_id": experiment.project_id,
                "promotion_run_id": experiment.promotion_run_id,
                "ad_experiment_id": experiment.ad_experiment_id,
                "evaluation_cutoff_at": evaluation_cutoff_at,
            },
        )
        return _metric_count_from_result(result)

    def count_booking_conversion_rate(
        self,
        experiment: AdExperimentRecord,
        *,
        evaluation_cutoff_at: datetime,
    ) -> MetricCountRecord:
        denominator_event_name = _booking_conversion_denominator_event(experiment)
        result = self._client.query(
            """
            WITH
                toDateTime64(0, 3, 'UTC') AS no_event,
                response_users AS (
                    SELECT
                        user_id,
                        min(event_time) AS response_at,
                        max(source = 'fixture') AS fixture_response
                    FROM promotion_touch_events
                    WHERE project_id = {project_id:String}
                      AND promotion_run_id = {promotion_run_id:String}
                      AND ad_experiment_id = {ad_experiment_id:String}
                      AND event_name = {denominator_event_name:String}
                      AND event_time <= {evaluation_cutoff_at:DateTime64(3, 'UTC')}
                      AND notEmpty(user_id)
                    GROUP BY user_id
                ),
                browsing_users AS (
                    SELECT
                        user_id,
                        maxIf(
                            event_time,
                            event_name IN ('hotel_search', 'hotel_click', 'hotel_detail_view')
                        ) AS hotel_search_or_later_at,
                        maxIf(
                            event_time,
                            event_name = 'hotel_detail_view'
                        ) AS hotel_detail_view_at
                    FROM raw_events
                    WHERE project_id = {project_id:String}
                      AND validation_status = 'valid'
                      AND JSONExtractString(properties_json, 'promotion_run_id') =
                          {promotion_run_id:String}
                      AND JSONExtractString(properties_json, 'ad_experiment_id') =
                          {ad_experiment_id:String}
                      AND event_name IN ('hotel_search', 'hotel_click', 'hotel_detail_view')
                      AND event_time <= {evaluation_cutoff_at:DateTime64(3, 'UTC')}
                      AND notEmpty(user_id)
                    GROUP BY user_id
                ),
                booking_users AS (
                    SELECT
                        user_id,
                        maxIf(event_time, event_name = 'booking_start') AS booking_start_at,
                        maxIf(event_time, event_name = 'booking_complete') AS booking_complete_at
                    FROM booking_outcome_events
                    WHERE project_id = {project_id:String}
                      AND promotion_run_id = {promotion_run_id:String}
                      AND ad_experiment_id = {ad_experiment_id:String}
                      AND event_name IN ('booking_start', 'booking_complete')
                      AND event_time <= {evaluation_cutoff_at:DateTime64(3, 'UTC')}
                      AND notEmpty(user_id)
                    GROUP BY user_id
                ),
                user_progress AS (
                    SELECT
                        responses.user_id AS user_id,
                        responses.response_at AS response_at,
                        responses.fixture_response AS fixture_response,
                        greatest(
                            ifNull(browsing.hotel_search_or_later_at, no_event),
                            ifNull(browsing.hotel_detail_view_at, no_event),
                            ifNull(bookings.booking_start_at, no_event),
                            ifNull(bookings.booking_complete_at, no_event)
                        ) AS hotel_search_or_later_at,
                        greatest(
                            ifNull(browsing.hotel_detail_view_at, no_event),
                            ifNull(bookings.booking_start_at, no_event),
                            ifNull(bookings.booking_complete_at, no_event)
                        ) AS hotel_detail_view_or_later_at,
                        greatest(
                            ifNull(bookings.booking_start_at, no_event),
                            ifNull(bookings.booking_complete_at, no_event)
                        ) AS booking_start_or_later_at,
                        ifNull(bookings.booking_complete_at, no_event) AS booking_complete_at
                    FROM response_users AS responses
                    LEFT JOIN browsing_users AS browsing USING (user_id)
                    LEFT JOIN booking_users AS bookings USING (user_id)
                )
            SELECT
                countIf(booking_complete_at >= response_at) AS numerator_count,
                count() AS denominator_count,
                count() AS response_count,
                countIf(hotel_search_or_later_at >= response_at) AS hotel_search_count,
                countIf(hotel_detail_view_or_later_at >= response_at) AS hotel_detail_view_count,
                countIf(booking_start_or_later_at >= response_at) AS booking_start_count,
                countIf(booking_complete_at >= response_at) AS booking_complete_count,
                countIf(fixture_response = 1) AS fixture_response_count
            FROM user_progress
            """,
            parameters={
                "project_id": experiment.project_id,
                "promotion_run_id": experiment.promotion_run_id,
                "ad_experiment_id": experiment.ad_experiment_id,
                "denominator_event_name": denominator_event_name,
                "evaluation_cutoff_at": evaluation_cutoff_at,
            },
        )
        return _booking_metric_count_from_result(result)

    def analyze_booking_intent_cohorts(
        self,
        experiment: AdExperimentRecord,
        *,
        destination_ids: Sequence[str],
        evaluation_cutoff_at: datetime,
        lookback_days: int,
    ) -> BookingIntentCohortRecord:
        canonical_destination = clickhouse_canonical_destination_sql(
            "coalesce("
            "nullIf(JSONExtractString(events.properties_json, 'destination_id'), ''), "
            "nullIf(JSONExtractString(events.properties_json, 'destination_name'), ''), "
            "nullIf(JSONExtractString(events.properties_json, 'hotel_city'), '')"
            ")"
        )
        destination_predicate = (
            f"AND {canonical_destination} IN {{destination_ids:Array(String)}}"
            if destination_ids
            else ""
        )
        price_destination = clickhouse_canonical_destination_sql(
            "coalesce("
            "nullIf(JSONExtractString(price_events.properties_json, 'destination_id'), ''), "
            "nullIf(JSONExtractString(price_events.properties_json, 'destination_name'), ''), "
            "nullIf(JSONExtractString(price_events.properties_json, 'hotel_city'), '')"
            ")"
        )
        price_destination_predicate = (
            f"AND {price_destination} IN {{destination_ids:Array(String)}}"
            if destination_ids
            else ""
        )
        result = self._client.query(
            f"""
            WITH
                toDateTime64(0, 3, 'UTC') AS no_event,
                response_users AS (
                    SELECT user_id, min(event_time) AS response_at
                    FROM promotion_touch_events
                    WHERE project_id = {{project_id:String}}
                      AND promotion_run_id = {{promotion_run_id:String}}
                      AND ad_experiment_id = {{ad_experiment_id:String}}
                      AND event_name = {{denominator_event_name:String}}
                      AND event_time <= {{evaluation_cutoff_at:DateTime64(3, 'UTC')}}
                      AND notEmpty(user_id)
                    GROUP BY user_id
                ),
                click_users AS (
                    SELECT DISTINCT user_id
                    FROM promotion_touch_events
                    WHERE project_id = {{project_id:String}}
                      AND promotion_run_id = {{promotion_run_id:String}}
                      AND ad_experiment_id = {{ad_experiment_id:String}}
                      AND event_name = {{click_event_name:String}}
                      AND event_time <= {{evaluation_cutoff_at:DateTime64(3, 'UTC')}}
                      AND notEmpty(user_id)
                ),
                pre_experiment_behavior AS (
                    SELECT
                        responses.user_id AS user_id,
                        countIf(
                            events.event_name = 'hotel_detail_view'
                            AND events.event_time < responses.response_at
                            AND events.event_time >= responses.response_at
                                - toIntervalDay({{lookback_days:UInt16}})
                            {destination_predicate}
                        ) AS detail_view_count
                    FROM response_users AS responses
                    LEFT JOIN raw_events AS events
                      ON events.project_id = {{project_id:String}}
                     AND events.user_id = responses.user_id
                     AND events.validation_status = 'valid'
                     AND events.event_name = 'hotel_detail_view'
                     AND events.event_time < responses.response_at
                     AND events.event_time >= responses.response_at
                         - toIntervalDay({{lookback_days:UInt16}})
                    GROUP BY responses.user_id
                ),
                booking_journeys AS (
                    SELECT
                        responses.user_id AS user_id,
                        maxIf(
                            bookings.event_time,
                            bookings.event_name = 'booking_start'
                        ) AS booking_start_at,
                        maxIf(
                            bookings.event_time,
                            bookings.event_name = 'booking_complete'
                        ) AS booking_complete_at,
                        argMaxIf(
                            bookings.revenue,
                            bookings.event_time,
                            bookings.event_name = 'booking_start'
                                AND isNotNull(bookings.revenue)
                        ) AS booking_start_revenue
                    FROM response_users AS responses
                    LEFT JOIN booking_outcome_events AS bookings
                      ON bookings.project_id = {{project_id:String}}
                     AND bookings.promotion_run_id = {{promotion_run_id:String}}
                     AND bookings.ad_experiment_id = {{ad_experiment_id:String}}
                     AND bookings.user_id = responses.user_id
                     AND bookings.event_name IN ('booking_start', 'booking_complete')
                     AND bookings.event_time >= responses.response_at
                     AND bookings.event_time <= {{evaluation_cutoff_at:DateTime64(3, 'UTC')}}
                    GROUP BY responses.user_id
                ),
                booking_start_prices AS (
                    SELECT
                        responses.user_id AS user_id,
                        argMax(
                            toFloat64OrNull(
                                nullIf(
                                    JSONExtractString(
                                        price_events.properties_json,
                                        'price'
                                    ),
                                    ''
                                )
                            ),
                            price_events.event_time
                        ) AS nightly_price
                    FROM response_users AS responses
                    INNER JOIN raw_events AS price_events
                      ON price_events.project_id = {{project_id:String}}
                     AND price_events.user_id = responses.user_id
                     AND price_events.validation_status = 'valid'
                     AND price_events.event_name = 'booking_start'
                     AND price_events.event_time >= responses.response_at
                     AND price_events.event_time
                         <= {{evaluation_cutoff_at:DateTime64(3, 'UTC')}}
                     {price_destination_predicate}
                    WHERE toFloat64OrNull(
                        nullIf(
                            JSONExtractString(price_events.properties_json, 'price'),
                            ''
                        )
                    ) IS NOT NULL
                    GROUP BY responses.user_id
                ),
                audience AS (
                    SELECT
                        responses.user_id AS user_id,
                        behavior.detail_view_count AS detail_view_count,
                        ifNull(bookings.booking_start_at, no_event) AS booking_start_at,
                        ifNull(bookings.booking_complete_at, no_event) AS booking_complete_at,
                        bookings.booking_start_revenue AS booking_start_revenue,
                        prices.nightly_price AS nightly_price
                    FROM response_users AS responses
                    LEFT JOIN pre_experiment_behavior AS behavior USING (user_id)
                    LEFT JOIN booking_journeys AS bookings USING (user_id)
                    LEFT JOIN booking_start_prices AS prices USING (user_id)
                )
            SELECT
                (SELECT count() FROM click_users) AS ad_click_count,
                countIf(detail_view_count >= 2) AS repeat_view_user_count,
                countIf(
                    detail_view_count >= 2
                    AND booking_complete_at >= booking_start_at
                    AND booking_complete_at != no_event
                ) AS repeat_view_booking_count,
                countIf(detail_view_count < 2) AS comparison_user_count,
                countIf(
                    detail_view_count < 2
                    AND booking_complete_at >= booking_start_at
                    AND booking_complete_at != no_event
                ) AS comparison_booking_count,
                countIf(
                    booking_start_at != no_event
                    AND booking_complete_at = no_event
                ) AS booking_abandon_user_count,
                countIf(booking_complete_at != no_event) AS booking_complete_user_count,
                quantileExactIf(0.5)(
                    ifNull(booking_start_revenue, 0),
                    booking_start_at != no_event
                    AND booking_complete_at = no_event
                    AND isNotNull(booking_start_revenue)
                ) AS booking_abandon_median_revenue,
                quantileExactIf(0.5)(
                    ifNull(booking_start_revenue, 0),
                    booking_complete_at != no_event
                    AND isNotNull(booking_start_revenue)
                ) AS booking_complete_median_revenue,
                countIf(
                    booking_start_at != no_event
                    AND nightly_price > {{high_price_threshold:Float64}}
                ) AS high_price_booking_start_user_count,
                countIf(
                    booking_start_at != no_event
                    AND booking_complete_at = no_event
                    AND nightly_price > {{high_price_threshold:Float64}}
                ) AS high_price_booking_abandon_user_count,
                countIf(
                    booking_complete_at != no_event
                    AND nightly_price > {{high_price_threshold:Float64}}
                ) AS high_price_booking_complete_user_count,
                quantileExactIf(0.5)(
                    ifNull(nightly_price, 0),
                    booking_start_at != no_event
                    AND booking_complete_at = no_event
                    AND isNotNull(nightly_price)
                ) AS booking_abandon_median_nightly_price,
                quantileExactIf(0.5)(
                    ifNull(nightly_price, 0),
                    booking_complete_at != no_event
                    AND isNotNull(nightly_price)
                ) AS booking_complete_median_nightly_price
            FROM audience
            """,
            parameters={
                "project_id": experiment.project_id,
                "promotion_run_id": experiment.promotion_run_id,
                "ad_experiment_id": experiment.ad_experiment_id,
                "denominator_event_name": _booking_conversion_denominator_event(
                    experiment
                ),
                "click_event_name": (
                    "campaign_redirect_click"
                    if experiment.channel == EMAIL_CHANNEL
                    else "promotion_click"
                ),
                "destination_ids": list(destination_ids),
                "evaluation_cutoff_at": evaluation_cutoff_at,
                "lookback_days": lookback_days,
                "high_price_threshold": 200000.0,
            },
        )
        return _booking_intent_cohort_from_result(result)


def _booking_conversion_denominator_event(experiment: AdExperimentRecord) -> str:
    if experiment.channel == EMAIL_CHANNEL:
        return "campaign_landing"
    return "promotion_click"


def _metric_count_from_result(result: Any) -> MetricCountRecord:
    rows = _clickhouse_rows(result)
    if not rows:
        return MetricCountRecord(numerator_count=0, denominator_count=0)
    row = rows[0]
    return MetricCountRecord(
        numerator_count=int(_clickhouse_value(row, "numerator_count", 0)),
        denominator_count=int(_clickhouse_value(row, "denominator_count", 1)),
    )


def _booking_metric_count_from_result(result: Any) -> MetricCountRecord:
    rows = _clickhouse_rows(result)
    if not rows:
        empty_funnel = EvaluationFunnelRecord(0, 0, 0, 0, 0, 0)
        return MetricCountRecord(0, 0, empty_funnel)
    row = rows[0]
    funnel = EvaluationFunnelRecord(
        response_count=int(_clickhouse_value(row, "response_count", 2)),
        hotel_search_count=int(_clickhouse_value(row, "hotel_search_count", 3)),
        hotel_detail_view_count=int(
            _clickhouse_value(row, "hotel_detail_view_count", 4)
        ),
        booking_start_count=int(_clickhouse_value(row, "booking_start_count", 5)),
        booking_complete_count=int(
            _clickhouse_value(row, "booking_complete_count", 6)
        ),
        fixture_response_count=int(
            _clickhouse_value(row, "fixture_response_count", 7)
        ),
    )
    return MetricCountRecord(
        numerator_count=int(_clickhouse_value(row, "numerator_count", 0)),
        denominator_count=int(_clickhouse_value(row, "denominator_count", 1)),
        funnel=funnel,
    )


def _booking_intent_cohort_from_result(result: Any) -> BookingIntentCohortRecord:
    rows = _clickhouse_rows(result)
    if not rows:
        return BookingIntentCohortRecord(0, 0, 0, 0, 0, 0, 0, None, None)
    row = rows[0]
    return BookingIntentCohortRecord(
        ad_click_count=int(_clickhouse_value(row, "ad_click_count", 0)),
        repeat_view_user_count=int(
            _clickhouse_value(row, "repeat_view_user_count", 1)
        ),
        repeat_view_booking_count=int(
            _clickhouse_value(row, "repeat_view_booking_count", 2)
        ),
        comparison_user_count=int(
            _clickhouse_value(row, "comparison_user_count", 3)
        ),
        comparison_booking_count=int(
            _clickhouse_value(row, "comparison_booking_count", 4)
        ),
        booking_abandon_user_count=int(
            _clickhouse_value(row, "booking_abandon_user_count", 5)
        ),
        booking_complete_user_count=int(
            _clickhouse_value(row, "booking_complete_user_count", 6)
        ),
        booking_abandon_median_revenue=_optional_decimal(
            _clickhouse_value(row, "booking_abandon_median_revenue", 7)
        ),
        booking_complete_median_revenue=_optional_decimal(
            _clickhouse_value(row, "booking_complete_median_revenue", 8)
        ),
        high_price_booking_start_user_count=int(
            _clickhouse_value(row, "high_price_booking_start_user_count", 9)
        ),
        high_price_booking_abandon_user_count=int(
            _clickhouse_value(row, "high_price_booking_abandon_user_count", 10)
        ),
        high_price_booking_complete_user_count=int(
            _clickhouse_value(row, "high_price_booking_complete_user_count", 11)
        ),
        booking_abandon_median_nightly_price=_optional_decimal(
            _clickhouse_value(row, "booking_abandon_median_nightly_price", 12)
        ),
        booking_complete_median_nightly_price=_optional_decimal(
            _clickhouse_value(row, "booking_complete_median_nightly_price", 13)
        ),
    )


def _optional_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))
