# AI Usage Metering and Quota Service

A local FastAPI implementation of Task 1 from the developer home assignment.
It admits AI requests, records one durable usage event per accepted request,
audits validation and quota rejections separately, enforces an independent
quota for each user, and exposes current usage and storage readiness.

The detailed design and implementation plan are in:

- [`docs/AI_Usage_Metering_and_Quota_Design_v5.md`](docs/AI_Usage_Metering_and_Quota_Design_v5.md)
- [`docs/AI_Usage_Metering_Implementation_Plan.md`](docs/AI_Usage_Metering_Implementation_Plan.md)

## Charging contract

One distinct, valid request consumes one credit when its admission and usage
evidence commit to SQLite.

- A later simulated AI failure still costs one credit.
- Validation failures and quota rejections cost no credits. They are recorded
  in a separate append-only rejection ledger without becoming requests or
  reserving idempotency keys.
- Retrying an accepted request with the same user, idempotency key and exact
  prompt does not add a charge or invoke the simulator again.
- Reusing a key with different prompt content returns `409 Conflict`.
- Allowances are independent per user and reset by UTC calendar day.

## Prerequisites

The service needs [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.11 or newer. No separate database installation is required. Run these commands from the repository root.

### 1. Check

This shows whether `uv` and Python 3.11 are already available. If either command fails, run the install command below.

PowerShell:

```powershell
uv --version; uv python find 3.11
```

POSIX shell:

```bash
uv --version && uv python find 3.11
```

### 2. Install

This installs `uv` when it is missing, makes the current terminal see it, and lets `uv` download Python 3.11.

PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
uv python install 3.11
```

POSIX shell:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.11
```

### 3. Run the project

This installs the locked Python packages and starts the API:

```bash
uv run uvicorn app.main:app
```

The service starts on the local IPv4 loopback interface. Both
`http://127.0.0.1:8000` and `http://localhost:8000` reach it. Uvicorn logs the
resolved client address, so a request made with `localhost` normally appears
as `127.0.0.1` in the access log. On first startup the service creates the
SQLite file and schema automatically.

- Swagger UI: <http://127.0.0.1:8000/docs>
- OpenAPI document: <http://127.0.0.1:8000/openapi.json>

Opening the root URL redirects to Swagger UI. Browsers may also request
`/favicon.ico`, which returns an empty successful response. A request to
`/json/version` is a Chromium DevTools discovery probe rather than an API
route, so its `404 Not Found` response is expected.

The normal command does not insert sample users or usage. A user appears in
the ledger only after a request is submitted.

### 4. Run with sample data

This separate command creates a dedicated sample ledger and starts the API.
It does not run as part of normal startup, and it does not write to `usage.db`.
Run it from the repository root:

```bash
uv run python scripts/run_seeded.py
```

The same command works in PowerShell and POSIX shells. Stop any server already
listening on port 8000 first. The command sets its own process to
`DAILY_LIMIT=2` and `DATABASE_PATH=seeded-usage.db`; those values apply only
to this process and do not change the shell. The database file is in the
repository root. It is created when missing and is ignored by git.
The seeded command assumes it owns this dedicated file; do not prepopulate
`seeded-usage.db` through the normal API.

For the current UTC day, the sample ledger contains:

- `user-limit` — 2 credits consumed and none remaining. Key
  `seed-success-YYYY-MM-DD` stored a success with result `Hello!`. Key
  `seed-failure-YYYY-MM-DD` stored a failure with error
  `simulated provider failure`. Both used the prompt `Say hello.`.
- `user-active` — 1 credit consumed and 1 remaining. Key
  `seed-success-YYYY-MM-DD` stored a success with result `Hello!` for the
  prompt `Say hello.`.
- Any other user, such as `user-42` — no stored requests, so usage reads
  consumed 0 and remaining 2.

Replace `YYYY-MM-DD` with the current UTC date. On 2026-12-02, for example,
the exhausted user's failure key is `seed-failure-2026-12-02`.

Check the seeded state:

```bash
curl http://127.0.0.1:8000/users/user-limit/usage
curl http://127.0.0.1:8000/users/user-active/usage
```

Replaying one of those users with the same key and exact prompt returns the
stored result without another charge. A new key for `user-limit` returns `429`.
A new key for `user-active` consumes its remaining credit.

Running the command again on the same UTC day does not add charges. Running it
on a later UTC day adds that day's sample charges and leaves earlier days
unchanged. Delete `seeded-usage.db` before running the command when a
completely fresh sample ledger is needed.

### 5. Run the tests

```bash
uv run pytest -q
```

Tests use isolated temporary SQLite files and deterministic clocks and simulators. They cover both HTTP routes, the final-credit race, concurrent duplicates, failures, evidence rollback, restarts, UTC rollover, and the optional seeded ledger.

Every test is explained in [`docs/AI_Usage_Metering_Tests.md`](docs/AI_Usage_Metering_Tests.md).

## Configuration

Settings are read from environment variables once at startup.

- `DAILY_LIMIT` — credits available to each user for one UTC calendar day.
  Default `10`. The first use of a day stores this value, and a later restart
  keeps that stored allowance. `0` starts the service and rejects every new
  request with `429`. A negative or noninteger value prevents startup.
- `DATABASE_PATH` — SQLite file for quota days, requests, usage events, and
  rejection events. Default `./usage.db`, relative to the directory where the
  service is started. Startup creates the file and its tables when they are
  missing. Processes that use the same path share one ledger.
- `SIMULATOR_FAILURE_RATE` — chance from `0.0` to `1.0` that an accepted
  execution fails. Default `0.10`, about one failure in ten. `0.0` never
  fails and `1.0` always fails. The credit is consumed before this roll, so a
  failure still returns `500` with `charged: true`.
- `SIMULATOR_MIN_DELAY_MS` — shortest wait before an accepted execution
  returns, in milliseconds. Default `100`.
- `SIMULATOR_MAX_DELAY_MS` — longest wait before an accepted execution
  returns, in milliseconds. Default `500`. Each accepted request waits a
  random time between the minimum and the maximum, then returns `Hello!` or
  fails according to `SIMULATOR_FAILURE_RATE`. The prompt is not used to
  produce the result. The maximum must be greater than or equal to the
  minimum; otherwise startup stops.

PowerShell example:

```powershell
$env:DAILY_LIMIT = "2"
$env:DATABASE_PATH = "./demo-usage.db"
uv run uvicorn app.main:app
```

POSIX shell example:

```bash
DAILY_LIMIT=2 DATABASE_PATH=./demo-usage.db uv run uvicorn app.main:app
```

## API

### Submit an AI request

```http
POST /users/{user_id}/requests
Content-Type: application/json
Idempotency-Key: client-generated-key

{"prompt":"Say hello."}
```

`Idempotency-Key` is generated by the caller; it is not issued by the API. For
manual testing, use any nonblank value such as `request-001`, `demo-1` or a
UUID. Reuse that value only when retrying the same user and exact prompt. Use a
new key for a new logical request. The server returns its separate
`request_id` in the response.

In Swagger UI, expand `POST /users/{user_id}/requests`, click **Try it out**,
enter a user ID, provide the caller-generated key in the
`Idempotency-Key` field, enter the JSON prompt and click **Execute**.

Example:

```bash
curl -i -X POST http://127.0.0.1:8000/users/user-42/requests \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-1" \
  -d '{"prompt":"Say hello."}'
```

Possible responses:

- `200 OK` — stored success, replayed success or `outcome_unknown`.
- `202 Accepted` — a matching accepted request has not reached a terminal
  outcome.
- `409 Conflict` — the same user and key were used with a different prompt.
- `422 Unprocessable Entity` — missing key, blank prompt or invalid input.
- `429 Too Many Requests` — a new request would exceed the daily allowance.
- `500 Internal Server Error` — the simulated execution failed. The response
  includes `charged: true` and is replayable.
- `503 Service Unavailable` — SQLite admission or outcome storage was
  unavailable. Retry with the same idempotency key.

An accepted request without a stored outcome is returned as `202 accepted` for
up to 30 seconds. After that it is reported as `200 outcome_unknown`. This is a
derived state: a late stored success or failure supersedes it.

Responses `422` and `429` create rejection audit records but cost zero credits.
They do not create request or usage rows, and their idempotency keys remain
available for a later valid admission. The audit ledger stores a prompt
SHA-256 only when a valid nonblank prompt is available; it never stores the raw
prompt.

### Read current usage

```http
GET /users/{user_id}/usage
```

Example:

```bash
curl http://127.0.0.1:8000/users/user-42/usage
```

Example response:

```json
{
  "user_id": "user-42",
  "period_start": "2026-12-02T00:00:00Z",
  "period_end": "2026-12-03T00:00:00Z",
  "limit": 10,
  "consumed": 1,
  "remaining": 9
}
```

This endpoint consumes no credits.

### Check readiness

```http
GET /health
```

The response is `200 OK` with `{"status":"ok","database":"ok"}` when the API
can query all required SQLite tables. It returns `503 Service Unavailable`
with `{"detail":"database unavailable"}` when storage cannot be queried. This
endpoint consumes no credits and does not expose database paths or errors.

## Required A/A/B/C walkthrough

Use a fresh database and start the service with `DAILY_LIMIT=2`.

1. Submit prompt `hello` with key `A`.
2. Submit the same prompt with key `A` again. The stored response is replayed
   without another charge.
3. Submit prompt `hello` with key `B`. This consumes the second credit.
4. Submit prompt `hello` with key `C`. It returns `429`.
5. Request `/users/user-1/usage`. It reports `consumed: 2` and
   `remaining: 0`.
6. Stop and restart the service with the same `DATABASE_PATH`. Usage still
   reports 2 consumed and 0 remaining.

Because simulation failure is intentional, A or B may return a recorded `500`;
it is still an accepted and charged request.

## Persistence and concurrency

SQLite stores:

- `quota_days` — one stored daily policy snapshot whose first value is
  preserved by application writes.
- `requests` — idempotency identity, prompt SHA-256, quota day and replayable
  execution state.
- `usage_events` — one append-only one-credit record per accepted request.
- `rejection_events` — append-only audit records for `422` and `429`
  submission attempts.

Raw prompt text is not stored in request or rejection records. A request stores
its fingerprint and a replayable execution result or error. A real provider
result may contain prompt-derived information. `BEGIN IMMEDIATE` serializes
each quota decision, so two requests racing for the final credit cannot both be
admitted. A quota rejection is appended in that same transaction. Simulation
runs after commit and outside the write transaction.

WAL permits concurrent reads and one writer on a single host. The SQLite file
and its host remain single points of failure.

## Implemented

- Request, usage, and readiness endpoints with generated OpenAPI documentation
- Configurable per-user UTC daily quota
- Durable usage evidence, including simulated failures
- Append-only, prompt-free audit evidence for validation and quota rejections
- Idempotency, replay and changed-input conflict handling
- Atomic final-credit enforcement across separate SQLite connections
- Restart persistence and daily policy snapshots
- Lock timeout, unknown-outcome and outcome-write failure handling
- Automated API, concurrency, durability, rollover, failure, and seeded-ledger tests
- Optional seeded startup through `scripts/run_seeded.py`, separate from a clean startup

## Deliberately deferred

The local assignment does not implement:

- Authentication or authorization
- A live AI provider
- Multi-host admission and replicated storage
- Message queues or background recovery workers
- Backup automation
- Production retention, encryption and redaction policies for provider results
- Billing export

For multiple hosts, SQLite must be replaced by a replicated authority that
serializes quota updates per user and period.

## AI tool use

See [`AI_TOOL_USAGE.md`](AI_TOOL_USAGE.md).
