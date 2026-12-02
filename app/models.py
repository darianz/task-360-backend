"""API models and UTC quota-period calculations."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


@dataclass(frozen=True, slots=True)
class QuotaPeriod:
    """A start-inclusive, end-exclusive UTC quota day."""

    key: str
    start: datetime
    end: datetime


def utc_quota_period(instant: datetime) -> QuotaPeriod:
    """Return the UTC calendar day containing an aware timestamp."""

    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("the application clock must return an aware datetime")

    utc_instant = instant.astimezone(UTC)
    start = datetime(
        utc_instant.year,
        utc_instant.month,
        utc_instant.day,
        tzinfo=UTC,
    )
    return QuotaPeriod(
        key=start.date().isoformat(),
        start=start,
        end=start + timedelta(days=1),
    )


class UsageResponse(BaseModel):
    """Current usage for one user and UTC quota period."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "user_id": "user-42",
                    "period_start": "2026-12-02T00:00:00Z",
                    "period_end": "2026-12-03T00:00:00Z",
                    "limit": 10,
                    "consumed": 1,
                    "remaining": 9,
                }
            ]
        },
    )

    user_id: str = Field(min_length=1)
    period_start: datetime
    period_end: datetime
    limit: int = Field(ge=0)
    consumed: int = Field(ge=0)
    remaining: int = Field(ge=0)


class HealthResponse(BaseModel):
    """Readiness of the API and its SQLite schema."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{"status": "ok", "database": "ok"}],
        },
    )

    status: Literal["ok"]
    database: Literal["ok"]


class PromptRequest(BaseModel):
    """A prompt validated without normalizing its text."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"prompt": "Say hello."}]},
    )

    prompt: str

    @field_validator("prompt")
    @classmethod
    def prompt_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt must not be blank")
        return value


class RequestResponse(BaseModel):
    """Replayable state returned for an admitted request."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "request_id": "r-001",
                    "state": "succeeded",
                    "charged": True,
                    "result": "Hello!",
                }
            ]
        },
    )

    request_id: str = Field(min_length=1)
    state: Literal["accepted", "succeeded", "failed", "outcome_unknown"]
    charged: bool
    result: str | None = None
    error: str | None = None
