"""Transactional request admission and quota decisions."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal, cast
from uuid import uuid4

from app.database import Database
from app.models import utc_quota_period

StoredRequestState = Literal["accepted", "succeeded", "failed"]
RequestState = Literal["accepted", "succeeded", "failed", "outcome_unknown"]
Simulator = Callable[[str], Awaitable[str]]
OUTCOME_UNKNOWN_AFTER = timedelta(seconds=30)


class IdempotencyConflict(Exception):
    """The same user and key were used with different input."""


class QuotaExceeded(Exception):
    """A new request would exceed the user's daily allowance."""

    def __init__(self, *, limit: int, consumed: int) -> None:
        super().__init__("daily quota exhausted")
        self.limit = limit
        self.consumed = consumed


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    """The durable request found or created by admission."""

    request_id: str
    state: RequestState
    is_new: bool
    result: str | None = None
    error: str | None = None


class AdmissionService:
    """Admit requests atomically before any AI execution occurs."""

    def __init__(
        self,
        *,
        database: Database,
        daily_limit: int,
        clock: Callable[[], datetime],
        request_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.database = database
        self.daily_limit = daily_limit
        self.clock = clock
        self.request_id_factory = request_id_factory or (lambda: str(uuid4()))

    @staticmethod
    def fingerprint_prompt(prompt: str) -> str:
        """Hash the exact UTF-8 prompt without storing its text."""

        return sha256(prompt.encode("utf-8")).hexdigest()

    def admit(
        self,
        *,
        user_id: str,
        client_key: str,
        prompt: str,
    ) -> AdmissionResult:
        """Find an idempotent request or commit one new charge."""

        if not user_id.strip():
            raise ValueError("user_id must not be blank")
        if not client_key.strip():
            raise ValueError("client_key must not be blank")
        if not prompt.strip():
            raise ValueError("prompt must not be blank")

        prompt_hash = self.fingerprint_prompt(prompt)
        quota_error: QuotaExceeded | None = None
        admission: AdmissionResult | None = None

        with self.database.session() as connection:
            connection.execute("BEGIN IMMEDIATE")

            accepted_instant = self.clock()
            period = utc_quota_period(accepted_instant)
            accepted_at = (
                accepted_instant.astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )

            existing = self.database.get_request(
                connection,
                user_id=user_id,
                client_key=client_key,
            )
            if existing is not None:
                if existing["prompt_hash"] != prompt_hash:
                    raise IdempotencyConflict(
                        "idempotency key was reused with a different prompt"
                    )
                stored_state = cast(StoredRequestState, existing["state"])
                replay_state: RequestState = stored_state
                if stored_state == "accepted":
                    stored_acceptance = datetime.fromisoformat(
                        existing["accepted_at"].replace("Z", "+00:00")
                    )
                    elapsed = (
                        accepted_instant.astimezone(UTC) - stored_acceptance
                    )
                    if elapsed > OUTCOME_UNKNOWN_AFTER:
                        replay_state = "outcome_unknown"
                admission = AdmissionResult(
                    request_id=existing["request_id"],
                    state=replay_state,
                    is_new=False,
                    result=existing["result"],
                    error=existing["error"],
                )
            else:
                daily_limit = self.database.get_or_create_quota_day(
                    connection,
                    quota_day=period.key,
                    daily_limit=self.daily_limit,
                )
                consumed = self.database.count_usage(
                    connection,
                    user_id=user_id,
                    quota_day=period.key,
                )
                if consumed >= daily_limit:
                    self.database.insert_rejection_event(
                        connection,
                        occurred_at=accepted_at,
                        quota_day=period.key,
                        status_code=429,
                        reason_code="quota_exhausted",
                        user_id=user_id,
                        client_key=client_key,
                        prompt_hash=prompt_hash,
                        daily_limit=daily_limit,
                        consumed=consumed,
                    )
                    quota_error = QuotaExceeded(
                        limit=daily_limit,
                        consumed=consumed,
                    )
                else:
                    request_id = self.request_id_factory()
                    self.database.insert_request(
                        connection,
                        request_id=request_id,
                        user_id=user_id,
                        client_key=client_key,
                        prompt_hash=prompt_hash,
                        quota_day=period.key,
                        accepted_at=accepted_at,
                    )
                    self.database.insert_usage_event(
                        connection,
                        request_id=request_id,
                        accepted_at=accepted_at,
                    )
                    admission = AdmissionResult(
                        request_id=request_id,
                        state="accepted",
                        is_new=True,
                    )

        if quota_error is not None:
            raise quota_error
        if admission is None:
            raise RuntimeError("admission completed without a decision")
        return admission


class RequestService:
    """Run simulation only after durable admission and record its outcome."""

    def __init__(
        self,
        *,
        admission_service: AdmissionService,
        database: Database,
        simulator: Simulator,
    ) -> None:
        self.admission_service = admission_service
        self.database = database
        self.simulator = simulator

    async def submit(
        self,
        *,
        user_id: str,
        client_key: str,
        prompt: str,
    ) -> AdmissionResult:
        admission = await asyncio.to_thread(
            self.admission_service.admit,
            user_id=user_id,
            client_key=client_key,
            prompt=prompt,
        )
        if not admission.is_new:
            return admission

        try:
            result = await self.simulator(prompt)
        except Exception as error:
            message = str(error) or error.__class__.__name__
            await asyncio.to_thread(
                self._record_outcome,
                request_id=admission.request_id,
                state="failed",
                error=message,
            )
            return AdmissionResult(
                request_id=admission.request_id,
                state="failed",
                is_new=True,
                error=message,
            )

        await asyncio.to_thread(
            self._record_outcome,
            request_id=admission.request_id,
            state="succeeded",
            result=result,
        )
        return AdmissionResult(
            request_id=admission.request_id,
            state="succeeded",
            is_new=True,
            result=result,
        )

    def _record_outcome(
        self,
        *,
        request_id: str,
        state: Literal["succeeded", "failed"],
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        with self.database.session() as connection:
            updated = self.database.update_request_outcome(
                connection,
                request_id=request_id,
                state=state,
                result=result,
                error=error,
            )
        if not updated:
            raise RuntimeError("accepted request no longer accepts an outcome")
