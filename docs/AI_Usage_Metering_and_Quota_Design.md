# AI Usage Metering and Quota — Design

**TL;DR.** Every admitted AI request consumes one credit. The quota check, the charge, and its usage evidence commit in one serialized database transaction before execution starts. A later execution failure still costs that credit. Validation failures and quota rejections cost nothing, create no request, and leave the client key reusable. Retrying the same user, key, and exact prompt returns the recorded outcome and adds neither a charge nor an execution.

This document specifies behavior. Technology choices, startup commands, and test commands are in [AI_Usage_Metering_Implementation_Plan.md](AI_Usage_Metering_Implementation_Plan.md). The suite is explained in [AI_Usage_Metering_Tests.md](AI_Usage_Metering_Tests.md).

## Invariants and assumptions

1. Consumed credits never exceed the limit in force, under any concurrency.
2. Every consumed credit has exactly one durable, immutable usage event, suitable for billing, audit, and a dispute.
3. A client retry is always safe: the same idempotency key returns the recorded outcome and adds zero charges and zero executions.
4. A rejection is not an admission. It costs zero, creates no request, and leaves the client key reusable.

The brief says every request uses one credit. This design charges one distinct, valid request when the API durably accepts it. A service-side execution failure does not reverse that charge. Section 7 weighs the fairness alternative.

The period is a fixed UTC calendar day. It includes its start, excludes its end, needs no reset job, and maps to a billing cycle. Every user gets the same configurable, nonnegative daily allowance X. `0` is valid and rejects every new request. A negative or noninteger X prevents startup. A per-user limit would be another column and would not change the algorithm.

Authentication, a live provider, billing export, sliding-window quotas, multi-host failover, and automatic refunds are non-goals. Section 6 is the upgrade path. The money path stays small enough to check.

## 1. Architecture and request flow

One API owns admission, execution, usage, and readiness. Only the handler that commits a new admission may start execution. Execution waits a random 100–500 ms and fails about 10% of the time, and it starts only after the admission transaction closes.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as Database
    participant E as AI execution
    C->>A: Submit prompt and key
    alt Invalid submission
        A->>D: Best-effort 422 audit
        A-->>C: 422
    else Valid submission
        A->>D: One serialized admission transaction
        alt Known key
            A-->>C: Replay or 409
        else Quota exhausted
            A->>D: Commit 429 audit
            A-->>C: 429
        else Capacity remains
            A->>D: Commit request and one charge
            A->>E: Execute after commit
            A->>D: Save outcome
            A-->>C: Recorded outcome
        end
    end
```

A `422` audit sits outside admission. If that write fails, the validation response still stands and no ledger row is required. A `429` audit commits with the quota decision. If it cannot commit, the client receives `503` and no decision is published.

### Submit an AI request

`POST /users/{user_id}/requests` requires a nonblank `Idempotency-Key` header and a nonblank JSON prompt. Whitespace-only values are blank. A nonblank prompt is fingerprinted as the SHA-256 of its exact UTF-8 bytes, including surrounding spaces. The raw prompt is not stored.

| Status | Result |
|---:|---|
| `200` | Stored success, replayed success, or derived `outcome_unknown` |
| `202` | Matching request still `accepted`, within 30 seconds of admission |
| `409` | Same user and key, different prompt. No committed write |
| `422` | Invalid input. Best-effort rejection audit, no charge, key reusable |
| `429` | New request at quota. Audit committed; no request, usage event, or execution |
| `500` | Recorded execution failure: original request ID, `state: "failed"`, `charged: true` |
| `503` | Admission storage or the outcome write failed. Retry the same key; no second charge |

Success:

```json
{"request_id":"r-001","state":"succeeded","charged":true,"result":"Hello!"}
```

An exact replay returns the recorded state even at quota, and it never restarts execution.

### Read current usage

`GET /users/{user_id}/usage` consumes zero credits, but it is not a lock-free read. The handler samples the current UTC day, then takes the admission write transaction, creates that day's limit if the snapshot is absent, and counts the user's charges. The insert changes a row only on the day's first successful access, whether that access is this read or an admission. A fresh user therefore receives the full allowance, and that read freezes X. Restarting with a new X leaves the stored day intact.

```json
{"user_id":"user-42","period_start":"2026-12-02T00:00:00Z",
 "period_end":"2026-12-03T00:00:00Z","limit":10,"consumed":1,"remaining":9}
```

`remaining = max(limit − consumed, 0)`. The floor matters only if stored data already violates the first invariant. Storage failure returns `503` and creates no charge. The response does not mention an idempotency key, because the read has no request to retry.

### Check readiness

`GET /health` consumes zero credits and writes no business data. It returns `200` with `{"status":"ok","database":"ok"}` only when `quota_days`, `requests`, `usage_events`, and `rejection_events` are present. Otherwise it returns `503` with `{"detail":"database unavailable"}`, without a path, exception text, charge, or audit row.

## 2. Data model

| Record | Contract |
|---|---|
| Quota day | Unique UTC day and nonnegative limit. One snapshot gives every user the same X, including a user first seen after a restart. |
| Request | Unique request ID, user, client key, exact-prompt fingerprint, quota day, and replayable result or error. `(user_id, client_key)` is unique across days. Stored states are `accepted`, `succeeded`, and `failed`. |
| Usage event | One row per request, acceptance time, and `credits` constrained to 1. The database rejects updates and deletes. A charge cannot exist without its request. |
| Rejection event | Append-only `422` or `429` audit with a stable reason. Identity and a 64-character prompt hash are stored only for nonblank submitted values. A `429` requires user, key, hash, quota day, limit, and consumed count. A `422` leaves untrusted values null and never stores limit or consumed. It neither references a request nor reserves a key. |

`outcome_unknown` is derived while reading. The stored row stays `accepted` until a terminal result is written. For a dispute, the user and key identify the request, the usage event shows when the credit was consumed, and the quota day shows the limit then in force. A rejection records only a validation attempt or a quota decision. Records are retained so an old key is always recognized. A real provider result may contain prompt-derived information and would need a retention, encryption, and redaction policy.

## 3. Quota enforcement

Referential integrity is enforced by the database, and the commit is acknowledged only after the charge is durable. Admission takes the single SQLite write lock with `BEGIN IMMEDIATE` before reading the decision, so it is serialized with every other admission and usage read. There is no application lock. The UTC clock is read only after the lock is held, so two admissions that straddle midnight cannot both use the old day.

Validation comes first and does not open this transaction. Admission then has three steps.

1. Look up the user and key. An exact match replays, even at quota. A different prompt returns `409` and commits nothing.
2. Load or create the daily limit and count that user's usage events. At `consumed >= X`, append the `429` audit, commit, and return `429` without a request, usage event, or execution.
3. Insert the request as `accepted` and its one-credit event. If either insert fails, both roll back and execution never starts.

With 9 of 10 credits consumed, two concurrent new keys cannot both commit. The first writes the tenth charge. The second sees 10, records one rejection, and leaves its key reusable. Admission and usage use the same remaining balance.

## 4. Edge cases

| Case | Handling |
|---|---|
| Two keys race for the final credit | One admission, one `429` audit, one charge, one execution |
| Same key and prompt twice | In flight: `202`. After completion: the stored outcome. Charges and executions stay at one |
| Same key, different prompt | `409`, nothing committed. No rejection row: the existing request row is itself the evidence of the conflict |
| Fresh key, same prompt | A new operation and a new charge. Different users may reuse the same key text |
| Invalid input | `422` with a sanitized best-effort audit, no charge, key reusable — the response stands even when the audit write fails |
| Limit configuration | X = 0 rejects every new request and records the policy. Negative or noninteger X prevents startup |
| Previously rejected key | A key seen only in the rejection ledger stays admissible later, when quota allows |
| Midnight | The clock is read under the write lock. A cross-midnight completion or replay belongs to its admission day |
| Restart with a new X | The stored day's snapshot wins. The new X applies from the next day's first access |
| Execution failure or lost response | `500` with `charged: true`. A lost response never authorizes a second execution under that key |
| Evidence insert fails | Request and charge roll back together. Execution never starts on an uncharged request |
| Outcome write fails | `503`; the admission and charge survive. Nothing retries the write — see section 5 |
| Lock timeout or storage down | Sanitized `503`, no charge, no rejection row: a timeout is not a quota decision |

Every row is exercised by the suite against isolated temporary databases with a controlled clock and controlled execution outcomes. The case-to-test mapping is in [AI_Usage_Metering_Tests.md](AI_Usage_Metering_Tests.md).

## 5. Failure handling

If the process dies after admission, the charge survives even when execution never started. A replay is `202` with state `accepted` for up to 30 seconds. After that it is `200` with `outcome_unknown`, the original request ID, and the charge. A late success or failure supersedes that derived status. Replays never restart execution. When the outcome write itself fails, nothing retries it: that request remains `outcome_unknown` by design, because the charge — not the outcome — is the billing evidence, and a reconciliation pass can settle it later.

The service fails closed. It waits at most one second for the database, then returns `503`. Admission and outcome-write failures tell the client to retry the same key. Usage and readiness failures do not. A lock timeout is not a quota decision and writes no rejection. If a commit acknowledgement is lost, the retry looks up the key before doing new work. If saving the outcome fails, the admission and its billing evidence remain. A local buffer that accepts work while storage is down is rejected: the ledger would no longer be provable.

Validation is the exception to fail-closed auditing. A malformed submission still returns `422` when its audit cannot be stored. Quota rejection does not get that exception, because its audit is inside the decision transaction.

## 6. Scaling

On one host, workers share one database. WAL permits concurrent readers, but every admission and every usage read takes the single write lock, so one writer decides quota at a time. The lock covers the lookup and inserts, not execution. The host and database file are accepted single points of failure. Two independent databases cannot share one quota, because each would grant its own allowance.

The upgrade keeps the decision order and replaces the global lock. This schema has no `(user_id, quota_day)` row, so a server database cannot simply lock "the user." The port must insert or lock a row for that user and period before counting charges. Contention then follows one user's traffic. A derived counter may later live on that row; the ledger remains the audit source. Partition the ledger by month, pause admissions during unsafe failover, and test restoration before trusting the deployment.

## 7. Trade-offs

| Decision | Reason and cost | Revisit when |
|---|---|---|
| Charge at admission | One transaction enforces the limit, records evidence, and survives a crash. The user pays for a service-side failure. | Failures are common, or the provider bills timeouts. |
| Append-only usage ledger | The database rejects edits, so billing and audit read the same rows. Counting costs more than a counter. | The count appears in profiling. Add a derived counter and keep the ledger as truth. |
| Separate rejection ledger | Attempts are auditable without charges or reserved keys. A failed `422` write can leave a response with no row. | Malformed input must always be audited. Return `503` when its row cannot be stored. |
| Usage reads take the write lock | The first access freezes X in the same transaction that counts charges. Later reads still wait behind writers. | The snapshot exists. Use a read transaction afterward. |
| Execute on the request | The caller gets the result without a broker. A slow provider holds the HTTP call open. | Latency requires a queue. Place it after admission, never inside the transaction. |
| Fixed UTC day | No reset job, and the boundary is explainable. Two allowances fit around midnight. | Smoothing matters more than a simple billing period. |

Reserving a credit and capturing it only on success would stop the user paying for a confirmed server failure. It also adds a second transition, a lease for crashed holds, and a rule for success that arrives after release. The cheaper version leaves admission unchanged. On a confirmed `failed` state, append one negative usage event. `consumed` becomes a sum of credits. A crash before that refund leaves a visible, bounded overcharge. An admission-time charge still preserves evidence when a timed-out provider may already have done billable work.

The schema cannot represent that refund. `credits` must equal 1, and the request ID is the usage event's primary key, so a request has only one event. A refund needs its own identity, a signed credit or charge/refund type, and at most one charge and one refund per request. It is the first change to make with more time.

## Delivery scope

Implemented: both product endpoints, `GET /health`, atomic daily admission, both immutable ledgers, idempotent replay including `202` and derived `outcome_unknown`, the section 4 tests, and an optional dedicated seeded startup for demonstration. The normal one-command startup creates a clean schema; the seeded command owns a separate sample database and assumes that database is not prepopulated by normal traffic.

Designed only: multi-host deployment, failover and backup automation, authentication, a live provider, billing export, per-user or per-plan limits, and the compensating refund.

**Open questions.** Should a confirmed provider timeout be billed when the provider may bill us? Should X become per user or per plan? Is the midnight double allowance acceptable? Should validation return `422` when its audit row cannot be stored?
