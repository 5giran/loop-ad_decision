"""The local demo stack must stay on the inputs the Run Contract Gate verifies.

The demo (compose.demo.yml, scripts/demo) is what a reviewer runs, and the
Gate is what proves the run API against a real PostgreSQL. If the two drift
apart, the demo would exercise a schema nobody verified. These tests pin the
demo to the Gate's committed baseline provenance and check the deterministic
parts of the demo data.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.demo import fetch_contract_schema, seed, simulate_events

ROOT = Path(__file__).resolve().parents[1]
PROVENANCE = json.loads(
    (ROOT / "tests/fixtures/run_contract_gate/baseline/provenance.json").read_text()
)
COMPOSE = (ROOT / "compose.demo.yml").read_text()


def test_demo_fetches_the_contract_revision_the_gate_pins():
    assert fetch_contract_schema.CONTRACT_SHA == PROVENANCE["contract_sha"]
    assert PROVENANCE["contract_sha"] in fetch_contract_schema.BASE_URL


def test_demo_verifies_the_postgres_schema_hash_the_gate_recorded():
    assert (
        fetch_contract_schema.SCHEMA_SHA256["postgres/schema.sql"] == PROVENANCE["ddl_sha256"]
    )


def test_fetch_refuses_a_schema_whose_hash_differs(tmp_path):
    with pytest.raises(fetch_contract_schema.SchemaMismatchError):
        fetch_contract_schema.fetch(
            "postgres/schema.sql",
            hashlib.sha256(b"expected").hexdigest(),
            tmp_path,
            downloader=lambda url: b"tampered",
        )

    # Nothing may be left behind for the database to load.
    assert list(tmp_path.rglob("*")) == []


def test_fetch_writes_a_verified_schema_and_then_reuses_it(tmp_path):
    content = b"CREATE TABLE example ();"
    expected = hashlib.sha256(content).hexdigest()
    calls = []

    def downloader(url):
        calls.append(url)
        return content

    first = fetch_contract_schema.fetch("postgres/schema.sql", expected, tmp_path, downloader=downloader)
    second = fetch_contract_schema.fetch("postgres/schema.sql", expected, tmp_path, downloader=downloader)

    assert (first, second) == ("downloaded", "cached")
    assert (tmp_path / "postgres/schema.sql").read_bytes() == content
    assert calls == [f"{fetch_contract_schema.BASE_URL}/postgres/schema.sql"]


def test_demo_runs_the_postgres_image_the_gate_runs():
    assert f"image: {PROVENANCE['postgres_image']}" in COMPOSE


def test_demo_compose_does_not_read_secrets_from_the_host():
    # Every value is written in the file, so nothing from the host shell or a
    # local .env file can reach the containers.
    assert "${" not in COMPOSE
    assert "env_file" not in COMPOSE


def test_split_users_assigns_every_user_to_exactly_one_segment():
    split = seed.split_users(2_000)

    assert list(split) == list(seed.SEGMENTS)
    assert sum(split.values()) == 2_000
    assert max(split.values()) - min(split.values()) <= 1


def test_first_promotion_keeps_the_ids_the_walkthrough_uses():
    first = seed.promotion_ids(1)

    assert first.promotion == seed.PROMOTION == "demo_promotion"
    assert first.segments == seed.SEGMENTS


def test_additional_promotions_share_no_id_with_each_other():
    promotions = [seed.promotion_ids(index) for index in range(1, 6)]
    ids = [
        value
        for promotion in promotions
        for value in (
            promotion.promotion,
            promotion.source_analysis,
            promotion.analysis,
            promotion.generation,
            *promotion.segments,
        )
    ]

    assert len(set(ids)) == len(ids)


def test_seeded_user_ids_sort_in_rank_order():
    ids = [seed.user_id("demo_segment_a", rank) for rank in (1, 2, 10, 100, 1_000_000)]

    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def _experiment() -> dict:
    return {
        "project_id": "demo_project",
        "campaign_id": "demo_campaign",
        "promotion_id": "demo_promotion",
        "ad_experiment_id": "adexp_demo_run_demo_segment_a_c8f36e58",
        "segment_id": "demo_segment_a",
        "content_id": "demo_segment_a_content",
        "content_option_id": "demo_segment_a_option",
        "channel": "onsite_banner",
    }


def _build(users: int, booking_rate: float):
    return simulate_events.build_rows(
        promotion_run_id="demo_run",
        experiment=_experiment(),
        users=[seed.user_id("demo_segment_a", rank) for rank in range(1, users + 1)],
        booking_rate=booking_rate,
        base_time=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_simulated_events_match_the_reported_counts():
    rows, counts = _build(users=1_000, booking_rate=0.15)
    names = [row[simulate_events.COLUMNS.index("event_name")] for row in rows]

    assert counts == {"assigned": 1_000, "clicked": 300, "booked": 45}
    assert names.count("promotion_click") == counts["clicked"]
    assert names.count("booking_complete") == counts["booked"]
    assert names.count("booking_start") == counts["booked"]


def test_simulated_events_carry_the_ids_the_evaluation_filters_on():
    rows, _ = _build(users=100, booking_rate=0.15)
    source = simulate_events.COLUMNS.index("source")
    properties = simulate_events.COLUMNS.index("properties_json")

    for row in rows:
        payload = json.loads(row[properties])
        assert payload["promotion_run_id"] == "demo_run"
        assert payload["ad_experiment_id"] == _experiment()["ad_experiment_id"]
        # 'fixture' makes the evaluation label the result as demo data.
        assert row[source] == "fixture"


def test_simulated_events_are_deterministic_and_have_unique_ids():
    first, _ = _build(users=500, booking_rate=0.04)
    second, _ = _build(users=500, booking_rate=0.04)
    event_id = simulate_events.COLUMNS.index("event_id")

    assert first == second
    assert len({row[event_id] for row in first}) == len(first)
