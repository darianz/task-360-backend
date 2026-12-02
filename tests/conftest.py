"""Shared deterministic dependencies for service tests."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI

from app.config import Settings
from app.database import Database
from app.main import Simulator, create_app


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        daily_limit=2,
        database_path=tmp_path / "usage.db",
        simulator_failure_rate=0.0,
        simulator_min_delay_ms=0,
        simulator_max_delay_ms=0,
    )


@pytest.fixture
def fixed_clock() -> Callable[[], datetime]:
    instant = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    return lambda: instant


@pytest.fixture
def database(settings: Settings) -> Database:
    repository = Database(settings.database_path)
    repository.initialize()
    return repository


@pytest.fixture
def simulator_spy() -> tuple[Simulator, list[str]]:
    calls: list[str] = []

    async def simulate(prompt: str) -> str:
        calls.append(prompt)
        return "Hello!"

    return simulate, calls


@pytest.fixture
def app(
    settings: Settings,
    database: Database,
    fixed_clock: Callable[[], datetime],
    simulator_spy: tuple[Simulator, list[str]],
) -> FastAPI:
    simulator, _calls = simulator_spy
    return create_app(
        settings=settings,
        clock=fixed_clock,
        simulator=simulator,
        database=database,
    )
