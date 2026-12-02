# AI Usage Metering — Test Catalog

This catalog explains every automated test in the suite. The behavior those tests check is specified in [AI_Usage_Metering_and_Quota_Design_v5.md](AI_Usage_Metering_and_Quota_Design_v5.md). The tests themselves are the FastAPI and SQLite implementation.

Run the suite from the repository root:

```bash
uv run pytest -q
```

There are 49 test functions. Three of them are parametrized, so pytest runs 57 cases. Every test uses an isolated temporary database unless it builds its own application against a temporary file.

## Shared setup

[tests/conftest.py](../tests/conftest.py) supplies the fixtures most tests use:

- `settings` points at a temporary `usage.db`, sets the daily limit to 2, and turns simulator delay and random failure off.
- `fixed_clock` always returns 2026-12-02 12:00 UTC, so quota day and period boundaries do not depend on the machine clock.
- `database` opens that file and creates the schema.
- `simulator_spy` records each prompt and returns `Hello!`.
- `app` builds the API with those four dependencies already injected.

A test that needs a different limit, clock, or execution outcome builds its own application and replaces the relevant dependency.

## Application scaffold

Source: [tests/test_app.py](../tests/test_app.py)

### `test_swagger_and_openapi_are_available`

Builds the application from the shared fixtures and inspects its routes and generated schema. It proves the interactive documentation and the machine-readable API description are part of the running service, and that the published examples match the API contract. `/docs` and `/openapi.json` are registered, and the schema title is `AI Usage Metering and Quota API`. The prompt example is `Say hello.`. The success example is request `r-001` in state `succeeded`, charged, with result `Hello!`. The usage example is `user-42` on 2026-12-02 with limit 10, consumed 1, and remaining 9. The health example reports both API and database status as `ok`. Request, usage, and health operations point their success responses at their component schemas.

### `test_health_reports_database_readiness`

Calls `GET /health` through the initialized application. It proves the
documented readiness route returns `200` with exactly
`{"status":"ok","database":"ok"}` when all required SQLite tables are
queryable.

### `test_health_returns_503_without_storage_details`

Makes the readiness check raise an SQLite operational error containing a
private path. It proves the route returns `503` with only
`{"detail":"database unavailable"}` and does not leak the exception text.

### `test_browser_utility_routes`

Calls the browser-facing utility paths without following redirects. It proves the root URL redirects to `/docs` with `307`, `/favicon.ico` returns `204` with an empty body, and the unrelated Chromium DevTools probe `/json/version` remains a normal `404`. It also verifies that the root and favicon helpers stay out of the OpenAPI paths.

### `test_application_uses_injected_dependencies`

Reads `app.state` after startup. It proves the application keeps the settings, clock, and simulator supplied to `create_app`. The stored clock returns a datetime, and calling the stored simulator with `hello` returns `Hello!` and records that prompt once.

### `test_invalid_daily_limit_is_rejected`

Builds settings directly from raw values, before the service starts. It proves a bad daily allowance stops configuration rather than becoming a quota. Both cases raise a validation error:

- `-1`, because a credit allowance cannot be negative.
- `"not-an-integer"`, because the allowance must be a whole number.

### `test_invalid_delay_range_is_rejected`

Builds settings with a minimum simulator delay of 500 ms and a maximum of 100 ms. It proves the delay window is rejected when the maximum is below the minimum. Configuration raises a validation error naming `SIMULATOR_MAX_DELAY_MS`.

## Database and repository

Source: [tests/test_database.py](../tests/test_database.py)

### `test_connection_policy_and_schema`

Opens one initialized connection and reads its pragmas, tables, indexes, and
triggers. It proves each connection is configured for the local durability and
concurrency rules, and that the schema required by admission and rejection
auditing exists. Foreign keys are on, the journal mode is WAL, synchronous mode
is FULL, and the busy timeout is 1000 ms. The four tables are `quota_days`,
`requests`, `usage_events`, and `rejection_events`. Request metering and
rejection lookup indexes exist. Both event tables have update and delete
immutability triggers.

### `test_application_lifespan_initializes_fresh_database`

Creates an application whose database file does not exist yet, then enters and leaves the application lifespan. It proves one-command startup creates local storage by itself. The file is absent before startup and present afterward, and it contains all four tables.

### `test_initialization_is_idempotent_and_preserves_data`

Stores a quota day with limit 2, then calls `initialize()` again. It proves a restart can safely create missing schema without rewriting a policy that was already snapshotted. The stored limit for that day remains 2.

### `test_foreign_keys_are_enforced`

Tries to insert a usage event whose request ID does not exist. It proves a charge cannot be recorded without the request it bills. The insert raises an integrity error, so the ledger cannot contain an orphaned credit.

### `test_duplicate_user_key_is_rejected`

Inserts one admission for user `user-1` and key `key-1`, then inserts a second request with a new request ID, the same user and key, and a different prompt hash. It proves the idempotency identity is unique across attempts, including attempts that change the prompt. The second insert raises an integrity error.

### `test_duplicate_usage_event_is_rejected`

Inserts one admission and then tries to insert a second usage event for the same request ID. It proves an accepted request can be charged only once, even if a later write repeats the evidence insert. The second insert raises an integrity error.

### `test_usage_event_update_is_rejected`

Inserts one admission, then tries to change the acceptance time of its usage event. It proves a recorded charge is immutable. The update raises an integrity error saying usage events are immutable, and the stored acceptance time remains `2026-12-02T12:00:00Z`.

### `test_usage_event_delete_is_rejected`

Inserts one admission, then tries to delete its usage event. It proves a recorded charge cannot be removed. The delete raises an integrity error saying usage events are immutable, and the usage-event count remains 1.

### `test_rejection_event_insert_update_and_delete`

Inserts a deterministic `422` rejection event, then attempts to update and
delete it. It proves the repository accepts a valid rejection while both
immutability triggers reject later changes. The original status and reason
remain stored.

### `test_rejection_event_constraints`

Attempts four malformed rejection inserts. It proves the schema rejects an
unsupported status, a `422` carrying quota counters, a `429` missing its user,
and an invalid prompt-hash length. Each case raises an integrity error.

### `test_check_ready_succeeds_only_with_complete_schema`

Checks readiness against the initialized fixture, a fresh uninitialized file,
and a directory used as a database path. It proves a complete schema returns
normally while missing or unusable storage raises an SQLite operational error.

### `test_repository_operations_cover_request_lifecycle`

Inserts one accepted request and its usage event, then exercises the repository methods used by admission and replay. It proves the stored daily policy wins over a later limit, usage is countable, and the first execution outcome is final. Asking to create the same quota day with limit 99 still returns 2. The stored request is `accepted` and the user has consumed 1 credit. The first outcome update to `succeeded` with result `done` is applied. A second update to `failed` is refused, and the stored state remains `succeeded` with result `done`.

## Usage endpoint

Source: [tests/test_usage.py](../tests/test_usage.py)

These tests call `GET /users/{user_id}/usage` through the ASGI application.

### `test_fresh_user_receives_full_allowance`

Reads usage for `user-42` before that user has any requests. It proves a user with no activity still receives the current period and the full allowance. The response is `200` with period start `2026-12-02T00:00:00Z`, period end `2026-12-03T00:00:00Z`, limit 2, consumed 0, and remaining 2.

### `test_usage_reads_do_not_consume_credits`

Reads the same user's usage twice. It proves the read endpoint is free. Both responses are `200`, and the usage count stored for that user and quota day stays 0.

### `test_usage_is_isolated_per_user`

Writes one charged request for `user-1`, then reads usage for `user-1` and `user-2`. It proves one user's consumption does not reduce another user's allowance. `user-1` has consumed 1 and has 1 remaining. `user-2` has consumed 0 and has 2 remaining.

### `test_existing_daily_limit_survives_restart_and_config_change`

Starts an application with daily limit 2, reads usage so that day's policy is stored, then starts a second application on the same database with daily limit 99. It proves a restart with a new configured allowance does not rewrite the limit already in force for that UTC day. The first read reports limit 2. After the new process starts, the same user still has limit 2 and remaining 2.

### `test_admitted_usage_survives_application_restart`

Submits one successful request through an application, then starts a second application on the same database file and reads usage. It proves a committed charge is still visible after the process is replaced. The admission response is `200`. The restarted usage read is `200` with consumed 1 and remaining 1, and the database still contains one usage event.

### `test_midnight_uses_a_new_quota_day`

Uses one database and two clocks: 2026-12-02 23:59:59 UTC with limit 2, then 2026-12-03 00:00:00 UTC with limit 3. It proves a quota period includes its start and excludes its end, and a new day can snapshot the limit configured at its first access. The first response covers 2 December through 3 December and has limit 2. The second covers 3 December through 4 December and has limit 3.

## Request admission

Source: [tests/test_requests.py](../tests/test_requests.py)

These tests call `POST /users/{user_id}/requests` unless a test says it calls the admission service directly. The shared application uses limit 2 and the fixed midday clock.

### `test_valid_request_atomically_records_request_and_usage`

Submits the prompt `  Héllo 🌍  ` with idempotency key `key-1`. It proves a valid new request is charged once, stores a fingerprint of the exact prompt, runs execution once, and returns the recorded result without storing the prompt text. The response is `200` with state `succeeded`, `charged: true`, a request ID, and result `Hello!`. The stored prompt hash is the SHA-256 of the UTF-8 prompt, including the spaces and emoji. That hash, the stored result, and the stored error do not contain the prompt text. The single usage event has `credits` 1 and the same acceptance time as the request. The simulator was called once with that prompt.

### `test_invalid_input_returns_422_without_a_charge`

Submits input the API must reject before admission. It proves validation
failures cost nothing and create no request or usage evidence while appending
exactly one sanitized rejection event. The rows use stable reason codes,
contain no prompt column or raw prompt text, leave policy counters null, and
store the SHA-256 only when the submitted prompt is a nonblank string:

- Prompt `""` with key `key-1`.
- Prompt `"   "` with key `key-1`.
- Prompt `hello` with the idempotency key omitted.
- Prompt `hello` with key `"   "`.
- Prompt `hello` and a whitespace-only user path.

### `test_validation_response_survives_rejection_audit_failure`

Installs a trigger that aborts rejection-event inserts, then submits a blank
prompt. It proves audit storage is best-effort for validation failures: the
client still receives the normal `422`, and request, usage, and rejection
tables remain empty.

### `test_zero_limit_rejects_and_persists_the_daily_policy`

Starts an application whose daily limit is 0 and submits one otherwise valid
request. It proves an allowance of zero rejects new work while recording both
the daily policy and one `429` audit row. The rejection contains user, key,
exact-prompt hash, quota day, limit 0, and consumed 0. No request or usage event
is written.

### `test_quota_is_per_user_and_replay_is_checked_before_quota`

Uses daily limit 1. It submits key `key-1` for `user-1`, repeats that same
request, submits key `key-2` for `user-1`, and submits key `key-1` for
`user-2`. It proves a replay is recognized before the quota check, creates no
rejection row, and a second new request is rejected with exactly one `429`
row. Another user still has a separate allowance even when the key text
matches. Each user has exactly one usage event.

### `test_quota_rejected_key_can_be_admitted_on_a_later_day`

Exhausts day one with one key, receives `429` for `reusable-key`, advances the
clock to day two, and submits `reusable-key` again. It proves rejection auditing
does not reserve the key: the second-day request is admitted and charged, while
the original rejection remains as one separate audit row.

### `test_evidence_failure_rolls_back_request`

Installs a database trigger that aborts every usage-event insert, then calls admission directly. It proves the request and its charge commit together. If the evidence insert fails, the request insert rolls back and execution never starts. Admission raises the forced integrity error. The request and usage-event tables remain empty.

### `test_completed_replay_returns_same_outcome_without_new_work`

Submits prompt `hello` with key `key-1`, waits for success, and submits the same user, key, and prompt again. It proves a completed retry returns the stored outcome and does not charge or execute a second time. Both responses are `200` and their JSON is identical. One request row, one usage event, and one simulator call remain.

### `test_changed_prompt_with_same_key_returns_conflict`

Submits prompt `original` with key `key-1`, then submits prompt `changed` with the same key. It proves a key names one operation. Changing the prompt is a conflict, not a new charge and not a replay. The first response is `200`. The second is `409`, and its detail says the prompt is different. The original request, its one usage event, and its one simulator call remain.

### `test_fresh_keys_are_charged_and_keys_are_scoped_per_user`

Submits the same prompt three times: `user-1` with `shared-key`, `user-1` with `fresh-key`, and `user-2` with `shared-key`. It proves a new key is a new operation even when the prompt matches, and the same key text belongs to each user separately. All three responses are `200` and all three request IDs differ. `user-1` has consumed 2 credits, `user-2` has consumed 1, and the simulator ran three times.

### `test_replay_after_midnight_stays_on_original_quota_day`

Submits a request at 2026-12-02 23:59:59 UTC, moves the clock to 2026-12-03 00:00:00 UTC, and submits the same key and prompt. It proves a replay belongs to the day of its original admission, including when the retry arrives after midnight. The replay is `200` with the same JSON as the first response. The simulator ran once. The stored quota day is 2026-12-02, that day has one usage event, and 2026-12-03 has none.

## Concurrency

Source: [tests/test_concurrency.py](../tests/test_concurrency.py)

### `test_two_requests_racing_for_final_credit_admit_exactly_one`

Sets the daily limit to 1 and starts two threads together. Each thread admits a different key for the same user. It proves two new requests competing for the last credit cannot both commit. The write transaction lets one admission through and records the other rejection in the same serialized decision. The database contains one request, one usage event, one rejection event, and a consumed count of 1.

### `test_two_http_clients_racing_for_final_credit_execute_once`

Sets the daily limit to 1 and sends two HTTP requests at the same time, each through its own client, with different keys and prompts. It proves the final-credit race also holds at the API boundary: one caller is admitted, the other is rejected and audited, and execution runs only for the admission. The status codes are `200` and `429`. The simulator was called once. The database contains one request, one usage event, and one rejection event.

### `test_in_flight_duplicate_returns_202_and_runs_simulator_once`

Starts a request whose simulator blocks until the test releases it. After execution has started, the test submits the same user, key, and prompt on a second call. It proves a duplicate that arrives before the first call finishes does not start a second execution, charge, or rejection audit. The duplicate returns `202` with state `accepted` and the original request ID. The first call then returns `200`. The simulator ran once, and the database contains one request, one usage event, and no rejection events.

## Failures and recovery

Source: [tests/test_failures.py](../tests/test_failures.py)

### `test_simulation_failure_is_recorded_and_charged`

Replaces the simulator with one that always raises a controlled execution error, submits key `key-1`, and submits that same request again. It proves an execution failure after admission still costs one credit and is replayed from storage. The first response is `500` with state `failed`, `charged: true`, and the controlled error text. The replay is `500` with the same JSON. The simulator ran once, the stored request is `failed` with that error, and the user has consumed 1 credit.

### `test_simulator_observes_committed_admission`

Replaces the simulator with one that opens its own immediate write transaction and counts stored rows before returning a result. It proves execution starts only after the admission transaction has committed, so the simulator can see the request and its charge. During execution there is one request in state `accepted` and one usage event. The HTTP response is `200` with state `succeeded` and result `committed result`.

### `test_slow_simulation_does_not_hold_write_lock_and_usage_is_visible`

Starts a submission whose simulator blocks, then has another thread take an immediate write transaction and count usage before the simulator is released. It proves a slow execution does not keep the admission write lock, and the charge is already visible to other work. The count taken during execution is 1. After release, the submission finishes in state `succeeded`.

### `test_default_simulator_uses_configured_delay_and_failure_rate`

Calls `AISimulator` directly with the production defaults: failure rate 0.10 and a delay from 100 to 500 ms. A stand-in random source checks the requested delay range, chooses 250 ms, and returns 0.05, which falls inside the failure band. A stand-in sleeper records the delay instead of waiting. It proves the default execution component uses its configured window and treats a draw below the failure rate as a failure. The call raises the simulated execution error, and the recorded sleep is 0.25 seconds.

### `test_stale_accepted_request_becomes_unknown_and_late_result_wins`

Admits a request directly, so execution never runs, then replays it through HTTP at two later times. At 20 seconds after admission the response is `202` with state `accepted`. At 31 seconds it is `200` with state `outcome_unknown`, the original request ID, and `charged: true`. The test then stores a late success and replays once more. It proves the unknown state is derived while reading, the charge survives a lost execution, replays do not start execution, and a late terminal result replaces the unknown report. The stored row is still `accepted` when the unknown response is produced. The late replay is `200` with state `succeeded` and result `late result`. The simulator call count stays 0, and there is still one usage event.

### `test_lock_timeout_returns_503_then_same_key_can_be_retried`

Holds an immediate write transaction on a separate connection, submits a request while that lock is held, releases the lock, and submits the same key again. It proves a request that cannot obtain the write lock within the one-second busy timeout returns `503` without executing, charging, or requiring a rejection audit, and the same key can be used for the real attempt once storage is free. The locked call is `503` and tells the client to reuse its idempotency key. The rejection table is empty before retry. The retry is `200` with state `succeeded`. One request, one usage event, and one simulator call exist afterward.

### `test_outcome_write_failure_preserves_admission_and_evidence`

Installs a trigger that aborts updates to a request's state, then submits a request whose simulator succeeds. It proves a failure while saving the execution outcome keeps the committed admission and its charge, and a retry does not run execution again. The response is `503` and tells the client to reuse its idempotency key. The simulator ran once, but the stored state is still `accepted` and one usage event remains. The retry is `202` with the original request ID, and the simulator is not called again.

## Seeded startup

Source: [tests/test_seeded_api.py](../tests/test_seeded_api.py)

These tests call the sample-ledger function used by `scripts/run_seeded.py`. They do not start Uvicorn. The sample day is 2026-12-02, and the daily limit is 2.

### `test_seed_records_exhausted_and_partial_usage`

Seeds a database file that does not exist yet. It proves the command can create its ledger and that the current UTC day contains one user at the credit limit and one user with credit remaining, including both stored outcomes. The file is absent before seeding. Afterwards the quota day is `2026-12-02` with limit 2. `user-limit` has consumed 2 credits: `seed-success-2026-12-02` succeeded with `Hello!`, and `seed-failure-2026-12-02` failed with `simulated provider failure`. `user-active` has consumed 1 credit through succeeded key `seed-success-2026-12-02`. All three requests store the SHA-256 of `Say hello.` and there are three usage events.

### `test_seed_repeat_does_not_add_charges`

Seeds the same database twice at the same timestamp. It proves a repeated startup on the same UTC day does not create another charge. The quota day remains `2026-12-02`. Three requests and three usage events remain. `user-limit` has still consumed 2, and `user-active` has still consumed 1.

### `test_seed_on_a_later_day_preserves_the_earlier_day`

Seeds 2026-12-02 and then 2026-12-03. It proves a later UTC day gets its own sample charges without changing the earlier day. Each day has `user-limit` at 2 consumed and `user-active` at 1 consumed. The ledger contains six usage events.
