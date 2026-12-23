"""Insert synthetic user-response events for one promotion run into ClickHouse.

In the real product these rows arrive from the SDK through the event
collector. The demo has neither, so this script writes them directly into
raw_events; the contract's materialized views then derive the typed
promotion_touch_events and booking_outcome_events rows that the evaluation
queries read.

The events are deterministic. For every non-fallback ad experiment, ordered by
segment id, the first CLICK_RATE share of assigned users click the promotion.
Of those, the first segment books at BOOKING_RATE_FIRST (above the seeded 10%
goal) and the others at BOOKING_RATE_REST (below it), so the evaluation has
one experiment that meets the goal and one that does not.

Rows are written with source='fixture', the value the contract's own local
fixture uses. The evaluation reports such data as demo data, not as collected
events.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta

from app.config import load_settings
from app.db import create_clickhouse_client, create_postgres_connection
from app.decision.matcher import FALLBACK_SEGMENT_ID

CLICK_RATE = 0.30
BOOKING_RATE_FIRST = 0.15
BOOKING_RATE_REST = 0.04
WRITE_KEY = "demo-not-a-credential"
SCHEMA_VERSION = "hotel_rec_promo.v1"
COLUMNS = (
    "project_id",
    "write_key",
    "schema_version",
    "event_id",
    "event_name",
    "event_time",
    "source",
    "user_id",
    "session_id",
    "properties_json",
    "validation_status",
)


def load_experiments(connection, promotion_run_id: str) -> list[dict]:
    rows = connection.execute(
        """
        SELECT project_id, campaign_id, promotion_id, ad_experiment_id, segment_id,
               content_id, content_option_id, channel
        FROM ad_experiments
        WHERE promotion_run_id = %s AND segment_id <> %s
        ORDER BY segment_id
        """,
        (promotion_run_id, FALLBACK_SEGMENT_ID),
    ).fetchall()
    keys = (
        "project_id",
        "campaign_id",
        "promotion_id",
        "ad_experiment_id",
        "segment_id",
        "content_id",
        "content_option_id",
        "channel",
    )
    return [dict(zip(keys, row)) for row in rows]


def load_assigned_users(connection, promotion_run_id: str, ad_experiment_id: str) -> list[str]:
    rows = connection.execute(
        """
        SELECT user_id
        FROM user_segment_assignments
        WHERE promotion_run_id = %s AND ad_experiment_id = %s
        ORDER BY user_id
        """,
        (promotion_run_id, ad_experiment_id),
    ).fetchall()
    return [row[0] for row in rows]


def existing_event_count(client, promotion_run_id: str) -> int:
    result = client.query(
        "SELECT count() FROM promotion_touch_events "
        "WHERE promotion_run_id = {promotion_run_id:String}",
        parameters={"promotion_run_id": promotion_run_id},
    )
    return int(result.result_rows[0][0])


def build_rows(
    *,
    promotion_run_id: str,
    experiment: dict,
    users: list[str],
    booking_rate: float,
    base_time: datetime,
) -> tuple[list[tuple], dict[str, int]]:
    click_count = int(len(users) * CLICK_RATE)
    booking_count = int(click_count * booking_rate)
    properties = {
        "campaign_id": experiment["campaign_id"],
        "promotion_id": experiment["promotion_id"],
        "promotion_run_id": promotion_run_id,
        "ad_experiment_id": experiment["ad_experiment_id"],
        "segment_id": experiment["segment_id"],
        "promotion_channel": experiment["channel"],
        "content_id": experiment["content_id"],
        "content_option_id": experiment["content_option_id"],
    }
    rows: list[tuple] = []

    def add(user: str, event_name: str, offset_seconds: int, extra: dict | None = None) -> None:
        rows.append(
            (
                experiment["project_id"],
                WRITE_KEY,
                SCHEMA_VERSION,
                f"demo_{experiment['ad_experiment_id'][-8:]}_{event_name}_{user}",
                event_name,
                base_time + timedelta(seconds=offset_seconds),
                "fixture",
                user,
                f"session_{user}",
                json.dumps(properties | (extra or {}), separators=(",", ":")),
                "valid",
            )
        )

    for index, user in enumerate(users[:click_count]):
        add(user, "promotion_click", 0)
        add(user, "hotel_search", 30)
        if index < booking_count:
            booking = {"booking_id": f"booking_{user}", "hotel_id": "demo_hotel", "revenue": "120.00", "currency": "USD"}
            add(user, "hotel_detail_view", 60)
            add(user, "booking_start", 90, booking)
            add(user, "booking_complete", 120, booking)
    return rows, {"assigned": len(users), "clicked": click_count, "booked": booking_count}


def simulate(promotion_run_id: str) -> dict[str, dict[str, int]]:
    """Insert the events once per run and return the per-segment counts."""
    settings = load_settings()
    connection = create_postgres_connection(settings)
    try:
        experiments = load_experiments(connection, promotion_run_id)
        if not experiments:
            raise SystemExit(f"no ad experiments found for promotion run {promotion_run_id}")
        users_by_experiment = {
            experiment["ad_experiment_id"]: load_assigned_users(
                connection, promotion_run_id, experiment["ad_experiment_id"]
            )
            for experiment in experiments
        }
    finally:
        connection.close()

    client = create_clickhouse_client(settings)
    try:
        already_inserted = existing_event_count(client, promotion_run_id) > 0
        # Events sit a few minutes in the past so they fall before the evaluation cutoff.
        base_time = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
        summary: dict[str, dict[str, int]] = {}
        all_rows: list[tuple] = []
        for index, experiment in enumerate(experiments):
            rows, counts = build_rows(
                promotion_run_id=promotion_run_id,
                experiment=experiment,
                users=users_by_experiment[experiment["ad_experiment_id"]],
                booking_rate=BOOKING_RATE_FIRST if index == 0 else BOOKING_RATE_REST,
                base_time=base_time,
            )
            summary[experiment["segment_id"]] = counts
            all_rows.extend(rows)
        if not already_inserted and all_rows:
            client.insert("raw_events", all_rows, column_names=list(COLUMNS))
        summary["_meta"] = {"inserted_rows": 0 if already_inserted else len(all_rows)}
        return summary
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--promotion-run-id", required=True)
    args = parser.parse_args()
    summary = simulate(args.promotion_run_id)
    meta = summary.pop("_meta")
    if meta["inserted_rows"] == 0:
        print("events already exist for this run; nothing inserted")
    else:
        print(f"inserted {meta['inserted_rows']} raw events")
    for segment, counts in summary.items():
        print(f"  {segment}: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
