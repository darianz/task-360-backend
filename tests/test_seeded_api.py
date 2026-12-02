"""Tests for the optional seeded ledger."""

from datetime import UTC, datetime
from pathlib import Path

from app.database import Database
from app.service import AdmissionService
from scripts.run_seeded import (
    SEEDED_DAILY_LIMIT,
    SEEDED_FAILURE_ERROR,
    SEEDED_PROMPT,
    SEEDED_RESULT,
    SAMPLE_REQUESTS,
    seed_database,
    seeded_client_key,
)

QUOTA_DAY = "2026-12-02"
SEEDED_AT = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def stored_requests(database: Database) -> list[dict[str, str | None]]:
    with database.session() as connection:
        rows = connection.execute(
            """
            SELECT user_id, client_key, prompt_hash, state, result, error
            FROM requests
            ORDER BY user_id, client_key
            """
        ).fetchall()
    return [dict(row) for row in rows]


def test_seed_records_exhausted_and_partial_usage(tmp_path: Path) -> None:
    database = Database(tmp_path / "seeded-usage.db")

    assert not database.path.exists()
    assert seed_database(database, now=SEEDED_AT) == QUOTA_DAY

    with database.session() as connection:
        stored_limit = connection.execute(
            "SELECT daily_limit FROM quota_days WHERE quota_day = ?",
            (QUOTA_DAY,),
        ).fetchone()["daily_limit"]
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
        limit_consumed = database.count_usage(
            connection,
            user_id="user-limit",
            quota_day=QUOTA_DAY,
        )
        active_consumed = database.count_usage(
            connection,
            user_id="user-active",
            quota_day=QUOTA_DAY,
        )

    prompt_hash = AdmissionService.fingerprint_prompt(SEEDED_PROMPT)
    assert stored_limit == SEEDED_DAILY_LIMIT
    assert usage_count == len(SAMPLE_REQUESTS)
    assert limit_consumed == 2
    assert active_consumed == 1
    assert stored_requests(database) == [
        {
            "user_id": "user-active",
            "client_key": seeded_client_key("seed-success", QUOTA_DAY),
            "prompt_hash": prompt_hash,
            "state": "succeeded",
            "result": SEEDED_RESULT,
            "error": None,
        },
        {
            "user_id": "user-limit",
            "client_key": seeded_client_key("seed-failure", QUOTA_DAY),
            "prompt_hash": prompt_hash,
            "state": "failed",
            "result": None,
            "error": SEEDED_FAILURE_ERROR,
        },
        {
            "user_id": "user-limit",
            "client_key": seeded_client_key("seed-success", QUOTA_DAY),
            "prompt_hash": prompt_hash,
            "state": "succeeded",
            "result": SEEDED_RESULT,
            "error": None,
        },
    ]


def test_seed_repeat_does_not_add_charges(tmp_path: Path) -> None:
    database = Database(tmp_path / "seeded-usage.db")

    seed_database(database, now=SEEDED_AT)
    assert seed_database(database, now=SEEDED_AT) == QUOTA_DAY

    with database.session() as connection:
        request_count = connection.execute(
            "SELECT COUNT(*) FROM requests"
        ).fetchone()[0]
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
        limit_consumed = database.count_usage(
            connection,
            user_id="user-limit",
            quota_day=QUOTA_DAY,
        )
        active_consumed = database.count_usage(
            connection,
            user_id="user-active",
            quota_day=QUOTA_DAY,
        )

    assert request_count == len(SAMPLE_REQUESTS)
    assert usage_count == len(SAMPLE_REQUESTS)
    assert limit_consumed == 2
    assert active_consumed == 1


def test_seed_on_a_later_day_preserves_the_earlier_day(tmp_path: Path) -> None:
    database = Database(tmp_path / "seeded-usage.db")
    next_day = "2026-12-03"

    seed_database(database, now=SEEDED_AT)
    assert seed_database(
        database,
        now=datetime(2026, 12, 3, 0, 0, tzinfo=UTC),
    ) == next_day

    with database.session() as connection:
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
        first_limit = database.count_usage(
            connection,
            user_id="user-limit",
            quota_day=QUOTA_DAY,
        )
        first_active = database.count_usage(
            connection,
            user_id="user-active",
            quota_day=QUOTA_DAY,
        )
        next_limit = database.count_usage(
            connection,
            user_id="user-limit",
            quota_day=next_day,
        )
        next_active = database.count_usage(
            connection,
            user_id="user-active",
            quota_day=next_day,
        )

    assert usage_count == len(SAMPLE_REQUESTS) * 2
    assert first_limit == 2
    assert first_active == 1
    assert next_limit == 2
    assert next_active == 1
