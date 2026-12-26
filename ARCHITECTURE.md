# Tomato Live architecture



<img width="1536" height="1024" alt="Tomato Live Backend Architecture" src="https://github.com/user-attachments/assets/4cafd669-1b43-43d6-848f-4c8f8693f17d" />

## System overview

```mermaid
flowchart LR
    Customer[Customer / browser]
    Restaurant[Restaurant client]
    Rider[Rider client]
    Provider[Payment provider]
    LLM[Optional OpenAI-compatible LLM]
    API[FastAPI API process]
    Worker[Independent dispatch worker]
    DB[(PostgreSQL)]
    Redis[(Redis GEO and presence)]

    Customer -->|HTTPS, JWT| API
    Restaurant -->|HTTPS, JWT| API
    Rider -->|HTTPS, JWT and location| API
    Provider -->|raw body + HMAC signature| API
    API -->|users, orders, payments, dispatch state| DB
    API -->|rider coordinates and online state| Redis
    API -->|SSE snapshots| Customer
    API -->|authorized facts and bounded tool calls| LLM
    API -->|READY transaction writes durable job| DB
    Worker -->|locks and claims due jobs| DB
    Worker -->|nearest fresh rider search| Redis
    Worker -->|offer and assignment transactions| DB
```

The API and dispatch worker are separate processes and share PostgreSQL and
Redis. A READY request commits a durable dispatch job; it does not run rider
search or wait for an offer in the HTTP handler. `/health` reports process
availability only, not dependency health. This repository currently has no
Dockerfile or Compose definition.

## Request and data flow

1. Registration stores Argon2 password hashes. Login validates a password and
   returns a signed JWT containing the user ID and one of `customer`,
   `restaurant`, `rider`, or `admin`.
2. A customer creates an order with an `Idempotency-Key`. PostgreSQL's unique
   constraint makes that key durable and duplicate requests return the existing
   order when the request body matches.
3. The payment webhook checks HMAC-SHA256 against the exact raw request bytes,
   validates the event and amount, and stores the event ID once. An unpaid order
   cannot advance.
4. The order state machine permits only
   `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`. Cancellation is a
   timestamp on an order, not a sixth state, and is limited to pre-pickup orders.
5. A transaction that changes an order to READY also inserts its durable
   `dispatch_jobs` row. The independent worker finds that row, selects an online
   rider from Redis GEO, and writes a 30-second rider offer.
6. The rider accepts through the API. PostgreSQL serializes the offer and order
   assignment. On expiry the worker expires the offer and returns the job to
   pending so it can try the next eligible rider.
7. Customer tracking streams status, location and ETA changes over SSE. The
   support endpoint reads the same order facts from PostgreSQL and rider facts
   from Redis before it builds a grounded answer.

## Data model

```mermaid
erDiagram
    USERS ||--o{ ORDERS : restaurant_or_rider_assignment
    ORDERS ||--o{ PAYMENT_WEBHOOK_EVENTS : paid_by
    ORDERS ||--o| DISPATCH_JOBS : dispatches
    ORDERS ||--o{ RIDER_OFFERS : offered_for
    USERS ||--o{ RIDER_OFFERS : receives

    USERS {
        string id PK
        string email UK
        string password_hash
        string role
        float latitude
        float longitude
        int rider_capacity
    }
    ORDERS {
        string id PK
        string idempotency_key UK
        jsonb request_data
        string restaurant_id FK
        string rider_id FK
        string status
        bigint total_amount
        datetime paid_at
        datetime cancelled_at
    }
    PAYMENT_WEBHOOK_EVENTS {
        string event_id PK
        string order_id FK
        bigint amount
        datetime processed_at
    }
    DISPATCH_JOBS {
        string id PK
        string order_id UK_FK
        string status
        int offer_round
        datetime next_attempt_at
    }
    RIDER_OFFERS {
        string id PK
        string order_id FK
        string rider_id FK
        string status
        int offer_round
        datetime expires_at
        datetime accepted_at
    }
```

The authenticated customer ID is stored in `orders.request_data.customer_id`
with the order items and optional drop-off coordinates. `restaurant_id` and
`rider_id` are separate user foreign keys. A partial unique PostgreSQL index
allows at most one `PENDING` rider offer per order. Payment event IDs are
primary keys, and each order has one durable dispatch job.

Redis holds rider location and liveness, not the authoritative order state:

| Key | Redis type | Purpose |
|---|---|---|
| `tomato:riders:geo` | GEO sorted set | Search coordinates by restaurant radius and distance |
| `tomato:riders:coordinates` | Hash | Preserve exact latitude/longitude values |
| `tomato:riders:last_update` | Sorted set | Server-received update time; online for less than 60 seconds |
| `tomato:riders:sample_time` | Hash | Rider-provided timestamp |

The Redis key names are currently global rather than configurable by namespace.
Do not run load or evaluation tools against a shared live Redis instance.

## Dispatch and concurrency

- The worker polls PostgreSQL for due jobs. It locks one job with
  `FOR UPDATE SKIP LOCKED`, allowing multiple worker processes to split jobs.
- Rider candidates come from Redis GEO, then PostgreSQL verifies the user role
  and capacity. Redis last-update time filters offline riders.
- An offer stores `created_at` and `expires_at`; the configured contract is a
  30-second window. If it expires, the worker marks it expired, reopens the job,
  and advances to another eligible rider. Jobs with no eligible rider get a
  future retry time.
- Acceptance locks the dispatch job, offer, rider and order in PostgreSQL,
  rechecks offer status and expiry, rechecks capacity and liveness, then records
  the rider assignment and accepted offer in one transaction.
- Order row locks serialize status transitions and payment updates. The unique
  idempotency key and unique payment event ID are enforced by PostgreSQL.
- The partial unique index on pending offers prevents two pending offers for
  the same order even if workers race.

Dispatch worker integration tests use a dedicated PostgreSQL database through
`TEST_DATABASE_URL` and real Redis through `REDIS_URL`. Other endpoint tests
mostly use isolated SQLite files; SQLite is not evidence for PostgreSQL row-lock
behavior. The configured test database must be disposable and separate from
production.

## AI support and data boundaries

`OrderSupportTools` binds every database/Redis operation to the one order that
the authenticated user was authorized to access. It reads status, payment,
assignment, rider location, ETA and an operations delay classification. Model
tool arguments are ignored; a tool name can only invoke a server-defined
operation for that bound order. Customer-facing text is composed by server code
from returned facts, rather than trusting free-form model claims.

If no provider key is configured, the provider is disabled or a request fails,
support returns the deterministic fallback and sets `source` to `fallback`.
When configured, the OpenAI-compatible model selects an intent and may request
bounded tools; the response still uses server-composed facts and sets `source`
to `llm`. Automated provider tests use fake HTTP responses. Unless a live
provider call is separately recorded, those tests do not prove the provider is
available. No support prompt/answer history is persisted.

## Technology decisions

| Technology | Reason in this project |
|---|---|
| FastAPI | Typed request validation, dependency-based auth and OpenAPI/Swagger |
| PostgreSQL | Durable orders, payment event deduplication, dispatch queue and row locks |
| Redis | Fast GEO rider lookup and low-latency presence/location reads |
| SQLAlchemy | Shared model and transaction layer for API and worker |
| Separate polling worker | READY requests enqueue durable work and return without dispatch waits |
| SSE | Pushes customer order/location changes without a client polling endpoint |
| Optional OpenAI-compatible provider | Intent/tool selection only; deterministic grounded fallback works without a key |

## Evaluation, simulator and deployment notes

`POST /api/eval/actors` is registered in OpenAPI and returns 404 unless
`ENABLE_EVAL_ENDPOINTS=true` was set before process startup. Keep it disabled
outside the evaluator environment.

No 200-order/100-rider simulator exists. A safe simulator needs a dedicated
disposable PostgreSQL database and Redis instance/database; the worker consumes
all due jobs in its configured database and current Redis keys are global. This
audit did not add or run a simulator.

Production must supervise separate API and worker processes and provide both
with the same PostgreSQL and Redis configuration. Exact launch commands and
release migration steps are in [README.md](README.md#deployment-commands).
