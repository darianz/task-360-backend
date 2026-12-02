"""Tests for the Chunk 1 application scaffold."""

import asyncio
from collections.abc import Callable
from datetime import datetime
import sqlite3

from fastapi import FastAPI
import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.main import Simulator


def test_swagger_and_openapi_are_available(app: FastAPI) -> None:
    route_paths = {route.path for route in app.routes}
    schema = app.openapi()

    assert "/docs" in route_paths
    assert "/openapi.json" in route_paths
    assert schema["info"]["title"] == "AI Usage Metering and Quota API"
    components = schema["components"]["schemas"]
    assert components["PromptRequest"]["examples"] == [
        {"prompt": "Say hello."}
    ]
    assert components["RequestResponse"]["examples"] == [
        {
            "request_id": "r-001",
            "state": "succeeded",
            "charged": True,
            "result": "Hello!",
        }
    ]
    assert components["UsageResponse"]["examples"] == [
        {
            "user_id": "user-42",
            "period_start": "2026-12-02T00:00:00Z",
            "period_end": "2026-12-03T00:00:00Z",
            "limit": 10,
            "consumed": 1,
            "remaining": 9,
        }
    ]
    assert components["HealthResponse"]["examples"] == [
        {"status": "ok", "database": "ok"}
    ]

    submit_operation = schema["paths"]["/users/{user_id}/requests"]["post"]
    assert submit_operation["requestBody"]["content"]["application/json"][
        "schema"
    ] == {"$ref": "#/components/schemas/PromptRequest"}
    assert submit_operation["responses"]["200"]["content"]["application/json"][
        "schema"
    ] == {"$ref": "#/components/schemas/RequestResponse"}

    usage_operation = schema["paths"]["/users/{user_id}/usage"]["get"]
    assert usage_operation["responses"]["200"]["content"]["application/json"][
        "schema"
    ] == {"$ref": "#/components/schemas/UsageResponse"}

    health_operation = schema["paths"]["/health"]["get"]
    assert health_operation["responses"]["200"]["content"]["application/json"][
        "schema"
    ] == {"$ref": "#/components/schemas/HealthResponse"}


def test_health_reports_database_readiness(app: FastAPI) -> None:
    async def request_health() -> httpx.Response:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                return await client.get("/health")

    response = asyncio.run(request_health())

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_health_returns_503_without_storage_details(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> None:
        raise sqlite3.OperationalError("private database path")

    monkeypatch.setattr(app.state.database, "check_ready", unavailable)

    async def request_health() -> httpx.Response:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                return await client.get("/health")

    response = asyncio.run(request_health())

    assert response.status_code == 503
    assert response.json() == {"detail": "database unavailable"}
    assert "private database path" not in response.text


def test_browser_utility_routes(app: FastAPI) -> None:
    async def request_routes() -> tuple[
        httpx.Response,
        httpx.Response,
        httpx.Response,
    ]:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                follow_redirects=False,
            ) as client:
                return (
                    await client.get("/"),
                    await client.get("/favicon.ico"),
                    await client.get("/json/version"),
                )

    root, favicon, devtools_probe = asyncio.run(request_routes())

    assert root.status_code == 307
    assert root.headers["location"] == "/docs"
    assert favicon.status_code == 204
    assert favicon.content == b""
    assert devtools_probe.status_code == 404

    schema_paths = app.openapi()["paths"]
    assert "/" not in schema_paths
    assert "/favicon.ico" not in schema_paths


def test_application_uses_injected_dependencies(
    app: FastAPI,
    settings: Settings,
    fixed_clock: Callable[[], datetime],
    simulator_spy: tuple[Simulator, list[str]],
) -> None:
    simulator, calls = simulator_spy

    assert app.state.settings is settings
    assert app.state.clock is fixed_clock
    assert app.state.simulator is simulator
    assert isinstance(app.state.clock(), datetime)
    assert asyncio.run(app.state.simulator("hello")) == "Hello!"
    assert calls == ["hello"]


@pytest.mark.parametrize("value", [-1, "not-an-integer"])
def test_invalid_daily_limit_is_rejected(value: object) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"daily_limit": value})


def test_invalid_delay_range_is_rejected() -> None:
    with pytest.raises(
        ValidationError,
        match="SIMULATOR_MAX_DELAY_MS must be greater than or equal to",
    ):
        Settings(
            simulator_min_delay_ms=500,
            simulator_max_delay_ms=100,
        )
