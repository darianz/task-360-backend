# AI Usage Metering and Quota

> **Superseded.** The current implementation-aligned specification is
> [AI_Usage_Metering_and_Quota_Design_v5.md](AI_Usage_Metering_and_Quota_Design_v5.md).

**Charging rule.** One distinct, valid AI request consumes one credit when the API durably accepts it. A later execution failure still costs one credit. Validation failures, quota rejections, and retries of an accepted request cost zero additional credits. Each user receives an independent allowance of X credits per UTC calendar day.

This document specifies behavior only. Technology choices, storage configuration, startup commands, and test commands are in [AI_Usage_Metering_Implementation_Plan.md](AI_Usage_Metering_Implementation_Plan.md).

## 1. Architecture and request flow

One API service owns admission, invokes the AI execution component, and exposes usage. A durable database stores all persistent state. Only the handler that commits a new admission may start execution.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as Database
    participant E as AI execution
    C->>A: Submit prompt and request key
    alt Invalid submission
        A->>D: Append 422 rejection audit
        A-->>C: Standard validation response
    else Valid submission
    A->>D: Check key and quota in one write transaction
    alt Existing key
        D-->>A: Existing request
        A-->>C: Replay or conflict
    else Exhausted quota
        A->>D: Append 429 rejection audit and commit
        A-->>C: Quota rejection
    else New request with capacity
        A->>D: Insert request and one usage event, then commit
        A->>E: Execute after commit
        E-->>A: Result or execution failure
        A->>D: Save execution outcome
        A-->>C: Return recorded outcome
    end
    end
```

### Required endpoint 1 — submit an AI request for a user

`POST /users/{user_id}/requests` accepts a nonblank prompt. For a new request within quota, the handler records one credit in the database, commits, then runs execution once. Execution waits a random 100–500 ms and has a 10% chance of failure.

```http
POST /users/user-42/requests HTTP/1.1
Content-Type: application/json
Idempotency-Key: demo-1

{"prompt":"Say hello."}
```

Example response on success (`200 OK`)

```json
{"request_id":"r-001","state":"succeeded","charged":true,"result":"Hello!"}
```

An execution failure returns `500` with the original request ID, `state: "failed"`, and `charged: true`. At quota, a new request returns `429` without a request row, usage event, or execution. The quota decision appends a separate rejection audit record in the admission transaction.

### Required endpoint 2 — read current usage and remaining credits

`GET /users/{user_id}/usage` takes no request body and consumes zero credits. It reads the current UTC period, its limit, and the user’s charge count in one snapshot. With a limit of 10, after the admission above, `GET /users/user-42/usage` returns the following `200 OK` response.

```json
{"user_id":"user-42","period_start":"2026-12-02T00:00:00Z",
 "period_end":"2026-12-03T00:00:00Z","limit":10,"consumed":1,"remaining":9}
```

A user with no activity returns `consumed: 0` and the full allowance. Both operations and their response examples are published in the API documentation.

### Readiness endpoint

`GET /health` consumes zero credits. It returns `200` with API and database
status set to `ok` only when the service can query all required SQLite tables.
If storage is unavailable, it returns `503` without exposing a path or
exception detail.

## 2. Data model and audit evidence

| Record | Fields and purpose |
|---|---|
| Quota day | UTC day (unique identifier) and nonnegative limit. One shared policy snapshot per day gives all users the same X, including users who first arrive after a restart. |
| Request | Request ID (unique identifier), user ID, client key, a fingerprint of the exact prompt, quota day, execution state, and a replayable result or error. The pair `(user_id, client_key)` is unique across days. Lookups by `(user_id, quota_day)` support metering. |
| Usage event | Request ID (unique identifier and reference to the request), UTC acceptance timestamp, and `credits` constrained to 1. Each admission inserts one immutable charge. The service only reads or appends evidence. |
| Rejection event | Rejection ID, UTC occurrence time, status and stable reason codes, optional sanitized request identity and prompt SHA-256, and quota policy details for `429`. Rows are append-only. They are not accepted requests, do not reference request rows, and do not reserve `(user_id, client_key)`. |

For a dispute, the user and client key identify an accepted request. Its usage
event shows when the credit was consumed. Its quota day identifies the limit in
force. A rejection event records only `422` validation attempts or `429` quota
decisions. Validation rows omit values that are missing, blank, or not
trustworthy; quota rows include the user, key, prompt hash, quota day, limit,
and consumed count. Raw prompt text is never stored in either ledger. A request
stores a fingerprint and a replayable execution result or error. A real
provider result may contain prompt-derived information and would require an
explicit retention, encryption, and redaction policy. This exercise retains all
accepted requests so an accepted key can still be recognized.

## 3. Quota enforcement

The database must enforce referential integrity, and a commit is acknowledged only after the charge is durable. The admission decision runs in one atomic write transaction that is serialized with other admissions before the decision is made. Read the UTC clock after that serialization is in place. The transaction has three steps.

1. Look up the user and key. An exact replay returns the recorded state, even at quota. A changed prompt under the same key returns `409`.
2. Load the daily limit. Count that user’s usage events for the day. At `consumed >= X`, append a `429` rejection event with the decision inputs, commit the transaction, and return `429`. Do not insert a request or usage event.
3. Insert the request in `accepted` state and its usage event. Commit both, then run execution outside the transaction. If either insert fails, both roll back.

With 9 of 10 credits consumed, the first writer can commit the tenth charge. The next writer sees 10 and records its rejection without consuming the key. Both endpoints use the same formula, **remaining = limit − consumed**.

## 4. Edge cases and acceptance tests

| Case | Expected behavior |
|---|---|
| Two keys race for the final credit | One admission, one `429` rejection event, one usage event, and one execution. Test through two concurrent clients against the same database. |
| Two callers submit the same key and prompt | While the first call runs, the duplicate gets `202`. After completion it gets the stored outcome. Total charges and executions both remain one. |
| Key reuse and user isolation | Changed input with the same key returns `409`. Identical input with a fresh key is a new operation. Different users may use the same key. |
| Invalid input or limits | Missing key or blank prompt returns `422` and one sanitized rejection event. X = 0 returns `429` and records the quota policy. Neither case creates a request or usage event. Negative or noninteger X prevents startup. |
| Rejected idempotency key | A key appearing only in the rejection ledger remains reusable. A later valid submission can be admitted when quota is available. |
| Midnight or configuration change | Periods include their start and exclude their end. A cross-midnight completion or replay belongs to its original admission day. Persist the daily limit at startup or first access after rollover. Restarting with a new X leaves the existing day intact. |
| Failure or client disconnect | An accepted execution failure returns `500` with `charged: true`. Losing the response never authorizes another execution under the same key. |
| Readiness | `GET /health` returns `200` only when every required table is queryable; storage failure returns a sanitized `503`. It never charges or creates audit rows. |

## 5. Failure handling

```mermaid
stateDiagram-v2
    [*] --> Accepted: Admission and charge commit
    Accepted --> Succeeded: Result recorded
    Accepted --> Failed: Execution error recorded
    Accepted --> OutcomeUnknown: No outcome by deadline
    OutcomeUnknown --> Succeeded: Late result recorded
    OutcomeUnknown --> Failed: Late error recorded
```

**Unknown outcome.** If the process dies after admission, the charge survives even if execution never started. On replay, report `202 accepted` for up to 30 seconds after admission. Beyond that deadline, return `200 outcome_unknown` with the original request ID and charge. This status is derived at read time. A late terminal result supersedes it. Replays never restart execution.

**Unavailable storage.** Limit the wait for database availability to one second. On timeout or storage failure, return `503` and tell the client to reuse its key. If commit acknowledgement is lost, the charge may already exist. A retry looks up the key before doing more work. If saving the execution outcome fails, the original admission and billing evidence survive.

## 6. Scaling and availability

On one host, API workers share one database. Concurrent reads are allowed, while admissions are serialized so only one writer decides quota at a time. Keep execution outside transactions and monitor waits for the write lock. The host and storage remain single points of failure. Separate databases on separate hosts would grant duplicate allowances.

For multiple hosts, move admission and evidence to a replicated database, serialize writes per user and period, and pause admissions during unsafe failover. Test restoration from backup.

## 7. Trade-offs and delivery scope

| Decision | Reason and cost |
|---|---|
| Charge at admission | One transaction enforces quota and records evidence. A hold becomes useful if charging moves to provider acknowledgement. |
| Append-only usage ledger | Durable events support audits. Counting recorded charges costs more than a counter and avoids drift. In-memory evidence would disappear on restart. |
| Execute during the request | Execution can finish on the original request. A broker adds a dependency and delivery retries. |
| Fixed UTC day | No reset job is needed. Two full allowances can be spent on opposite sides of midnight. |

### Part B — minimum deliverables to implement within two hours

| Required deliverable | Acceptance criterion |
|---|---|
| **AI request endpoint** | Implement `POST /users/{user_id}/requests` with the execution behavior described in Section 1. An accepted request returns a result or a recorded execution error. |
| **Per-user quota** | Enforce a configurable daily limit (default 10). With one credit remaining, two distinct concurrent requests from the same user yield exactly one admission. Another user retains their own allowance. |
| **Usage evidence** | Commit one usage event per accepted request, including execution failures. A replay adds zero events. A failed evidence insert rolls back admission, and execution never starts. |
| **Usage endpoint** | Implement `GET /users/{user_id}/usage`. For a fresh user at limit 2, consumption is 0 and remaining is 2. After one admission, the values are 1 and 1, including after restart. |
| **Automated tests** | Run the automated test suite against isolated temporary databases. Exercise both routes, the last-credit race, duplicate replay, execution failure, evidence rollback, restart, and UTC rollover. Control the clock and execution outcomes. |
| **Local storage and one-command startup** | One command starts the API on the local machine and creates the database and its structure automatically. Use the user ID in the request path as the identity for this exercise. |
| **README and API documentation** | Document prerequisites, start and test commands, configuration, where to read the API documentation, what was implemented, and what was omitted. On a fresh database at limit 2, submit key A twice and key B once. Key C receives `429`. The usage endpoint reports 2 consumed and 0 remaining. |

**Design only.** Defer multi-host deployment, failover, backup automation, authentication, a live provider, and billing export. The exercise runs entirely on one host. Concrete implementation choices are deferred to [AI_Usage_Metering_Implementation_Plan.md](AI_Usage_Metering_Implementation_Plan.md).
