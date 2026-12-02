"""In-process asynchronous AI simulator."""

import asyncio
from collections.abc import Awaitable, Callable
import random
from typing import Protocol, TypeAlias

Simulator: TypeAlias = Callable[[str], Awaitable[str]]
Sleeper: TypeAlias = Callable[[float], Awaitable[None]]


class RandomSource(Protocol):
    def uniform(self, start: float, end: float) -> float: ...

    def random(self) -> float: ...


class SimulationError(RuntimeError):
    """The simulated AI execution failed."""


class AISimulator:
    """Wait for a configured delay and occasionally fail."""

    def __init__(
        self,
        *,
        failure_rate: float,
        min_delay_ms: int,
        max_delay_ms: int,
        random_source: RandomSource | None = None,
        sleeper: Sleeper = asyncio.sleep,
    ) -> None:
        if not 0.0 <= failure_rate <= 1.0:
            raise ValueError("failure_rate must be between 0 and 1")
        if min_delay_ms < 0 or max_delay_ms < min_delay_ms:
            raise ValueError("simulator delay range is invalid")

        self.failure_rate = failure_rate
        self.min_delay_ms = min_delay_ms
        self.max_delay_ms = max_delay_ms
        self.random_source = random_source or random.Random()
        self.sleeper = sleeper

    async def __call__(self, _prompt: str) -> str:
        delay_ms = self.random_source.uniform(
            self.min_delay_ms,
            self.max_delay_ms,
        )
        await self.sleeper(delay_ms / 1000)

        if self.random_source.random() < self.failure_rate:
            raise SimulationError("simulated AI execution failed")

        return "Hello!"
