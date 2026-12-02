"""Simulation outcome and post-admission execution tests."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
import httpx
import pytest

from app.config import Settings
from app.database import Database
from app.main import create_app
from app.service import AdmissionService, RequestService
from app.simulator import AISimulator, SimulationError

QUOTA_DAY = "2026-12-02"


def post_request(application: FastAPI) -> httpx.Response:
    async def post() -> httpx.Response:
        async with application.router.lifespan_context(application):
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                return await client.post(
                    "/users/user-1/requests",
                    headers={"Idempotency-Key": "key-1"},
                    json={"prompt": "hello"},
                )

    return asyncio.run(post())


def test_simulation_failure_is_recorded_and_charged(
    settings: Settings,
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    simulation_calls = 0

    async def fail(_prompt: str) -> str:
        nonlocal simulation_calls
        simulation_calls += 1
        raise SimulationError("controlled simulation failure")

    application = create_app(
        settings=settings,
        database=database,
        clock=fixed_clock,
        simulator=fail,
    )

    response = post_request(application)
    replay = post_request(application)

    assert response.status_code == 500
    assert response.json()["state"] == "failed"
    assert response.json()["charged"] is True
    assert response.json()["error"] == "controlled simulation failure"
    assert replay.status_code == 500
    assert replay.json() == response.json()
    assert simulation_calls == 1

    with database.session() as connection:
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

    assert request is not None
    assert request["state"] == "failed"
    assert request["error"] == "controlled simulation failure"
    assert consumed == 1


def test_simulator_observes_committed_admission(
    settings: Settings,
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    async def verify_commit(_prompt: str) -> str:
        with database.session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            request_count = connection.execute(
                "SELECT COUNT(*) FROM requests WHERE state = 'accepted'"
            ).fetchone()[0]
            usage_count = connection.execute(
                "SELECT COUNT(*) FROM usage_events"
            ).fetchone()[0]

        assert request_count == 1
        assert usage_count == 1
        return "committed result"

    application = create_app(
        settings=settings,
        database=database,
        clock=fixed_clock,
        simulator=verify_commit,
    )

    response = post_request(application)

    assert response.status_code == 200
    assert response.json()["state"] == "succeeded"
    assert response.json()["result"] == "committed result"


def test_slow_simulation_does_not_hold_write_lock_and_usage_is_visible(
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    async def scenario() -> None:
        simulation_started = asyncio.Event()
        release_simulation = asyncio.Event()

        async def slow_simulator(_prompt: str) -> str:
            simulation_started.set()
            await release_simulation.wait()
            return "finished"

        service = RequestService(
            admission_service=AdmissionService(
                database=database,
                daily_limit=2,
                clock=fixed_clock,
                request_id_factory=lambda: "request-1",
            ),
            database=database,
            simulator=slow_simulator,
        )
        submission = asyncio.create_task(
            service.submit(
                user_id="user-1",
                client_key="key-1",
                prompt="hello",
            )
        )
        await simulation_started.wait()

        def inspect_during_simulation() -> int:
            with database.session() as connection:
                connection.execute("BEGIN IMMEDIATE")
                return database.count_usage(
                    connection,
                    user_id="user-1",
                    quota_day=QUOTA_DAY,
                )

        try:
            consumed = await asyncio.to_thread(inspect_during_simulation)
        finally:
            release_simulation.set()

        result = await submission
        assert consumed == 1
        assert result.state == "succeeded"

    asyncio.run(scenario())


def test_default_simulator_uses_configured_delay_and_failure_rate() -> None:
    class ControlledRandom:
        def uniform(self, start: float, end: float) -> float:
            assert (start, end) == (100, 500)
            return 250

        def random(self) -> float:
            return 0.05

    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    simulator = AISimulator(
        failure_rate=0.10,
        min_delay_ms=100,
        max_delay_ms=500,
        random_source=ControlledRandom(),
        sleeper=record_sleep,
    )

    with pytest.raises(SimulationError, match="simulated AI execution failed"):
        asyncio.run(simulator("hello"))

    assert delays == [0.25]


def test_stale_accepted_request_becomes_unknown_and_late_result_wins(
    settings: Settings,
    database: Database,
) -> None:
    accepted_at = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    current_time = {"value": accepted_at}
    simulator_calls = 0

    def clock() -> datetime:
        return current_time["value"]

    async def simulator(_prompt: str) -> str:
        nonlocal simulator_calls
        simulator_calls += 1
        return "must not run"

    admission = AdmissionService(
        database=database,
        daily_limit=settings.daily_limit,
        clock=clock,
        request_id_factory=lambda: "request-1",
    ).admit(
        user_id="user-1",
        client_key="key-1",
        prompt="hello",
    )
    application = create_app(
        settings=settings,
        database=database,
        clock=clock,
        simulator=simulator,
    )

    current_time["value"] = accepted_at + timedelta(seconds=20)
    pending = post_request(application)
    current_time["value"] = accepted_at + timedelta(seconds=31)
    unknown = post_request(application)

    assert pending.status_code == 202
    assert pending.json()["state"] == "accepted"
    assert pending.json()["request_id"] == admission.request_id
    assert unknown.status_code == 200
    assert unknown.json()["state"] == "outcome_unknown"
    assert unknown.json()["request_id"] == admission.request_id
    assert unknown.json()["charged"] is True
    assert simulator_calls == 0

    with database.session() as connection:
        stored = database.get_request(
            connection,
            user_id="user-1",
            client_key="key-1",
        )
        updated = database.update_request_outcome(
            connection,
            request_id=admission.request_id,
            state="succeeded",
            result="late result",
        )
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]

    assert stored is not None
    assert stored["state"] == "accepted"
    assert updated is True
    assert usage_count == 1

    late_result = post_request(application)
    assert late_result.status_code == 200
    assert late_result.json()["state"] == "succeeded"
    assert late_result.json()["result"] == "late result"
    assert simulator_calls == 0


def test_lock_timeout_returns_503_then_same_key_can_be_retried(
    settings: Settings,
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    simulator_calls = 0

    async def simulator(_prompt: str) -> str:
        nonlocal simulator_calls
        simulator_calls += 1
        return "done"

    application = create_app(
        settings=settings,
        database=database,
        clock=fixed_clock,
        simulator=simulator,
    )

    async def submit_while_locked() -> httpx.Response:
        async with application.router.lifespan_context(application):
            lock = database.connect()
            lock.execute("BEGIN IMMEDIATE")
            try:
                transport = httpx.ASGITransport(app=application)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://test",
                ) as client:
                    return await client.post(
                        "/users/user-1/requests",
                        headers={"Idempotency-Key": "key-1"},
                        json={"prompt": "hello"},
                    )
            finally:
                lock.rollback()
                lock.close()

    unavailable = asyncio.run(submit_while_locked())

    assert unavailable.status_code == 503
    assert "same Idempotency-Key" in unavailable.json()["detail"]
    assert simulator_calls == 0
    with database.session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM rejection_events"
        ).fetchone()[0] == 0

    retry = post_request(application)
    assert retry.status_code == 200
    assert retry.json()["state"] == "succeeded"
    assert simulator_calls == 1

    with database.session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM requests"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0] == 1


def test_outcome_write_failure_preserves_admission_and_evidence(
    settings: Settings,
    database: Database,
    fixed_clock: Callable[[], datetime],
) -> None:
    simulator_calls = 0

    async def simulator(_prompt: str) -> str:
        nonlocal simulator_calls
        simulator_calls += 1
        return "result that cannot be saved"

    with database.session() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_outcome_update
            BEFORE UPDATE OF state ON requests
            BEGIN
                SELECT RAISE(ABORT, 'forced outcome write failure');
            END
            """
        )

    application = create_app(
        settings=settings,
        database=database,
        clock=fixed_clock,
        simulator=simulator,
    )

    failed_save = post_request(application)

    assert failed_save.status_code == 503
    assert "same Idempotency-Key" in failed_save.json()["detail"]
    assert simulator_calls == 1

    with database.session() as connection:
        request = database.get_request(
            connection,
            user_id="user-1",
            client_key="key-1",
        )
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]

    assert request is not None
    assert request["state"] == "accepted"
    assert usage_count == 1

    retry = post_request(application)
    assert retry.status_code == 202
    assert retry.json()["request_id"] == request["request_id"]
    assert simulator_calls == 1
