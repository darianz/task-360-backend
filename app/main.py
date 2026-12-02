"""FastAPI application factory and injectable runtime dependencies."""

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import sqlite3
from typing import Annotated, TypeAlias

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Path,
    Request,
    Response,
    status,
)
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse

from app.config import Settings, get_settings
from app.database import Database
from app.models import (
    HealthResponse,
    PromptRequest,
    RequestResponse,
    UsageResponse,
    utc_quota_period,
)
from app.service import (
    AdmissionService,
    IdempotencyConflict,
    QuotaExceeded,
    RequestService,
)
from app.simulator import AISimulator, Simulator

Clock: TypeAlias = Callable[[], datetime]


def utc_now() -> datetime:
    """Return an aware UTC timestamp."""

    return datetime.now(UTC)


def utc_timestamp(instant: datetime) -> str:
    """Format an aware instant as the persisted UTC timestamp style."""

    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("the application clock must return an aware datetime")
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def validation_reason_code(
    errors: list[dict[str, object]],
) -> str:
    """Choose one stable code without persisting validation detail."""

    invalid_user_id = False
    missing_idempotency_key = False
    invalid_idempotency_key = False
    invalid_prompt = False

    for error in errors:
        location = error.get("loc")
        if not isinstance(location, (list, tuple)) or len(location) < 2:
            continue

        source = str(location[0])
        field = str(location[1]).lower().replace("_", "-")
        error_type = str(error.get("type", ""))
        if source == "path" and field == "user-id":
            invalid_user_id = True
        elif source == "header" and field == "idempotency-key":
            if error_type == "missing":
                missing_idempotency_key = True
            else:
                invalid_idempotency_key = True
        elif source == "body" and field == "prompt":
            invalid_prompt = True

    if invalid_user_id:
        return "invalid_user_id"
    if missing_idempotency_key:
        return "missing_idempotency_key"
    if invalid_idempotency_key:
        return "invalid_idempotency_key"
    if invalid_prompt:
        return "invalid_prompt"
    return "invalid_request"


def create_app(
    *,
    settings: Settings | None = None,
    clock: Clock | None = None,
    simulator: Simulator | None = None,
    database: Database | None = None,
) -> FastAPI:
    """Create an application with replaceable external dependencies."""

    app_settings = settings if settings is not None else get_settings()
    app_database = database if database is not None else Database(
        app_settings.database_path
    )
    app_simulator = simulator if simulator is not None else AISimulator(
        failure_rate=app_settings.simulator_failure_rate,
        min_delay_ms=app_settings.simulator_min_delay_ms,
        max_delay_ms=app_settings.simulator_max_delay_ms,
    )

    @asynccontextmanager
    async def lifespan(_application: FastAPI) -> AsyncIterator[None]:
        app_database.initialize()
        yield

    application = FastAPI(
        title="AI Usage Metering and Quota API",
        version="0.1.0",
        description=(
            "Accepts AI requests, records durable usage evidence and enforces "
            "a per-user UTC daily quota."
        ),
        lifespan=lifespan,
    )

    application.state.settings = app_settings
    application.state.clock = clock if clock is not None else utc_now
    application.state.simulator = app_simulator
    application.state.database = app_database

    async def audit_request_validation_error(
        request: Request,
        error: RequestValidationError,
    ) -> Response:
        route = request.scope.get("route")
        is_submission_attempt = (
            request.method == "POST"
            and getattr(route, "path", None) == "/users/{user_id}/requests"
        )
        if is_submission_attempt:
            path_user_id = request.path_params.get("user_id")
            user_id = (
                path_user_id
                if isinstance(path_user_id, str) and path_user_id.strip()
                else None
            )
            raw_client_key = request.headers.get("Idempotency-Key")
            client_key = (
                raw_client_key
                if raw_client_key is not None and raw_client_key.strip()
                else None
            )
            body = error.body
            prompt = body.get("prompt") if isinstance(body, Mapping) else None
            prompt_hash = (
                AdmissionService.fingerprint_prompt(prompt)
                if isinstance(prompt, str) and prompt.strip()
                else None
            )

            try:
                instant = application.state.clock()
                quota_day = utc_quota_period(instant).key
                occurred_at = utc_timestamp(instant)
            except Exception:
                quota_day = None
                occurred_at = utc_timestamp(utc_now())

            try:
                with application.state.database.session() as connection:
                    application.state.database.insert_rejection_event(
                        connection,
                        occurred_at=occurred_at,
                        quota_day=quota_day,
                        status_code=422,
                        reason_code=validation_reason_code(error.errors()),
                        user_id=user_id,
                        client_key=client_key,
                        prompt_hash=prompt_hash,
                    )
            except Exception:
                pass

        return await request_validation_exception_handler(request, error)

    application.add_exception_handler(
        RequestValidationError,
        audit_request_validation_error,
    )

    @application.get("/", include_in_schema=False)
    def redirect_to_docs() -> RedirectResponse:
        return RedirectResponse(
            url="/docs",
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    @application.get(
        "/favicon.ico",
        include_in_schema=False,
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
    )
    def favicon() -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @application.get(
        "/health",
        response_model=HealthResponse,
        responses={
            status.HTTP_503_SERVICE_UNAVAILABLE: {
                "description": "Database is unavailable",
            },
        },
        summary="Check API and database readiness",
    )
    def read_health() -> HealthResponse:
        try:
            app_database.check_ready()
        except sqlite3.Error as error:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="database unavailable",
            ) from error
        return HealthResponse(status="ok", database="ok")

    @application.post(
        "/users/{user_id}/requests",
        response_model=RequestResponse,
        response_model_exclude_none=True,
        status_code=status.HTTP_200_OK,
        responses={
            status.HTTP_202_ACCEPTED: {"description": "Execution is pending"},
            status.HTTP_500_INTERNAL_SERVER_ERROR: {
                "description": "Recorded simulation failure"
            },
            status.HTTP_503_SERVICE_UNAVAILABLE: {
                "description": "Usage storage is unavailable"
            },
        },
        summary="Submit an AI request",
    )
    async def submit_request(
        user_id: Annotated[str, Path(min_length=1, pattern=r".*\S.*")],
        payload: PromptRequest,
        response: Response,
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=1,
                pattern=r".*\S.*",
            ),
        ],
        current_settings: Annotated[Settings, Depends(get_app_settings)],
        current_clock: Annotated[Clock, Depends(get_clock)],
        current_database: Annotated[Database, Depends(get_database)],
        current_simulator: Annotated[Simulator, Depends(get_simulator)],
    ) -> RequestResponse:
        admission_service = AdmissionService(
            database=current_database,
            daily_limit=current_settings.daily_limit,
            clock=current_clock,
        )
        request_service = RequestService(
            admission_service=admission_service,
            database=current_database,
            simulator=current_simulator,
        )
        try:
            admission = await request_service.submit(
                user_id=user_id,
                client_key=idempotency_key,
                prompt=payload.prompt,
            )
        except IdempotencyConflict as error:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(error),
            ) from error
        except QuotaExceeded as error:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "message": str(error),
                    "limit": error.limit,
                    "consumed": error.consumed,
                },
            ) from error
        except sqlite3.Error as error:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "usage storage unavailable; retry with the same "
                    "Idempotency-Key"
                ),
            ) from error

        if admission.state == "accepted":
            response.status_code = status.HTTP_202_ACCEPTED
        elif admission.state == "failed":
            response.status_code = status.HTTP_500_INTERNAL_SERVER_ERROR

        return RequestResponse(
            request_id=admission.request_id,
            state=admission.state,
            charged=True,
            result=admission.result,
            error=admission.error,
        )

    @application.get(
        "/users/{user_id}/usage",
        response_model=UsageResponse,
        summary="Read current usage and remaining credits",
    )
    def read_current_usage(
        user_id: str,
        current_settings: Annotated[Settings, Depends(get_app_settings)],
        current_clock: Annotated[Clock, Depends(get_clock)],
        current_database: Annotated[Database, Depends(get_database)],
    ) -> UsageResponse:
        period = utc_quota_period(current_clock())
        try:
            daily_limit, consumed = current_database.read_usage_snapshot(
                user_id=user_id,
                quota_day=period.key,
                configured_limit=current_settings.daily_limit,
            )
        except sqlite3.Error as error:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="usage storage unavailable",
            ) from error
        return UsageResponse(
            user_id=user_id,
            period_start=period.start,
            period_end=period.end,
            limit=daily_limit,
            consumed=consumed,
            remaining=max(daily_limit - consumed, 0),
        )

    return application


def get_app_settings(request: Request) -> Settings:
    """Provide the settings attached by the application factory."""

    return request.app.state.settings


def get_clock(request: Request) -> Clock:
    """Provide the application clock for request handlers."""

    return request.app.state.clock


def get_simulator(request: Request) -> Simulator:
    """Provide the application simulator for request handlers."""

    return request.app.state.simulator


def get_database(request: Request) -> Database:
    """Provide the application's SQLite repository."""

    return request.app.state.database


app = create_app()
