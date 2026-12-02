# AI Usage Metering and Quota — Design

**TL;DR.** Every admitted AI request consumes one credit. The quota check, the charge, and its audit evidence are committed in one atomic database transaction *before* execution starts. Because the check and the charge are a single serialized write, the limit cannot be exceeded under any concurrency, and every consumed credit has exactly one durable, immutable usage event — never zero, never two. Execution failures still cost the credit; the strongest alternative, a compensating refund on confirmed failure, is analyzed in section 7 and would not change the admission transaction.

This document specifies behavior. Technology choices, startup commands, and test commands are in [AI_Usage_Metering_Implementation_Plan.md](AI_Usage_Metering_Implementation_Plan.md).

## Goals, non-goals and assumptions

**Goals — the invariants every decision below serves:**

1. A user's consumed credits never exceed the limit in force, under any concurrency.
2. Every consumed credit has exactly one durable, immutable usage event, suitable for billing, audit, and dispute resolution.
3. A client retry is always safe: the same idempotency key returns the recorded outcome and adds zero charges and zero executions.

**Non-goals** — reasonable goals deliberately excluded from this exercise: multi-host deployment and failover (section 6 gives the upgrade path), authentication, a live AI provider, billing export, per-user limits, and sliding-window quotas. Each is omitted to keep the money path small enough to be provably correct within the time budget.

**Assumptions where the brief is ambiguous:**

- **Charging rule.** One distinct, valid AI request consumes one credit when the API durably accepts it. A later execution failure still costs the credit — the brief's words are "every request … uses one credit," and section 7 weighs the fairness trade-off openly. Validation failures, quota rejections, and retries of an accepted request cost zero.
- **Period.** A fixed UTC calendar day, not a sliding window: explainable to a customer, maps to billing cycles, and needs no reset job. Each user gets an independent allowance of X credits per day.
- **Limit.** X is one shared, configurable limit for all users on a given day; a per-user limit is a column away and changes no algorithm.

## 1. Architecture and request flow

One API service owns admission, invokes the AI execution component, and exposes usage. A durable database stores all persistent state. Only the handler that commits a new admission may start execution.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as Database
    participant E as AI execution
    C->>A: Submit prompt and request key
    A->>D: Check key and quota in one write transaction
    alt Existing key or exhausted quota
        D-->>A: Existing request or quota decision
        A-->>C: Replay, conflict, or quota rejection
    else New request with capacity
        A->>D: Insert request and one usage event, then commit
        A->>E: Execute after commit
        E-->>A: Result or execution failure
        A->>D: Save execution outcome
        A-->>C: Return recorded outcome
    end
```

### Endpoint 1 — submit an AI request

`POST /users/{user_id}/requests` accepts a nonblank prompt and an `Idempotency-Key` header. For a new request within quota, the handler records one credit, commits, then runs execution once. Execution waits a random 100–500 ms and fails 10% of the time.

```http
POST /users/user-42/requests HTTP/1.1
Content-Type: application/json
Idempotency-Key: demo-1

{"prompt":"Say hello."}
```

Success returns `200 OK`:

```json
{"request_id":"r-001","state":"succeeded","charged":true,"result":"Hello!"}
```

An execution failure returns `500` with the original request ID, `state: "failed"`, and `charged: true`. At quota, a new request returns `429` with no usage event and no execution.

### Endpoint 2 — read current usage

`GET /users/{user_id}/usage` consumes zero credits and reads the current UTC period, its limit, and the user's charge count in one snapshot:

```json
{"user_id":"user-42","period_start":"2026-12-02T00:00:00Z",
 "period_end":"2026-12-03T00:00:00Z","limit":10,"consumed":1,"remaining":9}
```

A user with no activity returns `consumed: 0` and the full allowance.

## 2. Data model and audit evidence

| Record | Fields and purpose |
|---|---|
| Quota day | UTC day (unique) and nonnegative limit. One policy snapshot per day gives every user the same X, including users who first appear after a restart — an auditor can always answer "which limit was in force." |
| Request | Request ID (unique), user ID, client key, a fingerprint of the exact prompt, quota day, execution state, and a replayable result or error. `(user_id, client_key)` is unique across days; `(user_id, quota_day)` is indexed for metering. |
| Usage event | Request ID (unique, references the request), UTC acceptance timestamp, and `credits` constrained to 1. Each admission inserts exactly one charge, and the database itself rejects any update or delete of an event — immutability is enforced by the storage layer, not by application discipline. |

For a dispute: the user and client key identify the request, its usage event shows when the credit was consumed, and its quota day identifies the limit in force. Raw prompt text is not stored — only a fingerprint and the replayable outcome — because a real provider result may contain prompt-derived information and would need an explicit retention, encryption, and redaction policy. This exercise retains all records so an old key is always recognized.

## 3. Quota enforcement

The admission decision runs in one atomic write transaction, serialized with all other admissions *before* the decision is read. The serialization comes from the database itself: locally, the transaction takes the single write lock up front (SQLite `BEGIN IMMEDIATE`), so no application-level or distributed lock exists; in a server database the identical algorithm runs behind a per-user row lock, narrowing serialization from global to per-user without changing the logic. The UTC clock is read only after the lock is held, so two admissions straddling midnight cannot both decide against the old day.

The transaction has three steps:

1. Look up the user and key. An exact replay returns the recorded state, even at quota. A changed prompt under the same key returns `409`.
2. Load the daily limit and count the user's usage events for the day. At `consumed >= X`, end the transaction and return `429`.
3. Insert the request in `accepted` state and its usage event, commit both, then run execution outside the transaction. If either insert fails, both roll back and execution never starts.

With 9 of 10 credits consumed and two concurrent writers, the first commits the tenth charge; the second, serialized behind it, sees 10 and rejects. Both endpoints use the same formula: **remaining = limit − consumed**.

## 4. Edge cases

| Case | Expected behavior | Verified in |
|---|---|---|
| Two keys race for the final credit | One admission, one `429`, one usage event, one execution | `tests/test_concurrency.py` |
| Same key and prompt submitted twice | While the first runs, the duplicate gets `202`; after completion, the stored outcome. Charges and executions both stay at one | `tests/test_requests.py` |
| Key reuse and user isolation | Changed prompt under the same key → `409`. Same prompt, fresh key → new operation. Different users may share a key value | `tests/test_requests.py` |
| Invalid input or limits | Missing key or blank prompt → `422`, uncharged. X = 0 rejects new requests. Negative or noninteger X prevents startup | `tests/test_app.py` |
| Midnight and configuration change | Periods include their start, exclude their end. A cross-midnight completion or replay belongs to its admission day. Restarting with a new X leaves the existing day's snapshot intact | `tests/test_usage.py` |
| Execution failure or client disconnect | A failed execution returns `500` with `charged: true`. A lost response never authorizes a second execution under the same key | `tests/test_failures.py` |
| Evidence insert fails | Request insert and usage event commit or roll back together; execution never starts on an uncharged request | `tests/test_database.py` |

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

**Unknown outcome.** If the process dies after admission, the charge survives even if execution never started — invariant 2 holds through a crash under a single rule. On replay, the API reports `202 accepted` for up to 30 seconds after admission; beyond that it returns `outcome_unknown` with the original request ID and charge. The status is derived at read time, a late terminal result supersedes it, and replays never restart execution.

**Unavailable storage.** The service fails closed: it waits at most one second for the database, then returns `503` and tells the client to retry with the same key. If a commit acknowledgement is lost, the charge may already exist — the retry's key lookup resolves it before any new work. If saving the execution *outcome* fails, the admission and its billing evidence survive unchanged. The rejected alternative, failing open with a local buffer, risks unprovable usage — unacceptable when the ledger is the product.

## 6. Scaling

On one host, API workers share one database: reads are concurrent, admissions are serialized so a single writer decides quota at a time. Execution stays outside transactions, so the lock is held only for the admission's two inserts — the write lock is the resource to monitor. The host and its storage are single points of failure, accepted as a non-goal.

The upgrade path preserves the algorithm: move admission and evidence to a replicated server database, serialize per `(user, period)` via row locks (contention then scales with per-user traffic, not total traffic), partition the ledger by month, and pause admissions during unsafe failover rather than risking duplicate allowances. Two independent databases can never share one quota — that is why scaling out means replacing the database, not duplicating it.

## 7. Trade-offs

| Decision | Reason | Cost | Revisit when |
|---|---|---|---|
| Charge at admission | One transaction enforces quota, records evidence, and survives crashes under one rule | A user pays for a service-side execution failure | Failures become user-visible at scale, or a provider bills for timeouts — see below |
| Append-only usage ledger with DB-enforced immutability | Evidence cannot drift or be silently edited; audits read the same rows billing does | Counting events costs more than a counter | The per-user count query shows up in profiling — add a derived counter, ledger stays the truth |
| Execute during the request | The result returns on the original call; no broker, no delivery retries | A slow provider holds the HTTP request open | Latency SLOs demand async — add a queue *after* admission, never in it |
| Fixed UTC day | No reset job; auditable period boundaries | Two full allowances fit on either side of midnight | Product needs smoothing — sliding window or token bucket, at explainability cost |

**The rejected alternative: reserve, then commit or release.** The strongest competing design holds a credit at admission and converts it only on confirmed success, the way card payments authorize before capture. It guarantees a user never pays for a server-side failure — and costs a reservation lifecycle: a second guarded state transition on every request, a lease and sweeper for holds orphaned by crashes, and a rule for a success that lands after its hold was released. Roughly double the failure modes, bought for a fairness property this design can obtain more cheaply: on confirmed execution failure, append one compensating negative usage event, guarded by the request's state. The admission transaction is untouched, the ledger stays append-only in the accounting style, `consumed` becomes a sum instead of a count, and a crash before the refund leaves a bounded, visible overcharge that reconciliation repairs. Charging at admission also protects the operator in the unknown-outcome window: a timed-out provider call may still have performed billable work, and an admission-time charge never loses that evidence. The refund event is the first change I would make with more time.

## Delivery scope

Implemented in Part B: both endpoints, atomic admission with the daily limit, the append-only evidence ledger with immutability triggers, idempotent replay including the in-flight `202` and `outcome_unknown` states, and the test suite covering every row of the section 4 table against isolated temporary databases with a controlled clock and controlled execution outcomes. One command starts the service and creates its schema.

Designed only, deliberately not built: multi-host deployment, failover and backup automation, authentication, a live provider, billing export, and the compensating refund event.

**Open questions for the product owner:** Should a confirmed provider timeout be billed, given the provider may bill us? Should limits become per-user or per-plan? Is the midnight double-allowance acceptable, or is smoothing worth a less explainable window?
