# AI Usage Metering and Quota — Design

**TL;DR.** Every admitted AI request consumes one credit. The quota check, the charge, and its audit evidence are committed in one atomic database transaction *before* execution starts. Because the check and the charge are a single serialized write, the limit cannot be exceeded under any concurrency, and every consumed credit has exactly one durable, immutable usage event. Execution failures still cost the credit. Validation failures and quota rejections cost nothing, do not reserve the client key, and are recorded in a separate append-only rejection ledger. The strongest fairness alternative, a compensating refund on confirmed failure, is analyzed in section 7 and would not change the admission transaction.

This document specifies behavior. Technology choices, startup commands, and test commands are in [AI_Usage_Metering_Implementation_Plan.md](AI_Usage_Metering_Implementation_Plan.md). The suite that checks this contract is explained in [AI_Usage_Metering_Tests.md](AI_Usage_Metering_Tests.md).

## Goals, non-goals and assumptions

**Goals — the invariants every decision below serves:**

1. A user's consumed credits never exceed the limit in force, under any concurrency.
2. Every consumed credit has exactly one durable, immutable usage event, suitable for billing, audit, and dispute resolution.
3. A client retry is always safe: the same idempotency key returns the recorded outcome and adds zero charges and zero executions.
4. A rejection is distinguishable from an admission. It costs zero credits, creates no request, and leaves the client key reusable.

**Non-goals** — reasonable goals deliberately excluded: multi-host deployment and failover (section 6 gives the upgrade path), authentication, a live AI provider, billing export, per-user limits, sliding-window quotas, and automatic refunds. Each is omitted to keep the money path small enough to be checked within the exercise.

**Assumptions where the brief is ambiguous:**

- **Charging rule.** One distinct, valid AI request consumes one credit when the API durably accepts it. A later execution failure still costs the credit — the brief's words are "every request … uses one credit," and section 7 weighs the fairness trade-off. Validation failures, quota rejections, and retries of an accepted request cost zero.
- **Period.** A fixed UTC calendar day, not a sliding window: explainable to a customer, maps to billing cycles, and needs no reset job. Periods include their start and exclude their end. Each user gets an independent allowance of X credits per day.
- **Limit.** X is one shared, configurable, nonnegative limit for all users on a given day. A per-user limit is a column away and changes no algorithm. `0` is valid and rejects every new request. A negative or noninteger X prevents startup.

## 1. Architecture and request flow

One API service owns admission, invokes the AI execution component, exposes usage, and reports readiness. A durable database stores all persistent state. Only the handler that commits a new admission may start execution.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as Database
    participant E as AI execution
    C->>A: Submit prompt and request key
    alt Invalid submission
        A->>D: Append 422 rejection audit
        A-->>C: Validation response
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

The `422` audit is best-effort and sits outside admission. If that write fails, the client still receives the validation response. A `429` audit is part of the admission transaction: the rejection is committed with the quota decision, or the client receives `503` and no decision is published.

### Endpoint 1 — submit an AI request

`POST /users/{user_id}/requests` accepts a nonblank prompt and a nonblank `Idempotency-Key` header. Whitespace-only values are blank. A nonblank prompt is fingerprinted exactly, including surrounding spaces. For a new request within quota, the handler records one credit, commits, then runs execution once. Execution waits a random 100–500 ms and fails 10% of the time.

```http
POST /users/user-42/requests HTTP/1.1
Content-Type: application/json
Idempotency-Key: demo-1

{"prompt":"Say hello."}
```

| Status | When |
|---:|---|
| `200` | Stored success, replayed success, or derived `outcome_unknown` |
| `202` | Matching request is still `accepted` and inside the 30-second outcome window |
| `409` | Same user and key, different prompt. No new charge |
| `422` | Missing key, blank prompt, or other invalid input. Best-effort rejection audit, no charge, key not reserved |
| `429` | New request at quota. Rejection audit committed, no request, no usage event, no execution, key not reserved |
| `500` | Recorded execution failure. Original request ID, `state: "failed"`, `charged: true` |
| `503` | Admission storage is unavailable, or saving the execution outcome fails. Retry the same key. No second charge or execution |

Success returns `200 OK`:

```json
{"request_id":"r-001","state":"succeeded","charged":true,"result":"Hello!"}
```

An exact replay returns the recorded state even when the user is at quota. Replays never restart execution.

### Endpoint 2 — read current usage

`GET /users/{user_id}/usage` consumes zero credits. It takes the admission write transaction, persists the current UTC day's limit if that snapshot does not exist yet, and counts the user's charges in that same transaction. Every usage read takes the write lock; the insert changes a row only on the day's first access. A fresh user therefore returns the full allowance, and that read is what freezes X for the day.

```json
{"user_id":"user-42","period_start":"2026-12-02T00:00:00Z",
 "period_end":"2026-12-03T00:00:00Z","limit":10,"consumed":1,"remaining":9}
```

`remaining = max(limit − consumed, 0)`. Under invariant 1 the subtraction is enough; the floor keeps a corrupt count from publishing a negative balance. Storage failure returns `503` and creates no charge.

### Endpoint 3 — readiness

`GET /health` consumes zero credits and writes no business data. It returns `200` with `{"status":"ok","database":"ok"}` only when the service can see every required table: `quota_days`, `requests`, `usage_events`, and `rejection_events`. If storage is unavailable or the schema is incomplete, it returns `503` with `{"detail":"database unavailable"}` and does not expose a path or exception text.

## 2. Data model and audit evidence

| Record | Fields and purpose |
|---|---|
| Quota day | UTC day (unique) and nonnegative limit. One policy snapshot per day gives every user the same X, including users who first appear after a restart. The first successful access of that day stores it. A later restart with a new X leaves the stored day intact. |
| Request | Request ID (unique), user ID, client key, a SHA-256 fingerprint of the exact UTF-8 prompt, quota day, execution state, and a replayable result or error. `(user_id, client_key)` is unique across days. `(user_id, quota_day)` is indexed for metering. Stored states are `accepted`, `succeeded`, and `failed`. `outcome_unknown` is derived at read time and is not stored. |
| Usage event | Request ID (unique, references the request), UTC acceptance timestamp, and `credits` constrained to 1. Each admission inserts exactly one charge. The database rejects any update or delete. A charge cannot exist without its request. |
| Rejection event | Rejection ID, UTC occurrence time, status restricted to `422` or `429`, and a stable reason code. Identity fields and a 64-character prompt hash are stored only when the submitted value is nonblank. A `429` row requires the user, client key, prompt hash, quota day, limit, and consumed count that produced the decision. A `422` row leaves missing, blank, or untrusted values null and never stores limit or consumed. Rows are append-only. They do not reference request rows and do not reserve `(user_id, client_key)`. |

For a dispute: the user and client key identify an accepted request, its usage event shows when the credit was consumed, and its quota day identifies the limit in force. A rejection event records only a validation attempt or a quota decision. Raw prompt text is stored in neither ledger. A request stores a fingerprint and the replayable outcome, because a real provider result may contain prompt-derived information and would need an explicit retention, encryption, and redaction policy. This exercise retains all records so an old key is always recognized.

## 3. Quota enforcement

The database enforces referential integrity, and a commit is acknowledged only after the charge is durable. The admission decision runs in one atomic write transaction, serialized with every other admission and usage read *before* the decision is read. Locally, the transaction takes the single SQLite write lock up front (`BEGIN IMMEDIATE`), so no application-level lock exists. The UTC clock is read only after that lock is held, so two admissions straddling midnight cannot both decide against the old day.

Validation happens before this transaction. A `422` attempts its own short audit write and does not open admission.

The admission transaction then has three steps:

1. Look up the user and key. An exact replay returns the recorded state, even at quota. A changed prompt under the same key returns `409` and writes nothing.
2. Load or create the daily limit and count the user's usage events for the day. At `consumed >= X`, append the `429` rejection event, commit, and return `429`. Do not insert a request or usage event.
3. Insert the request in `accepted` state and its usage event, commit both, then run execution outside the transaction. If either insert fails, both roll back and execution never starts.

With 9 of 10 credits consumed and two concurrent writers, the first commits the tenth charge; the second, serialized behind it, sees 10, records one rejection, and does not consume the key. The admission decision and the usage response use the same balance: **remaining = max(limit − consumed, 0)**.

## 4. Edge cases

| Case | Expected behavior | Verified in |
|---|---|---|
| Two keys race for the final credit | One admission, one `429` rejection event, one usage event, one execution | [tests/test_concurrency.py](../tests/test_concurrency.py) |
| Same key and prompt submitted twice | While the first runs, the duplicate gets `202`. After completion, the stored outcome. Charges and executions both stay at one | [tests/test_requests.py](../tests/test_requests.py), [tests/test_concurrency.py](../tests/test_concurrency.py) |
| Key reuse and user isolation | Changed prompt under the same key returns `409`. Same prompt, fresh key is a new operation. Different users may share a key value | [tests/test_requests.py](../tests/test_requests.py) |
| Invalid input | Missing key or blank prompt returns `422`, one sanitized rejection when the audit write succeeds, and no request or usage event. If the audit write fails, the `422` still stands and no ledger changes | [tests/test_requests.py](../tests/test_requests.py) |
| Limits | X = 0 rejects new requests and records the zero-limit policy. Negative or noninteger X prevents startup | [tests/test_requests.py](../tests/test_requests.py), [tests/test_app.py](../tests/test_app.py) |
| Rejected key | A key that appears only in the rejection ledger stays reusable. A later valid submission can be admitted when quota is available, including on a later day | [tests/test_requests.py](../tests/test_requests.py) |
| Midnight and configuration change | Periods include their start and exclude their end. A cross-midnight completion or replay belongs to its admission day. Restarting with a new X leaves the existing day's snapshot intact | [tests/test_usage.py](../tests/test_usage.py), [tests/test_requests.py](../tests/test_requests.py) |
| Execution failure or client disconnect | A failed execution returns `500` with `charged: true`. A lost response never authorizes a second execution under the same key | [tests/test_failures.py](../tests/test_failures.py) |
| Evidence insert fails | Request insert and usage event commit or roll back together. Execution never starts on an uncharged request | [tests/test_requests.py](../tests/test_requests.py) |
| Ledger immutability | Usage and rejection events reject updates and deletes. A charge cannot reference a missing request. A `422` cannot carry quota counters, and a `429` must carry its decision inputs | [tests/test_database.py](../tests/test_database.py) |
| Unknown outcome and storage loss | After 30 seconds an accepted request is reported as `outcome_unknown`. A lock timeout returns `503` without a rejection or charge. A failed outcome write keeps the admission, and the retry does not execute again | [tests/test_failures.py](../tests/test_failures.py) |
| Readiness | `GET /health` returns `200` only when every required table is visible. Storage failure returns a sanitized `503` and never charges or audits | [tests/test_app.py](../tests/test_app.py) |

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

`OutcomeUnknown` is client-visible only. The stored row remains `accepted` until a terminal result is written.

**Unknown outcome.** If the process dies after admission, the charge survives even if execution never started — invariant 2 holds through a crash under a single rule. On replay, the API reports `202 accepted` for up to 30 seconds after admission. Beyond that it returns `200` with `state: "outcome_unknown"`, the original request ID, and the charge. The status is derived at read time, a late terminal result supersedes it, and replays never restart execution.

**Unavailable storage.** The service fails closed. It waits at most one second for the database, then returns `503`. Admission and outcome-write failures tell the client to retry the same key. Usage and readiness failures do not, because they have no request to retry. A lock timeout is not a quota decision, so it writes no rejection event. If a commit acknowledgement is lost, the charge may already exist; the retry's key lookup resolves it before any new work. If saving the execution outcome fails, the admission and its billing evidence survive unchanged and the client receives `503`. The rejected alternative, failing open with a local buffer, risks unprovable usage — unacceptable when the ledger is the product.

**Validation audit failure.** A malformed submission still returns `422` when the rejection insert cannot be stored. The validation response is the contract. Quota rejection does not get this exception: its audit commits in the same transaction as the decision.

## 6. Scaling

On one host, API workers share one database. WAL allows concurrent readers, but every admission and every usage read takes the single write lock, so one writer decides quota at a time. Execution stays outside transactions, and the lock is held only for the admission's lookup and inserts. The write lock is the resource to monitor. The host and its storage are single points of failure, accepted as a non-goal. Two independent databases can never share one quota.

The upgrade path preserves the decision order and replaces the global lock. A server database cannot simply "lock the user row," because this schema has no `(user_id, quota_day)` row. The port has to insert or lock a row that represents that user and period *before* counting charges, then count the ledger under that row lock. Contention then scales with per-user traffic. A derived counter may later live on that row; the usage ledger stays the audit source. Partition the ledger by month, and pause admissions during unsafe failover rather than risking duplicate allowances. Restoration from backup has to be tested before that deployment is trusted.

## 7. Trade-offs

| Decision | Reason | Cost | Revisit when |
|---|---|---|---|
| Charge at admission | One transaction enforces quota, records evidence, and survives crashes under one rule | A user pays for a service-side execution failure | Failures become user-visible at scale, or a provider bills for timeouts — see below |
| Append-only usage ledger with database-enforced immutability | Evidence cannot drift or be silently edited. Audits read the same rows billing does | Counting events costs more than a counter | The per-user count query shows up in profiling. Add a derived counter; the ledger stays the truth |
| Separate rejection ledger | `422` and `429` attempts are auditable without becoming charges or reserving keys | Extra writes, and a second immutability surface. A failed `422` audit can leave a validation response with no row | Product needs a guaranteed audit of malformed input. That requires accepting `503` when the audit cannot be stored |
| Usage reads take the write transaction | The first read of a day freezes X in the same transaction that counts charges, so the snapshot cannot race an admission | Usage reads wait behind admissions even after the snapshot exists | The snapshot is known to exist. A later read can use a read transaction |
| Execute during the request | The result returns on the original call. No broker and no delivery retries | A slow provider holds the HTTP request open | Latency SLOs demand async. Add a queue *after* admission, never inside it |
| Fixed UTC day | No reset job. Auditable period boundaries | Two full allowances fit on either side of midnight | Product needs smoothing. A sliding window or token bucket costs explainability |

**The rejected alternative: reserve, then commit or release.** The strongest competing design holds a credit at admission and converts it only on confirmed success, the way card payments authorize before capture. It guarantees a user never pays for a server-side failure. It also adds a reservation lifecycle: a second guarded state transition on every request, a lease and sweeper for holds orphaned by crashes, and a rule for a success that lands after its hold was released. Roughly double the failure modes, bought for a fairness property this design can obtain more cheaply.

On confirmed execution failure, append one compensating negative usage event, guarded by the request's `failed` state. The admission transaction stays untouched. The ledger stays append-only. `consumed` becomes a sum of credits. A crash before the refund leaves a bounded, visible overcharge that reconciliation repairs. Charging at admission also protects the operator in the unknown-outcome window: a timed-out provider call may still have performed billable work, and an admission-time charge never loses that evidence.

The current schema cannot represent that refund. `credits` is constrained to 1, and the request ID is the usage event's primary key, so a request can have only one event. A refund needs its own event identity, a signed credit or an explicit charge/refund type, and a rule that each request has at most one charge and one refund. The refund event is the first change to make with more time.

## Delivery scope

Implemented: both product endpoints, `GET /health`, atomic admission with the daily limit, the append-only usage ledger and rejection ledger with immutability triggers, idempotent replay including the in-flight `202` and derived `outcome_unknown` states, and the test suite covering section 4 against isolated temporary databases with a controlled clock and controlled execution outcomes. One command starts the service and creates its schema.

Designed only, deliberately not built: multi-host deployment, failover and backup automation, authentication, a live provider, billing export, per-user or per-plan limits, and the compensating refund event.

**Open questions for the product owner:** Should a confirmed provider timeout be billed, given the provider may bill us? Should limits become per-user or per-plan? Is the midnight double-allowance acceptable, or is smoothing worth a less explainable window? Should a validation attempt be allowed to return `422` when its audit row cannot be stored?
