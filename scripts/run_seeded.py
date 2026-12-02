"""Start the API with a dedicated, idempotent sample ledger.

Normal ``uvicorn app.main:app`` startup does not use this module. This command
creates ``seeded-usage.db`` in the repository root when it is missing, records
the current UTC day's sample charges once, and then starts the API.
"""

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import uvicorn

from app.database import Database
from app.models import utc_quota_period
from app.service import AdmissionService

SEEDED_DATABASE_PATH = Path(__file__).resolve().parent.parent / "seeded-usage.db"
SEEDED_DAILY_LIMIT = 2
SEEDED_HOST = "127.0.0.1"
SEEDED_PORT = 8000
SEEDED_PROMPT = "Say hello."
SEEDED_RESULT = "Hello!"
SEEDED_FAILURE_ERROR = "simulated provider failure"


@dataclass(frozen=True, slots=True)
class SampleRequest:
    """One deterministic charged request inserted by the seeded command."""

    user_id: str
    client_key: str
    state: Literal["succeeded", "failed"]
    result: str | None = None
    error: str | None = None


SAMPLE_REQUESTS = (
    SampleRequest(
        user_id="user-limit",
        client_key="seed-success",
        state="succeeded",
        result=SEEDED_RESULT,
    ),
    SampleRequest(
        user_id="user-limit",
        client_key="seed-failure",
        state="failed",
        error=SEEDED_FAILURE_ERROR,
    ),
    SampleRequest(
        user_id="user-active",
        client_key="seed-success",
        state="succeeded",
        result=SEEDED_RESULT,
    ),
)


def seeded_client_key(client_key: str, quota_day: str) -> str:
    """Return the day-scoped idempotency key for one sample request."""

    return f"{client_key}-{quota_day}"


def seeded_request_id(user_id: str, client_key: str) -> str:
    """Return the stable request ID for one sample idempotency key."""

    return f"seed-{user_id}-{client_key}"


def seed_database(database: Database, *, now: datetime) -> str:
    """Create the schema and insert this UTC day's sample charges once."""

    database.initialize()
    period = utc_quota_period(now)
    accepted_at = now.astimezone(UTC).isoformat().replace("+00:00", "Z")
    prompt_hash = AdmissionService.fingerprint_prompt(SEEDED_PROMPT)

    with database.session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        database.get_or_create_quota_day(
            connection,
            quota_day=period.key,
            daily_limit=SEEDED_DAILY_LIMIT,
        )
        for sample in SAMPLE_REQUESTS:
            client_key = seeded_client_key(sample.client_key, period.key)
            existing = database.get_request(
                connection,
                user_id=sample.user_id,
                client_key=client_key,
            )
            if existing is not None:
                continue

            request_id = seeded_request_id(sample.user_id, client_key)
            database.insert_request(
                connection,
                request_id=request_id,
                user_id=sample.user_id,
                client_key=client_key,
                prompt_hash=prompt_hash,
                quota_day=period.key,
                accepted_at=accepted_at,
            )
            database.insert_usage_event(
                connection,
                request_id=request_id,
                accepted_at=accepted_at,
            )
            outcome_recorded = database.update_request_outcome(
                connection,
                request_id=request_id,
                state=sample.state,
                result=sample.result,
                error=sample.error,
            )
            if not outcome_recorded:
                raise RuntimeError("seeded request did not accept its outcome")

    return period.key


def main() -> None:
    """Seed the dedicated ledger and serve the API on local loopback."""

    os.environ["DATABASE_PATH"] = str(SEEDED_DATABASE_PATH)
    os.environ["DAILY_LIMIT"] = str(SEEDED_DAILY_LIMIT)
    database = Database(SEEDED_DATABASE_PATH)
    quota_day = seed_database(database, now=datetime.now(UTC))
    with database.session() as connection:
        limit_consumed = database.count_usage(
            connection,
            user_id="user-limit",
            quota_day=quota_day,
        )
        active_consumed = database.count_usage(
            connection,
            user_id="user-active",
            quota_day=quota_day,
        )
    print(
        f"Sample usage for {quota_day} is ready in {SEEDED_DATABASE_PATH}. "
        f"user-limit has consumed {limit_consumed} of {SEEDED_DAILY_LIMIT} "
        "credits and user-active has consumed "
        f"{active_consumed} of {SEEDED_DAILY_LIMIT}. Starting "
        f"http://{SEEDED_HOST}:{SEEDED_PORT}."
    )
    uvicorn.run(
        "app.main:app",
        host=SEEDED_HOST,
        port=SEEDED_PORT,
    )


if __name__ == "__main__":
    main()
