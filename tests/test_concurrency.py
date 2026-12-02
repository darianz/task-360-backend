"""Concurrency tests for the final-credit admission race."""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import httpx

from app.config import Settings
from app.database import Database
from app.main import create_app
from app.service import AdmissionService, QuotaExceeded

QUOTA_DAY = "2026-12-02"


def test_two_requests_racing_for_final_credit_admit_exactly_one(
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    service = AdmissionService(
        database=database,
        daily_limit=1,
        clock=fixed_clock,
    )
    start = Barrier(2)

    def attempt(client_key: str) -> str:
        start.wait()
        try:
            service.admit(
                user_id="user-1",
                client_key=client_key,
                prompt=f"prompt for {client_key}",
            )
        except QuotaExceeded:
            return "rejected"
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(
            executor.map(
                attempt,
                ("key-1", "key-2"),
            )
        )

    assert sorted(outcomes) == ["accepted", "rejected"]
    with database.session() as connection:
        request_count = connection.execute(
            "SELECT COUNT(*) FROM requests"
        ).fetchone()[0]
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
        rejection_count = connection.execute(
            "SELECT COUNT(*) FROM rejection_events"
        ).fetchone()[0]
        consumed = database.count_usage(
            connection,
            user_id="user-1",
            quota_day=QUOTA_DAY,
        )

    assert request_count == 1
    assert usage_count == 1
    assert rejection_count == 1
    assert consumed == 1


def test_two_http_clients_racing_for_final_credit_execute_once(
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    simulator_calls: list[str] = []

    async def deterministic_simulator(prompt: str) -> str:
        simulator_calls.append(prompt)
        await asyncio.sleep(0)
        return "Hello!"

    application = create_app(
        settings=Settings(daily_limit=1, database_path=database.path),
        database=database,
        clock=fixed_clock,
        simulator=deterministic_simulator,
    )

    async def scenario() -> list[httpx.Response]:
        async with application.router.lifespan_context(application):
            first_transport = httpx.ASGITransport(app=application)
            second_transport = httpx.ASGITransport(app=application)
            async with (
                httpx.AsyncClient(
                    transport=first_transport,
                    base_url="http://test",
                ) as first_client,
                httpx.AsyncClient(
                    transport=second_transport,
                    base_url="http://test",
                ) as second_client,
            ):
                return await asyncio.gather(
                    first_client.post(
                        "/users/user-1/requests",
                        headers={"Idempotency-Key": "key-1"},
                        json={"prompt": "first prompt"},
                    ),
                    second_client.post(
                        "/users/user-1/requests",
                        headers={"Idempotency-Key": "key-2"},
                        json={"prompt": "second prompt"},
                    ),
                )

    responses = asyncio.run(scenario())

    assert sorted(response.status_code for response in responses) == [200, 429]
    assert len(simulator_calls) == 1

    with database.session() as connection:
        request_count = connection.execute(
            "SELECT COUNT(*) FROM requests"
        ).fetchone()[0]
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
        rejection_count = connection.execute(
            "SELECT COUNT(*) FROM rejection_events"
        ).fetchone()[0]

    assert request_count == 1
    assert usage_count == 1
    assert rejection_count == 1


def test_in_flight_duplicate_returns_202_and_runs_simulator_once(
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response, int]:
        simulation_started = asyncio.Event()
        release_simulation = asyncio.Event()
        simulation_calls = 0

        async def slow_simulator(_prompt: str) -> str:
            nonlocal simulation_calls
            simulation_calls += 1
            simulation_started.set()
            await release_simulation.wait()
            return "finished"

        application = create_app(
            settings=Settings(
                daily_limit=2,
                database_path=database.path,
                simulator_failure_rate=0.0,
                simulator_min_delay_ms=0,
                simulator_max_delay_ms=0,
            ),
            database=database,
            clock=fixed_clock,
            simulator=slow_simulator,
        )

        async with application.router.lifespan_context(application):
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                request = {
                    "url": "/users/user-1/requests",
                    "headers": {"Idempotency-Key": "shared-key"},
                    "json": {"prompt": "hello"},
                }
                first_task = asyncio.create_task(client.post(**request))
                await asyncio.wait_for(simulation_started.wait(), timeout=2)
                try:
                    duplicate = await asyncio.wait_for(
                        client.post(**request),
                        timeout=2,
                    )
                finally:
                    release_simulation.set()
                first = await asyncio.wait_for(first_task, timeout=2)

        return first, duplicate, simulation_calls

    first, duplicate, simulation_calls = asyncio.run(scenario())

    assert first.status_code == 200
    assert duplicate.status_code == 202
    assert duplicate.json()["state"] == "accepted"
    assert duplicate.json()["request_id"] == first.json()["request_id"]
    assert simulation_calls == 1

    with database.session() as connection:
        request_count = connection.execute(
            "SELECT COUNT(*) FROM requests"
        ).fetchone()[0]
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
        rejection_count = connection.execute(
            "SELECT COUNT(*) FROM rejection_events"
        ).fetchone()[0]

    assert request_count == 1
    assert usage_count == 1
    assert rejection_count == 0
