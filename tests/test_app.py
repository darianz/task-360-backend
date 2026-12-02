"""Tests for the Chunk 1 application scaffold."""

import asyncio
from collections.abc import Callable
from datetime import datetime

import pytest
from fastapi import FastAPI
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
