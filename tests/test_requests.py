"""HTTP and transaction tests for request admission."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import sqlite3

from fastapi import FastAPI
import httpx
import pytest

from app.config import Settings
from app.database import Database
from app.main import Simulator, create_app
from app.service import AdmissionService

QUOTA_DAY = "2026-12-02"


async def submit(
    application: FastAPI,
    *,
    user_id: str = "user-1",
    prompt: str = "hello",
    client_key: str | None = "key-1",
) -> httpx.Response:
    headers = {}
    if client_key is not None:
        headers["Idempotency-Key"] = client_key

    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            return await client.post(
                f"/users/{user_id}/requests",
                headers=headers,
                json={"prompt": prompt},
            )


def submit_sync(application: FastAPI, **kwargs: object) -> httpx.Response:
    return asyncio.run(submit(application, **kwargs))


def table_count(database: Database, table: str) -> int:
    with database.session() as connection:
        return int(
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        )


def test_valid_request_atomically_records_request_and_usage(
    app: FastAPI,
    database: Database,
    simulator_spy: tuple[Simulator, list[str]],
) -> None:
    prompt = "  Héllo 🌍  "
    response = submit_sync(app, prompt=prompt)

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "succeeded"
    assert body["charged"] is True
    assert body["request_id"]
    assert body["result"] == "Hello!"
    assert "error" not in body

    with database.session() as connection:
        request = database.get_request(
            connection,
            user_id="user-1",
            client_key="key-1",
        )
        usage = connection.execute(
            "SELECT request_id, accepted_at, credits FROM usage_events"
        ).fetchone()

    assert request is not None
    assert request["request_id"] == body["request_id"]
    assert request["prompt_hash"] == sha256(prompt.encode("utf-8")).hexdigest()
    assert usage["request_id"] == body["request_id"]
    assert usage["accepted_at"] == request["accepted_at"]
    assert usage["credits"] == 1
    assert request["state"] == "succeeded"
    assert request["result"] == "Hello!"
    assert all(
        stored_value is None or prompt not in stored_value
        for stored_value in (
            request["prompt_hash"],
            request["result"],
            request["error"],
        )
    )
    assert simulator_spy[1] == [prompt]


@pytest.mark.parametrize(
    (
        "user_id",
        "prompt",
        "client_key",
        "reason_code",
        "stored_user_id",
        "stored_client_key",
        "has_prompt_hash",
    ),
    [
        (
            "user-1",
            "",
            "key-1",
            "invalid_prompt",
            "user-1",
            "key-1",
            False,
        ),
        (
            "user-1",
            "   ",
            "key-1",
            "invalid_prompt",
            "user-1",
            "key-1",
            False,
        ),
        (
            "user-1",
            "hello",
            None,
            "missing_idempotency_key",
            "user-1",
            None,
            True,
        ),
        (
            "user-1",
            "hello",
            "   ",
            "invalid_idempotency_key",
            "user-1",
            None,
            True,
        ),
        (
            " ",
            "hello",
            "key-1",
            "invalid_user_id",
            None,
            "key-1",
            True,
        ),
    ],
)
def test_invalid_input_returns_422_without_a_charge(
    app: FastAPI,
    database: Database,
    user_id: str,
    prompt: str,
    client_key: str | None,
    reason_code: str,
    stored_user_id: str | None,
    stored_client_key: str | None,
    has_prompt_hash: bool,
) -> None:
    response = submit_sync(
        app,
        user_id=user_id,
        prompt=prompt,
        client_key=client_key,
    )

    assert response.status_code == 422
    assert table_count(database, "requests") == 0
    assert table_count(database, "usage_events") == 0
    with database.session() as connection:
        rejection = connection.execute(
            "SELECT * FROM rejection_events"
        ).fetchone()
        rejection_count = connection.execute(
            "SELECT COUNT(*) FROM rejection_events"
        ).fetchone()[0]

    assert rejection_count == 1
    assert rejection is not None
    assert rejection["status_code"] == 422
    assert rejection["reason_code"] == reason_code
    assert rejection["user_id"] == stored_user_id
    assert rejection["client_key"] == stored_client_key
    assert rejection["quota_day"] == QUOTA_DAY
    assert rejection["daily_limit"] is None
    assert rejection["consumed"] is None
    expected_prompt_hash = (
        sha256(prompt.encode("utf-8")).hexdigest()
        if has_prompt_hash
        else None
    )
    assert rejection["prompt_hash"] == expected_prompt_hash
    assert "prompt" not in rejection.keys()
    if prompt:
        assert all(
            prompt not in str(stored_value)
            for stored_value in rejection
            if stored_value is not None
        )


def test_validation_response_survives_rejection_audit_failure(
    app: FastAPI,
    database: Database,
) -> None:
    with database.session() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_rejection_audit
            BEFORE INSERT ON rejection_events
            BEGIN
                SELECT RAISE(ABORT, 'forced rejection audit failure');
            END
            """
        )

    response = submit_sync(app, prompt="")

    assert response.status_code == 422
    assert response.json()["detail"]
    assert table_count(database, "requests") == 0
    assert table_count(database, "usage_events") == 0
    assert table_count(database, "rejection_events") == 0


def test_zero_limit_rejects_and_persists_the_daily_policy(
    tmp_path: Path,
    fixed_clock: Callable[[], datetime],
) -> None:
    database = Database(tmp_path / "usage.db")
    application = create_app(
        settings=Settings(daily_limit=0, database_path=database.path),
        clock=fixed_clock,
        database=database,
    )

    response = submit_sync(application)

    assert response.status_code == 429
    assert response.json()["detail"]["limit"] == 0
    assert table_count(database, "requests") == 0
    assert table_count(database, "usage_events") == 0
    with database.session() as connection:
        stored_limit = connection.execute(
            "SELECT daily_limit FROM quota_days WHERE quota_day = ?",
            (QUOTA_DAY,),
        ).fetchone()["daily_limit"]
        rejection = connection.execute(
            "SELECT * FROM rejection_events"
        ).fetchone()
    assert stored_limit == 0
    assert rejection is not None
    assert rejection["status_code"] == 429
    assert rejection["reason_code"] == "quota_exhausted"
    assert rejection["user_id"] == "user-1"
    assert rejection["client_key"] == "key-1"
    assert rejection["prompt_hash"] == sha256(b"hello").hexdigest()
    assert rejection["quota_day"] == QUOTA_DAY
    assert rejection["daily_limit"] == 0
    assert rejection["consumed"] == 0


def test_quota_is_per_user_and_replay_is_checked_before_quota(
    tmp_path: Path,
    fixed_clock: Callable[[], datetime],
) -> None:
    database = Database(tmp_path / "usage.db")
    application = create_app(
        settings=Settings(
            daily_limit=1,
            database_path=database.path,
            simulator_failure_rate=0.0,
            simulator_min_delay_ms=0,
            simulator_max_delay_ms=0,
        ),
        clock=fixed_clock,
        database=database,
    )

    first = submit_sync(application, user_id="user-1", client_key="key-1")
    replay = submit_sync(application, user_id="user-1", client_key="key-1")
    rejected = submit_sync(application, user_id="user-1", client_key="key-2")
    other_user = submit_sync(
        application,
        user_id="user-2",
        client_key="key-1",
    )

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json()["request_id"] == first.json()["request_id"]
    assert rejected.status_code == 429
    assert other_user.status_code == 200

    with database.session() as connection:
        assert database.count_usage(
            connection,
            user_id="user-1",
            quota_day=QUOTA_DAY,
        ) == 1
        assert database.count_usage(
            connection,
            user_id="user-2",
            quota_day=QUOTA_DAY,
        ) == 1
        rejection_count = connection.execute(
            "SELECT COUNT(*) FROM rejection_events"
        ).fetchone()[0]
        rejection = connection.execute(
            """
            SELECT client_key, status_code
            FROM rejection_events
            """
        ).fetchone()

    assert rejection_count == 1
    assert rejection is not None
    assert rejection["client_key"] == "key-2"
    assert rejection["status_code"] == 429


def test_quota_rejected_key_can_be_admitted_on_a_later_day(
    tmp_path: Path,
) -> None:
    current_time = {
        "value": datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
    }

    def clock() -> datetime:
        return current_time["value"]

    database = Database(tmp_path / "usage.db")
    application = create_app(
        settings=Settings(
            daily_limit=1,
            database_path=database.path,
            simulator_failure_rate=0.0,
            simulator_min_delay_ms=0,
            simulator_max_delay_ms=0,
        ),
        clock=clock,
        database=database,
    )

    first = submit_sync(application, client_key="key-1")
    rejected = submit_sync(application, client_key="reusable-key")
    current_time["value"] = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    admitted = submit_sync(application, client_key="reusable-key")

    assert first.status_code == 200
    assert rejected.status_code == 429
    assert admitted.status_code == 200

    with database.session() as connection:
        reusable_request = database.get_request(
            connection,
            user_id="user-1",
            client_key="reusable-key",
        )
        rejection_count = connection.execute(
            """
            SELECT COUNT(*)
            FROM rejection_events
            WHERE client_key = 'reusable-key'
            """
        ).fetchone()[0]
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]

    assert reusable_request is not None
    assert reusable_request["quota_day"] == "2026-12-03"
    assert rejection_count == 1
    assert usage_count == 2


def test_evidence_failure_rolls_back_request(
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    with database.session() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_usage_event
            BEFORE INSERT ON usage_events
            BEGIN
                SELECT RAISE(ABORT, 'forced evidence failure');
            END
            """
        )

    service = AdmissionService(
        database=database,
        daily_limit=2,
        clock=fixed_clock,
        request_id_factory=lambda: "request-1",
    )

    with pytest.raises(sqlite3.IntegrityError, match="forced evidence failure"):
        service.admit(
            user_id="user-1",
            client_key="key-1",
            prompt="hello",
        )

    assert table_count(database, "requests") == 0
    assert table_count(database, "usage_events") == 0


def test_completed_replay_returns_same_outcome_without_new_work(
    app: FastAPI,
    database: Database,
    simulator_spy: tuple[Simulator, list[str]],
) -> None:
    first = submit_sync(app, prompt="hello", client_key="key-1")
    replay = submit_sync(app, prompt="hello", client_key="key-1")

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert table_count(database, "requests") == 1
    assert table_count(database, "usage_events") == 1
    assert simulator_spy[1] == ["hello"]


def test_changed_prompt_with_same_key_returns_conflict(
    app: FastAPI,
    database: Database,
    simulator_spy: tuple[Simulator, list[str]],
) -> None:
    first = submit_sync(app, prompt="original", client_key="key-1")
    conflict = submit_sync(app, prompt="changed", client_key="key-1")

    assert first.status_code == 200
    assert conflict.status_code == 409
    assert "different prompt" in conflict.json()["detail"]
    assert table_count(database, "requests") == 1
    assert table_count(database, "usage_events") == 1
    assert simulator_spy[1] == ["original"]


def test_fresh_keys_are_charged_and_keys_are_scoped_per_user(
    app: FastAPI,
    database: Database,
    simulator_spy: tuple[Simulator, list[str]],
) -> None:
    first = submit_sync(
        app,
        user_id="user-1",
        prompt="same prompt",
        client_key="shared-key",
    )
    fresh_key = submit_sync(
        app,
        user_id="user-1",
        prompt="same prompt",
        client_key="fresh-key",
    )
    other_user = submit_sync(
        app,
        user_id="user-2",
        prompt="same prompt",
        client_key="shared-key",
    )

    assert first.status_code == 200
    assert fresh_key.status_code == 200
    assert other_user.status_code == 200
    assert len(
        {
            first.json()["request_id"],
            fresh_key.json()["request_id"],
            other_user.json()["request_id"],
        }
    ) == 3

    with database.session() as connection:
        assert database.count_usage(
            connection,
            user_id="user-1",
            quota_day=QUOTA_DAY,
        ) == 2
        assert database.count_usage(
            connection,
            user_id="user-2",
            quota_day=QUOTA_DAY,
        ) == 1
    assert simulator_spy[1] == ["same prompt"] * 3


def test_replay_after_midnight_stays_on_original_quota_day(
    tmp_path: Path,
) -> None:
    current_time = {
        "value": datetime(2026, 12, 2, 23, 59, 59, tzinfo=UTC)
    }
    simulator_calls: list[str] = []

    def clock() -> datetime:
        return current_time["value"]

    async def simulator(prompt: str) -> str:
        simulator_calls.append(prompt)
        return "stored result"

    database = Database(tmp_path / "usage.db")
    application = create_app(
        settings=Settings(daily_limit=2, database_path=database.path),
        clock=clock,
        simulator=simulator,
        database=database,
    )

    first = submit_sync(application, prompt="hello", client_key="key-1")
    current_time["value"] = datetime(2026, 12, 3, 0, 0, 0, tzinfo=UTC)
    replay = submit_sync(application, prompt="hello", client_key="key-1")

    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert simulator_calls == ["hello"]

    with database.session() as connection:
        request = database.get_request(
            connection,
            user_id="user-1",
            client_key="key-1",
        )
        day_one_usage = database.count_usage(
            connection,
            user_id="user-1",
            quota_day="2026-12-02",
        )
        day_two_usage = database.count_usage(
            connection,
            user_id="user-1",
            quota_day="2026-12-03",
        )

    assert request is not None
    assert request["quota_day"] == "2026-12-02"
    assert day_one_usage == 1
    assert day_two_usage == 0
