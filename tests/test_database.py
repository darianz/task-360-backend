"""Tests for the SQLite schema and repository primitives."""

import asyncio
from pathlib import Path
import sqlite3

import pytest

from app.config import Settings
from app.database import Database
from app.main import create_app

QUOTA_DAY = "2026-12-02"
ACCEPTED_AT = "2026-12-02T12:00:00Z"
PROMPT_HASH = "a" * 64


def insert_admission(
    database: Database,
    *,
    request_id: str = "request-1",
    user_id: str = "user-1",
    client_key: str = "key-1",
) -> None:
    with database.session() as connection:
        database.get_or_create_quota_day(
            connection,
            quota_day=QUOTA_DAY,
            daily_limit=2,
        )
        database.insert_request(
            connection,
            request_id=request_id,
            user_id=user_id,
            client_key=client_key,
            prompt_hash=PROMPT_HASH,
            quota_day=QUOTA_DAY,
            accepted_at=ACCEPTED_AT,
        )
        database.insert_usage_event(
            connection,
            request_id=request_id,
            accepted_at=ACCEPTED_AT,
        )


def test_connection_policy_and_schema(database: Database) -> None:
    with database.session() as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        indexes = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        triggers = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            )
        }

        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 1000

    assert {
        "quota_days",
        "requests",
        "usage_events",
        "rejection_events",
    } <= tables
    assert {
        "idx_requests_user_quota_day",
        "idx_rejection_events_user_quota_day",
        "idx_rejection_events_status_code",
    } <= indexes
    assert {
        "usage_events_reject_update",
        "usage_events_reject_delete",
        "rejection_events_reject_update",
        "rejection_events_reject_delete",
    } <= triggers


def test_application_lifespan_initializes_fresh_database(
    settings: Settings,
) -> None:
    database_path = Path(settings.database_path)
    application = create_app(settings=settings)

    async def run_lifespan() -> None:
        async with application.router.lifespan_context(application):
            pass

    assert not database_path.exists()
    asyncio.run(run_lifespan())
    assert database_path.exists()

    with application.state.database.session() as connection:
        table_count = connection.execute(
            """
            SELECT COUNT(*)
            FROM sqlite_master
            WHERE type = 'table'
              AND name IN (
                  'quota_days', 'requests', 'usage_events', 'rejection_events'
              )
            """
        ).fetchone()[0]
    assert table_count == 4


def test_initialization_is_idempotent_and_preserves_data(
    database: Database,
) -> None:
    with database.session() as connection:
        database.get_or_create_quota_day(
            connection,
            quota_day=QUOTA_DAY,
            daily_limit=2,
        )

    database.initialize()

    with database.session() as connection:
        stored_limit = connection.execute(
            "SELECT daily_limit FROM quota_days WHERE quota_day = ?",
            (QUOTA_DAY,),
        ).fetchone()["daily_limit"]
    assert stored_limit == 2


def test_foreign_keys_are_enforced(database: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        with database.session() as connection:
            database.insert_usage_event(
                connection,
                request_id="missing-request",
                accepted_at=ACCEPTED_AT,
            )


def test_duplicate_user_key_is_rejected(database: Database) -> None:
    insert_admission(database)

    with pytest.raises(sqlite3.IntegrityError):
        with database.session() as connection:
            database.insert_request(
                connection,
                request_id="request-2",
                user_id="user-1",
                client_key="key-1",
                prompt_hash="b" * 64,
                quota_day=QUOTA_DAY,
                accepted_at=ACCEPTED_AT,
            )


def test_duplicate_usage_event_is_rejected(database: Database) -> None:
    insert_admission(database)

    with pytest.raises(sqlite3.IntegrityError):
        with database.session() as connection:
            database.insert_usage_event(
                connection,
                request_id="request-1",
                accepted_at=ACCEPTED_AT,
            )


def test_usage_event_update_is_rejected(database: Database) -> None:
    insert_admission(database)

    with pytest.raises(sqlite3.IntegrityError, match="usage_events are immutable"):
        with database.session() as connection:
            connection.execute(
                "UPDATE usage_events SET accepted_at = ? WHERE request_id = ?",
                ("2026-12-02T12:00:01Z", "request-1"),
            )

    with database.session() as connection:
        stored = connection.execute(
            "SELECT accepted_at FROM usage_events WHERE request_id = ?",
            ("request-1",),
        ).fetchone()
    assert stored["accepted_at"] == ACCEPTED_AT


def test_usage_event_delete_is_rejected(database: Database) -> None:
    insert_admission(database)

    with pytest.raises(sqlite3.IntegrityError, match="usage_events are immutable"):
        with database.session() as connection:
            connection.execute(
                "DELETE FROM usage_events WHERE request_id = ?",
                ("request-1",),
            )

    with database.session() as connection:
        event_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
    assert event_count == 1


def test_rejection_event_insert_update_and_delete(
    database: Database,
) -> None:
    with database.session() as connection:
        rejection_id = database.insert_rejection_event(
            connection,
            rejection_id="rejection-1",
            occurred_at=ACCEPTED_AT,
            quota_day=QUOTA_DAY,
            status_code=422,
            reason_code="invalid_prompt",
            user_id="user-1",
            client_key="key-1",
        )

    assert rejection_id == "rejection-1"

    with pytest.raises(
        sqlite3.IntegrityError,
        match="rejection_events are immutable",
    ):
        with database.session() as connection:
            connection.execute(
                """
                UPDATE rejection_events
                SET reason_code = ?
                WHERE rejection_id = ?
                """,
                ("invalid_request", rejection_id),
            )

    with pytest.raises(
        sqlite3.IntegrityError,
        match="rejection_events are immutable",
    ):
        with database.session() as connection:
            connection.execute(
                "DELETE FROM rejection_events WHERE rejection_id = ?",
                (rejection_id,),
            )

    with database.session() as connection:
        stored = connection.execute(
            """
            SELECT status_code, reason_code
            FROM rejection_events
            WHERE rejection_id = ?
            """,
            (rejection_id,),
        ).fetchone()
    assert stored is not None
    assert dict(stored) == {
        "status_code": 422,
        "reason_code": "invalid_prompt",
    }


@pytest.mark.parametrize(
    "event",
    [
        {"status_code": 500, "reason_code": "storage_error"},
        {
            "status_code": 422,
            "reason_code": "invalid_prompt",
            "daily_limit": 0,
        },
        {
            "status_code": 429,
            "reason_code": "quota_exhausted",
            "quota_day": QUOTA_DAY,
            "client_key": "key-1",
            "prompt_hash": PROMPT_HASH,
            "daily_limit": 0,
            "consumed": 0,
        },
        {
            "status_code": 429,
            "reason_code": "quota_exhausted",
            "quota_day": QUOTA_DAY,
            "user_id": "user-1",
            "client_key": "key-1",
            "prompt_hash": "too-short",
            "daily_limit": 0,
            "consumed": 0,
        },
    ],
)
def test_rejection_event_constraints(
    database: Database,
    event: dict[str, object],
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        with database.session() as connection:
            database.insert_rejection_event(
                connection,
                rejection_id="rejection-1",
                occurred_at=ACCEPTED_AT,
                **event,
            )


def test_check_ready_succeeds_only_with_complete_schema(
    database: Database,
    tmp_path: Path,
) -> None:
    database.check_ready()

    uninitialized = Database(tmp_path / "uninitialized.db")
    with pytest.raises(sqlite3.OperationalError, match="schema is not ready"):
        uninitialized.check_ready()

    with pytest.raises(sqlite3.OperationalError):
        Database(tmp_path).check_ready()


def test_repository_operations_cover_request_lifecycle(
    database: Database,
) -> None:
    insert_admission(database)

    with database.session() as connection:
        stored_limit = database.get_or_create_quota_day(
            connection,
            quota_day=QUOTA_DAY,
            daily_limit=99,
        )
        request = database.get_request(
            connection,
            user_id="user-1",
            client_key="key-1",
        )
        consumed = database.count_usage(
            connection,
            user_id="user-1",
            quota_day=QUOTA_DAY,
        )
        outcome_updated = database.update_request_outcome(
            connection,
            request_id="request-1",
            state="succeeded",
            result="done",
        )
        outcome_updated_twice = database.update_request_outcome(
            connection,
            request_id="request-1",
            state="failed",
            error="late failure",
        )
        completed_request = database.get_request(
            connection,
            user_id="user-1",
            client_key="key-1",
        )

    assert stored_limit == 2
    assert request is not None
    assert request["state"] == "accepted"
    assert consumed == 1
    assert outcome_updated is True
    assert outcome_updated_twice is False
    assert completed_request is not None
    assert completed_request["state"] == "succeeded"
    assert completed_request["result"] == "done"
