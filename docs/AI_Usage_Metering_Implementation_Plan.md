# AI Usage Metering and Quota — Implementation Plan

This plan implements Part B of Task 1 based on
`AI_Usage_Metering_and_Quota_Design_v5.md`. The result is a small local
FastAPI service backed by SQLite.

## 1. Scope

### Included

- An endpoint that accepts an AI request for a user.
- A simulated AI operation with a random 100–500 ms delay and occasional
  failure.
- A configurable per-user daily quota.
- Durable usage evidence for every accepted request, including requests whose
  simulation fails.
- Idempotent request handling so retries do not consume additional credits or
  execute the simulator twice.
- Append-only, privacy-conscious audit records for `422` and `429` AI
  submission attempts.
- An endpoint that reports current usage and remaining credits.
- A readiness endpoint that verifies the required SQLite schema is queryable.
- Automated tests for normal behavior, concurrency, failures, restarts and UTC
  quota rollover.
- Automatic local database setup and one-command startup.
- An optional seeded startup backed by a separate demonstration database.
- Swagger/OpenAPI documentation and a README.

### Deferred

- Authentication and authorization.
- A real AI provider.
- Multi-host deployment and failover.
- Message queues and background workers.
- Backup automation.
- Billing export.

## 2. Technology and project structure

Use Python, FastAPI, SQLite, pytest and `uv`.

```text
Task_360/
├── app/
│   ├── __init__.py
│   ├── config.py
│   ├── database.py
│   ├── main.py
│   ├── models.py
│   ├── service.py
│   └── simulator.py
├── scripts/
│   └── run_seeded.py
├── tests/
│   ├── conftest.py
│   ├── test_app.py
│   ├── test_database.py
│   ├── test_requests.py
│   ├── test_usage.py
│   ├── test_concurrency.py
│   ├── test_failures.py
│   └── test_seeded_api.py
├── docs/
│   ├── AI_Usage_Metering_and_Quota_Design_v5.md
│   ├── AI_Usage_Metering_Implementation_Plan.md
│   ├── AI_Usage_Metering_Tests.md
│   └── AI_TOOL_USAGE.md
├── pyproject.toml
└── README.md
```

Responsibilities:

- `config.py`: validate `DAILY_LIMIT`, database path and simulator settings.
- `database.py`: create connections and schema, configure SQLite and implement
  transactional storage operations.
- `models.py`: define validated API request and response models.
- `service.py`: coordinate admission, simulation and outcome persistence
  without placing business rules in the HTTP routes.
- `simulator.py`: implement the injectable AI simulator.
- `main.py`: create the FastAPI application and expose the HTTP routes.
- `tests/`: test the service through its HTTP API using temporary SQLite files.

## 3. Configuration

Support these environment settings:

| Setting | Default | Purpose |
|---|---:|---|
| `DAILY_LIMIT` | `10` | Credits available to each user per UTC day |
| `DATABASE_PATH` | `./usage.db` | Local SQLite database file |
| `SIMULATOR_FAILURE_RATE` | `0.10` | Probability of a simulated AI failure |
| `SIMULATOR_MIN_DELAY_MS` | `100` | Minimum simulated delay |
| `SIMULATOR_MAX_DELAY_MS` | `500` | Maximum simulated delay |

Reject startup when the limit is negative or noninteger. Tests will inject a
clock and simulator rather than depend on wall-clock time or randomness.

## 4. Database implementation

Create the schema automatically when the service starts.

### `quota_days`

- `quota_day TEXT PRIMARY KEY`
- `daily_limit INTEGER NOT NULL CHECK (daily_limit >= 0)`

The first request or usage lookup for a UTC day snapshots the configured limit.
Changing `DAILY_LIMIT` after a restart does not alter an already-created day.

### `requests`

- `request_id TEXT PRIMARY KEY`
- `user_id TEXT NOT NULL`
- `client_key TEXT NOT NULL`
- `prompt_hash TEXT NOT NULL`
- `quota_day TEXT NOT NULL`
- `accepted_at TEXT NOT NULL`
- `state TEXT NOT NULL`
- `result TEXT`
- `error TEXT`
- `UNIQUE (user_id, client_key)`
- Index on `(user_id, quota_day)`

Store a SHA-256 hash of the exact UTF-8 prompt rather than the prompt itself.
The application updates a request row only to save its execution outcome.

### `usage_events`

- `request_id TEXT PRIMARY KEY`
- `accepted_at TEXT NOT NULL`
- `credits INTEGER NOT NULL CHECK (credits = 1)`
- Foreign key from `request_id` to `requests(request_id)`

Usage events are append-only. One event is the durable evidence for one charged
request.

### `rejection_events`

- `rejection_id TEXT PRIMARY KEY`
- `occurred_at TEXT NOT NULL`
- `quota_day TEXT`
- `status_code INTEGER NOT NULL CHECK (status_code IN (422, 429))`
- `reason_code TEXT NOT NULL`
- Optional `user_id`, `client_key`, and 64-character `prompt_hash`
- Optional nonnegative `daily_limit` and `consumed`
- Indexes on `(user_id, quota_day)` and `status_code`

Rejection events are append-only and have update and delete guards. A `429`
row contains the complete quota decision context. A `422` row leaves missing,
blank, or untrusted values null and never stores limit or consumption. Neither
status creates a request or usage event, reserves an idempotency key, or stores
the raw prompt.

### SQLite connection policy

Configure every connection with:

- Foreign keys enabled.
- Write-ahead logging.
- `synchronous=FULL`.
- A one-second busy timeout.

Use separate connections in concurrency tests so the tests exercise SQLite's
real locking behavior.

## 5. Request admission flow

Implement the admission decision in a `BEGIN IMMEDIATE` transaction:

1. Validate the path user ID, `Idempotency-Key` header and nonblank prompt. A
   submission validation failure appends a sanitized `422` rejection event and
   returns FastAPI's standard validation response. Audit failure must not
   replace the `422`.
2. Acquire the SQLite write transaction.
3. Read the injectable UTC clock and calculate the quota day.
4. Look up `(user_id, client_key)`.
5. If it exists with the same prompt hash, return its stored state without a
   new usage event or simulator call.
6. If it exists with a different prompt hash, return `409 Conflict`.
7. Load or create the current `quota_days` snapshot.
8. Count the user's usage events for that quota day.
9. If consumption is at the limit, append a `429` rejection event in the same
   transaction, commit it without a request or usage event, and return
   `429 Too Many Requests`.
10. Insert a request in `accepted` state and its usage event atomically.
11. Commit before invoking the simulator.
12. Run the simulator outside the database transaction.
13. Save either the successful result or failure outcome in `requests`.
14. Return the recorded outcome and original request ID.

Only the caller that commits a new admission may invoke the simulator.

## 6. API implementation

### Submit an AI request

`POST /users/{user_id}/requests`

Request requirements:

- A nonempty path user ID.
- An `Idempotency-Key` header.
- JSON body containing a nonblank `prompt`.

Responses:

| Status | Meaning |
|---:|---|
| `200` | New or replayed successful request |
| `202` | Matching request is accepted but does not yet have a terminal outcome |
| `409` | The idempotency key was reused with different prompt content |
| `422` | Missing key or invalid input; audited separately without a charge |
| `429` | A new request exceeds the user's daily quota; audited in the admission transaction without a charge |
| `500` | The simulator failed; the accepted request remains charged |
| `503` | Admission or outcome storage is unavailable; retry with the same key |

A duplicate terminal failure replays the same request ID and failure without
another charge or simulator call.

If an accepted request has no outcome after 30 seconds, derive
`outcome_unknown` at read time. A later recorded terminal result supersedes
that derived status. A replay must never restart simulation.

### Read current usage

`GET /users/{user_id}/usage`

Sample the current UTC quota day, then load or create its snapshot and count
the user's usage in one write transaction. Return:

- `user_id`
- `period_start`
- `period_end`
- `limit`
- `consumed`
- `remaining`

Calculate `remaining` as `max(limit - consumed, 0)`. This endpoint never
consumes a credit.

### Check readiness

`GET /health`

Query `sqlite_master` for `quota_days`, `requests`, `usage_events`, and
`rejection_events`. Return `200` with `status: "ok"` and `database: "ok"` only
when all required tables exist. Return a sanitized `503` when SQLite cannot be
queried or the schema is incomplete. The route is documented and never writes
business data.

## 7. Failure handling

- If validation fails, do not open an admission or charge the user. Attempt to
  append one `422` rejection event, but preserve the validation response when
  that audit write fails.
- If quota is exhausted, append one `429` rejection event atomically with the
  quota decision. Do not insert a request, write usage evidence or call the
  simulator.
- If either the request insert or usage-event insert fails, roll back both and
  do not call the simulator.
- If SQLite is locked for more than one second or admission storage fails,
  return `503` and tell the client to retry with the same key.
- If commit acknowledgement is lost, a retry with the same key discovers and
  replays the committed request.
- If the simulator fails, persist the failure and keep the charge.
- If saving an execution outcome fails, retain the committed request and usage
  evidence. A later replay reports its pending or unknown state.
- A slow simulator must not hold a write transaction or prevent other requests
  from being admitted.

## 8. Automated test plan

All tests will use temporary SQLite files and controlled clock/simulator
dependencies.

### API and quota tests

- A fresh user reports zero consumption and the full allowance.
- A valid request succeeds and consumes one credit.
- The usage endpoint reports updated consumption and remaining credits.
- A blank prompt or missing key returns `422` and consumes no credit.
- Each `422` submission attempt creates one sanitized rejection event.
- A limit of zero rejects all new requests and records the zero-limit policy in
  a `429` rejection event.
- Requests beyond the limit return `429` without reserving the rejected key.
- Separate users have independent allowances.

### Idempotency tests

- Repeating the same key and prompt adds no usage event.
- A replay does not invoke the simulator again.
- A duplicate arriving during execution receives `202`.
- A completed duplicate receives the stored outcome.
- Reusing a key with a different prompt returns `409`.
- Different users may use the same client key.
- The same prompt with a new key is a new charged request.

### Concurrency tests

- With one credit remaining, two different requests racing through separate
  connections produce exactly one admission and one audited `429`.
- The race produces exactly one usage event, one rejection event, and one
  simulator invocation.
- Concurrent duplicates produce one admission, one charge and one simulator
  invocation.

### Durability and failure tests

- Usage and request outcomes survive a service restart.
- A simulated AI failure still consumes exactly one credit.
- A forced usage-event insertion failure rolls back the request.
- A failed outcome update does not remove the usage evidence.
- A stale accepted request becomes `outcome_unknown`.
- Storage lock timeout maps to `503`.
- Readiness returns `200` for a complete schema and a sanitized `503` when
  storage is unavailable.
- Rejection rows reject updates and deletes, and their status-specific
  constraints are enforced.

### Time and configuration tests

- Quota periods include their start and exclude their end.
- A completion after midnight remains charged to its admission day.
- A replay after midnight remains attached to its original request.
- A new request after midnight uses the new day's allowance.
- Restarting with a changed limit preserves the existing day's snapshot.
- Negative and noninteger limits prevent startup.

Run the test suite with:

```bash
uv run pytest -q
```

## 9. README and local verification

Document:

- Prerequisites.
- Dependency setup.
- The one-command start instruction.
- The test command.
- Configuration settings.
- Swagger and OpenAPI URLs.
- Example requests and responses.
- Charging and idempotency semantics.
- The optional seeded startup and its dedicated sample database.
- Implemented and deferred functionality.
- The choice of SQLite and its single-host limitation.
- A short note explaining how AI tools were used.

Start the service with:

```bash
uv run uvicorn app.main:app
```

Verify on a fresh database with `DAILY_LIMIT=2`:

1. Submit key A successfully.
2. Submit key A again and confirm it is replayed without another charge.
3. Submit key B successfully.
4. Submit key C and confirm it receives `429`.
5. Read usage and confirm `consumed: 2` and `remaining: 0`.
6. Restart the service and confirm the same usage remains.

## 10. Step-by-step implementation chunks

Implement the chunks in order. Each chunk ends with focused tests and a
working checkpoint. Do not continue until the current chunk's tests pass.

### Chunk 1 — Project scaffold and configuration

**Design coverage:** Sections 1 and 7.

**Files:**

- `pyproject.toml`
- `app/__init__.py`
- `app/config.py`
- `app/main.py`
- `tests/conftest.py`

**Steps:**

1. Create the Python package and add FastAPI, Uvicorn and pytest dependencies.
2. Define settings for `DAILY_LIMIT`, `DATABASE_PATH` and simulator behavior.
3. Validate that the daily limit is a nonnegative integer and simulator delay
   bounds are valid.
4. Create a minimal FastAPI application with metadata for Swagger.
5. Add dependency hooks so tests can supply a temporary database, controlled
   UTC clock and deterministic simulator.

**Focused tests:**

- The application can be created with valid settings.
- Negative or noninteger `DAILY_LIMIT` prevents startup.
- Test dependencies can be injected without using the real database or random
  simulator.

**Done when:** `uv run uvicorn app.main:app` starts and `/docs` and
`/openapi.json` are available.

### Chunk 2 — SQLite schema and durable evidence model

**Design coverage:** Section 2.

**Files:**

- `app/database.py`
- `tests/test_database.py`
- `tests/conftest.py`

**Steps:**

1. Open SQLite connections with foreign keys, WAL, `synchronous=FULL` and a
   one-second busy timeout.
2. Create `quota_days`, `requests`, `usage_events`, and `rejection_events`
   exactly as specified in the data model.
3. Add the unique `(user_id, client_key)` constraint and
   request and rejection lookup indexes.
4. Make schema initialization idempotent so startup works for both new and
   existing database files.
5. Add repository operations for quota-day snapshots, request lookup, usage
   counts, outcome updates, rejection inserts, and readiness checks.
6. Guard usage and rejection events against updates and deletes.

**Focused tests:**

- A fresh database creates all four tables, constraints, indexes, and
  immutability triggers.
- Foreign-key enforcement is active.
- A second initialization leaves existing data intact.
- Duplicate user/key pairs and duplicate usage events are rejected.
- Rejection constraints reject malformed `422` and `429` rows.
- Readiness fails before initialization and succeeds afterward.

**Done when:** the database initializes automatically and one accepted request
can be represented by one request row and one usage event.

### Chunk 3 — Usage endpoint and UTC quota periods

**Design coverage:** Sections 1, 3 and 4.

**Files:**

- `app/database.py`
- `app/models.py`
- `app/main.py`
- `tests/test_usage.py`

**Steps:**

1. Calculate UTC periods as start-inclusive and end-exclusive calendar days.
2. Load or create the current day's limit snapshot without changing a
   previously stored snapshot.
3. Count the user's usage events for the current day.
4. Implement `GET /users/{user_id}/usage`.
5. Return `limit`, `consumed` and
   `remaining = max(limit - consumed, 0)` with UTC period bounds.

**Focused tests:**

- A fresh user reports zero consumption and the full allowance.
- Different users have independent consumption.
- The endpoint consumes no credit.
- Existing daily limits survive restart and configuration changes.
- The clock at exactly midnight uses the new quota day.

**Done when:** a fresh user at limit 2 reports `consumed: 0` and
`remaining: 2`, including after restart.

### Chunk 4 — Atomic request admission and quota enforcement

**Design coverage:** Section 3.

**Files:**

- `app/database.py`
- `app/models.py`
- `app/service.py`
- `app/main.py`
- `tests/test_requests.py`
- `tests/test_concurrency.py`

**Steps:**

1. Validate the user ID, `Idempotency-Key` and nonblank prompt before
   admission, and append a sanitized `422` audit row on failure.
2. Hash the exact UTF-8 prompt with SHA-256.
3. Begin admission with `BEGIN IMMEDIATE` and read the UTC clock after the
   write lock is acquired.
4. Check the user/key pair before checking quota.
5. Snapshot the daily limit and count the user's usage events.
6. Append a `429` rejection row and return without request or usage inserts
   when quota is exhausted.
7. Insert the accepted request and usage event atomically, then commit.
8. Ensure no simulator call can occur before a successful commit.

**Focused tests:**

- A valid admission creates one request and one usage event.
- Blank input or a missing key returns `422` without a charge and with one
  rejection row.
- A limit of zero rejects every new request.
- One user reaching quota does not affect another user.
- If evidence insertion fails, the request insertion rolls back.
- Two distinct requests racing for the final credit produce one admission,
  one `429`, one rejection event, and one usage event.
- A quota-rejected key can be admitted on a later day with available capacity.

**Done when:** concurrent requests cannot exceed the configured per-user
allowance.

### Chunk 5 — Simulator and terminal outcomes

**Design coverage:** Sections 1 and 5.

**Files:**

- `app/simulator.py`
- `app/service.py`
- `app/database.py`
- `app/main.py`
- `tests/test_requests.py`
- `tests/test_failures.py`

**Steps:**

1. Implement a simulator with a random 100–500 ms delay and 10% failure
   probability.
2. Run it only for the caller that committed a new request.
3. Run it after the admission transaction has closed.
4. Persist either `succeeded` with its result or `failed` with its error.
5. Return `200` for success and `500` for a recorded simulated failure, both
   with the original request ID and `charged: true`.

**Focused tests:**

- A successful simulation stores and returns its result.
- A simulated failure stores the failure and remains charged.
- The simulator starts only after admission commits.
- A slow simulation does not keep the SQLite write transaction open.
- Usage drops immediately at admission, before simulation completes.

**Done when:** each accepted request invokes the simulator once and consumes
one credit regardless of its terminal outcome.

### Chunk 6 — Idempotency and request edge cases

**Design coverage:** Section 4.

**Files:**

- `app/database.py`
- `app/service.py`
- `app/main.py`
- `tests/test_requests.py`
- `tests/test_concurrency.py`

**Steps:**

1. Replay the stored outcome when the same user, key and prompt hash are
   submitted again.
2. Return `202` when a matching request is still in `accepted` state.
3. Return `409` when the same user and key are reused with a different prompt
   hash.
4. Allow different users to reuse the same client key.
5. Treat the same prompt with a fresh key as a new charged request.
6. Keep a replay attached to its original quota day, including after midnight.
7. Never restart the simulator for a replay or retry.

**Focused tests:**

- A completed replay returns the same request ID and outcome.
- An in-flight duplicate receives `202`.
- Changed input with the same key receives `409`.
- A replay adds no usage event and no simulator invocation.
- Concurrent duplicates produce one charge and one simulator invocation.
- A replay after midnight stays attached to the original admission.

**Done when:** every accepted `(user_id, client_key)` maps to exactly one
charge and at most one simulator invocation.

### Chunk 7 — Storage and unknown-outcome failure handling

**Design coverage:** Section 5.

**Files:**

- `app/database.py`
- `app/service.py`
- `app/main.py`
- `tests/test_failures.py`

**Steps:**

1. Return an accepted replay as `202` for the first 30 seconds.
2. Derive `outcome_unknown` after 30 seconds when no terminal outcome exists.
3. Let a late persisted success or failure supersede the unknown status.
4. Map a database lock timeout or admission storage failure to `503` and tell
   the client to reuse the same key.
5. Preserve the committed admission and usage evidence when outcome
   persistence fails.
6. Ensure a retry after an uncertain commit checks the key before attempting
   new admission.

**Focused tests:**

- An accepted request becomes `outcome_unknown` after the deadline.
- A late terminal outcome replaces the derived unknown status.
- A lock timeout returns `503` without a second charge.
- Failed outcome persistence leaves the request and usage event intact.
- A retry after a simulated lost acknowledgement finds the existing request.

**Done when:** process or storage failures cannot cause an accepted request to
be charged twice or silently lose its billing evidence.

### Chunk 8 — README and clean-clone verification

**Design coverage:** Sections 6 and 7.

**Files:**

- `README.md`
- Existing implementation and test files if verification reveals defects

**Steps:**

1. Document prerequisites, setup, configuration and the one-command start
   instruction.
2. Document test, Swagger and OpenAPI URLs.
3. Explain charging, rejection auditing, idempotency, readiness, SQLite's
   single-host limit and all deferred production features.
4. Add the required short note explaining how AI tools were used.
5. Run the complete suite against temporary SQLite files.
6. Start the service from a fresh database and perform the A/A/B/C quota
   walkthrough.
7. Restart the service and confirm usage persistence.

**Final verification:**

```bash
uv run pytest -q
uv run uvicorn app.main:app
```

**Done when:** a reviewer can clone the repository, run the tests, start the
service with one command and reproduce all Part B acceptance criteria.
