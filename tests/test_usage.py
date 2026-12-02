"""HTTP tests for current usage and UTC quota periods."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI
import httpx

from app.config import Settings
from app.database import Database
from app.main import create_app

QUOTA_DAY = "2026-12-02"
ACCEPTED_AT = "2026-12-02T12:00:00Z"


async def fetch_usage(application: FastAPI, user_id: str) -> httpx.Response:
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            return await client.get(f"/users/{user_id}/usage")


async def submit_request(
    application: FastAPI,
    *,
    user_id: str,
    client_key: str,
    prompt: str,
) -> httpx.Response:
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            return await client.post(
                f"/users/{user_id}/requests",
                headers={"Idempotency-Key": client_key},
                json={"prompt": prompt},
            )


def get_usage(application: FastAPI, user_id: str) -> httpx.Response:
    return asyncio.run(fetch_usage(application, user_id))


def record_usage(
    database: Database,
    *,
    request_id: str,
    user_id: str,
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
            client_key=f"key-{request_id}",
            prompt_hash="a" * 64,
            quota_day=QUOTA_DAY,
            accepted_at=ACCEPTED_AT,
        )
        database.insert_usage_event(
            connection,
            request_id=request_id,
            accepted_at=ACCEPTED_AT,
        )


def test_fresh_user_receives_full_allowance(app: FastAPI) -> None:
    response = get_usage(app, "user-42")

    assert response.status_code == 200
    assert response.json() == {
        "user_id": "user-42",
        "period_start": "2026-12-02T00:00:00Z",
        "period_end": "2026-12-03T00:00:00Z",
        "limit": 2,
        "consumed": 0,
        "remaining": 2,
    }


def test_usage_reads_do_not_consume_credits(
    app: FastAPI,
    database: Database,
) -> None:
    assert get_usage(app, "user-42").status_code == 200
    assert get_usage(app, "user-42").status_code == 200

    with database.session() as connection:
        consumed = database.count_usage(
            connection,
            user_id="user-42",
            quota_day=QUOTA_DAY,
        )
    assert consumed == 0


def test_usage_is_isolated_per_user(
    app: FastAPI,
    database: Database,
) -> None:
    record_usage(database, request_id="request-1", user_id="user-1")

    user_one = get_usage(app, "user-1").json()
    user_two = get_usage(app, "user-2").json()

    assert user_one["consumed"] == 1
    assert user_one["remaining"] == 1
    assert user_two["consumed"] == 0
    assert user_two["remaining"] == 2


def test_existing_daily_limit_survives_restart_and_config_change(
    tmp_path: Path,
    fixed_clock: Callable[[], datetime],
) -> None:
    database_path = tmp_path / "usage.db"
    first_app = create_app(
        settings=Settings(daily_limit=2, database_path=database_path),
        clock=fixed_clock,
    )
    restarted_app = create_app(
        settings=Settings(daily_limit=99, database_path=database_path),
        clock=fixed_clock,
    )

    assert get_usage(first_app, "user-1").json()["limit"] == 2
    restarted_usage = get_usage(restarted_app, "user-1").json()

    assert restarted_usage["limit"] == 2
    assert restarted_usage["remaining"] == 2


def test_admitted_usage_survives_application_restart(
    tmp_path: Path,
    fixed_clock: Callable[[], datetime],
) -> None:
    async def deterministic_simulator(_prompt: str) -> str:
        return "Hello!"

    database_path = tmp_path / "usage.db"
    settings = Settings(daily_limit=2, database_path=database_path)
    first_app = create_app(
        settings=settings,
        clock=fixed_clock,
        simulator=deterministic_simulator,
    )

    admission = asyncio.run(
        submit_request(
            first_app,
            user_id="user-1",
            client_key="key-1",
            prompt="Say hello.",
        )
    )
    assert admission.status_code == 200

    restarted_app = create_app(settings=settings, clock=fixed_clock)
    usage = get_usage(restarted_app, "user-1")

    assert usage.status_code == 200
    assert usage.json()["consumed"] == 1
    assert usage.json()["remaining"] == 1

    with Database(database_path).session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0] == 1


def test_midnight_uses_a_new_quota_day(tmp_path: Path) -> None:
    database_path = tmp_path / "usage.db"
    day_one = create_app(
        settings=Settings(daily_limit=2, database_path=database_path),
        clock=lambda: datetime(2026, 12, 2, 23, 59, 59, tzinfo=UTC),
    )
    day_two = create_app(
        settings=Settings(daily_limit=3, database_path=database_path),
        clock=lambda: datetime(2026, 12, 3, 0, 0, 0, tzinfo=UTC),
    )

    first_period = get_usage(day_one, "user-1").json()
    next_period = get_usage(day_two, "user-1").json()

    assert first_period["period_start"] == "2026-12-02T00:00:00Z"
    assert first_period["period_end"] == "2026-12-03T00:00:00Z"
    assert first_period["limit"] == 2
    assert next_period["period_start"] == "2026-12-03T00:00:00Z"
    assert next_period["period_end"] == "2026-12-04T00:00:00Z"
    assert next_period["limit"] == 3
