"""Environment-backed application settings."""

from functools import lru_cache
from pathlib import Path
from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Validated settings for the local service."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        env_prefix="",
        extra="ignore",
    )

    daily_limit: int = Field(default=10, ge=0)
    database_path: Path = Path("usage.db")
    simulator_failure_rate: float = Field(default=0.10, ge=0.0, le=1.0)
    simulator_min_delay_ms: int = Field(default=100, ge=0)
    simulator_max_delay_ms: int = Field(default=500, ge=0)

    @model_validator(mode="after")
    def validate_delay_range(self) -> Self:
        if self.simulator_max_delay_ms < self.simulator_min_delay_ms:
            raise ValueError(
                "SIMULATOR_MAX_DELAY_MS must be greater than or equal to "
                "SIMULATOR_MIN_DELAY_MS"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Load settings once for the process-level application instance."""

    return Settings()
