# Tomato Live backend

Tomato Live's FastAPI backend, with PostgreSQL persistence, Redis rider
locations, authentication, order management, payment webhooks, and dispatch.

## Requirements

- Python 3.10 or newer
- PostgreSQL and Redis must be running and reachable from both the API and the
  dispatch worker. `GET /health` confirms only that the API process responds.
- Docker/Compose files are not included in this workspace; the commands below
  run the API and worker as host processes.

Install PostgreSQL for Windows and start its service. Redis must also be
reachable from Windows; Redis running only inside WSL is not enough unless the
Windows application can connect to the address in `REDIS_URL`. For a fresh
PostgreSQL install, create an application role and database from `psql` (use
your own password at the prompt):

```powershell
$psql = "C:\Program Files\PostgreSQL\19\bin\psql.exe"
& $psql -h localhost -p 5432 -U postgres -d postgres
```

At the `psql` prompt, run:

```sql
CREATE ROLE tomato LOGIN;
\password tomato
CREATE DATABASE tomato_live OWNER tomato;
```

If Redis is hosted in WSL, start it inside the Ubuntu terminal and check
`redis-cli ping` there, then separately confirm Windows can connect to the
address configured in `REDIS_URL`. Do not bind Redis to a public network
interface for local development.

## Run the API

1. Open a terminal in the project folder.
2. Create a virtual environment:

   ```powershell
   py -m venv .venv
   ```

3. Activate it in PowerShell:

   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```

4. Install the Python packages:

   ```powershell
   python -m pip install -r requirements.txt
   ```

5. Copy `.env.example` to `.env` and adjust the PostgreSQL and Redis URLs to
   match services reachable from Windows. Keep `.env` private; it is ignored by
   `.gitignore`.

   ```powershell
   Copy-Item .env.example .env
   ```
6. Apply all PostgreSQL migrations in order. Adjust the host, user, and database
   to match your PostgreSQL installation. The example uses the `tomato` role
   created above and prompts for its password:

   ```powershell
   $psql = "C:\Program Files\PostgreSQL\19\bin\psql.exe"
   & $psql -h localhost -p 5432 -U tomato -d tomato_live -f .\migrations\001_create_orders.sql
   & $psql -h localhost -p 5432 -U tomato -d tomato_live -f .\migrations\002_users_and_order_assignments.sql
   & $psql -h localhost -p 5432 -U tomato -d tomato_live -f .\migrations\003_payment_webhooks.sql
   & $psql -h localhost -p 5432 -U tomato -d tomato_live -f .\migrations\004_automatic_dispatch.sql
   ```
7. Replace the development `JWT_SECRET_KEY` in `.env` with a private value of
   at least 32 characters, and set a private `PAYMENT_WEBHOOK_SECRET` for your
   payment provider before production. `DISPATCH_RADIUS_KM`, `RIDER_CAPACITY`,
   and `DISPATCH_RETRY_SECONDS` have development defaults of 5 km, 3 active
   orders, and 5 seconds.
8. Start the API:

   ```powershell
   python -m uvicorn app.main:app --reload
   ```

9. Visit <http://127.0.0.1:8000/health>. A working API returns
   `{"status":"ok"}`. Interactive API documentation is at
   <http://127.0.0.1:8000/docs>.

## Run the tests

With the virtual environment active, run:

```powershell
python -m pytest -q
```

Latest full run on 2026-12-26: **53 passed, 0 failed, 0 skipped**, with one
Starlette/httpx deprecation warning. The run used a fresh temporary PostgreSQL
database for concurrency coverage and the configured real Redis service; the
temporary database was removed afterward.

Dispatch concurrency tests require `TEST_DATABASE_URL` to point at a dedicated,
disposable PostgreSQL test database. Do not point it at production. Rider
location and mandatory endpoint integration tests use the real Redis service
configured by `REDIS_URL`; they do not substitute in-memory Redis. Existing
fixtures can skip integration tests when a service is unavailable, so check the
final pytest summary before treating a run as complete.

## Environment variables

| Variable | Purpose | Development example |
|---|---|---|
| `APP_NAME` | FastAPI title | `Tomato Live API` |
| `APP_ENV` | Environment name; production validates development secrets | `development` |
| `DEBUG` | FastAPI debug behavior | `false` |
| `DATABASE_URL` | SQLAlchemy PostgreSQL connection URL | `postgresql+psycopg://tomato:tomato@localhost:5432/tomato_live` |
| `REDIS_URL` | Redis rider GEO, presence and tracking connection | `redis://localhost:6379/0` |
| `JWT_SECRET_KEY` | Signs access tokens; at least 32 characters | Development-only placeholder in `.env.example` |
| `JWT_ACCESS_TOKEN_MINUTES` | JWT lifetime | `30` |
| `PAYMENT_WEBHOOK_SECRET` | HMAC-SHA256 webhook verification | Competition test value in `.env.example`; replace for production |
| `SUPPORT_LLM_PROVIDER` | `openai_compatible` or `disabled` | `openai_compatible` |
| `SUPPORT_LLM_BASE_URL` | OpenAI-compatible API base URL | `https://api.openai.com/v1` |
| `SUPPORT_LLM_API_KEY` | Optional provider credential; blank means fallback | blank |
| `SUPPORT_LLM_MODEL` | Provider model name | `gpt-4o-mini` |
| `SUPPORT_LLM_TIMEOUT_SECONDS` | Provider request timeout | `15` |
| `ENABLE_EVAL_ENDPOINTS` | Enables `/api/eval/actors` only when true | `false` |
| `DISPATCH_RADIUS_KM` | Rider search radius | `5` |
| `RIDER_CAPACITY` | Default capacity for new riders | `3` |
| `DISPATCH_RETRY_SECONDS` | Retry delay when no rider is eligible | `5` |
| `TEST_DATABASE_URL` | PostgreSQL URL used only by dispatch concurrency tests | blank; use a separate disposable database |

For production, provide credentials and secrets through the platform's secret
manager or process environment. Do not copy development secret values from
`.env.example` into production.

## Orders

- `POST /api/orders` requires an `Idempotency-Key` header and a JSON body with
  at least one `{ "product_id", "quantity" }` item. `restaurant_id` is
  optional and must identify a restaurant account. Any supplied `customer_id`
  is replaced by the authenticated customer's ID. Repeating the same request
  with the same key returns the original order. Reusing that key with different
  order data returns HTTP 409. Optional `dropoff_lat` and `dropoff_lng` must be
  provided together and are used for tracking distance and ETA estimates.
- `GET /api/orders/{id}` fetches an order.
- `POST /api/orders/{id}/status` accepts only the next state in
  `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`.
- `POST /api/orders/{id}/cancel` can cancel an order in `PLACED`, `ACCEPTED`,
  or `READY`. Cancellation is recorded in `cancelled_at` without adding a sixth
  order status. Pickup and delivery cannot be cancelled, and cancelled orders
  cannot advance.
- Order responses retain `total_amount` and also include the competition
  contract field `total`.

Most endpoint tests use isolated SQLite files. Dispatch concurrency integration
tests use PostgreSQL when `TEST_DATABASE_URL` is set; rider location and
competition endpoint integration tests connect to the real Redis server in
`REDIS_URL`.

## Authentication and roles

- `POST /api/auth/register` creates a `customer`, `restaurant`, or `rider`
  account. Passwords must contain at least 8 characters and are stored as
  Argon2 hashes. Registration does not allow users to grant themselves admin.
- `POST /api/auth/login` accepts an email and password and returns a signed JWT
  access token. Send it on protected endpoints as
  `Authorization: Bearer <access_token>`. Tokens expire after the configured
  `JWT_ACCESS_TOKEN_MINUTES` (30 by default).
- Admin accounts are provisioned by an operator with
  `python -m app.auth.create_admin` after migrations have been applied.
- Customers create, view, and cancel their own orders. Restaurants view their
  assigned orders and move them through `ACCEPTED` and `READY`. Riders view
  ready orders, claim them, and move assigned orders through `PICKED_UP` and
  `DELIVERED`. Admins can access all orders.
- Restaurant and rider operations are available at `GET
  /api/orders/restaurant/mine`, `GET /api/orders/rider/available`, and
  `POST /api/orders/{id}/claim`.

## Payment webhook

`POST /api/payments/webhook` accepts signed `payment.succeeded` events. The
`X-Signature` header accepts the HMAC-SHA256 hex digest of the exact raw
request body and the competition format `t=<unix seconds>,v1=<hex digest>`
over `<timestamp>.<raw body>`. Both use `PAYMENT_WEBHOOK_SECRET` (the
evaluation secret `whsec_aiopen_r2_test` is supported). Orders with priced
items store an integer total in the same units as the event amount. The webhook
checks that total, records each successful event ID once, and marks the order
paid. Order statuses cannot advance until that verification succeeds. Replayed
event IDs return HTTP 409; malformed events return HTTP 422.

## Rider locations

`POST /api/riders/{rider_id}/location` requires a rider access token whose
account ID matches `{rider_id}`. Its JSON body contains `latitude`,
`longitude`, and a timezone-aware ISO 8601 `timestamp`. Redis GEO stores the
latest coordinate; a Redis sorted set stores the server receipt time used for
online detection. A rider is offline once 60 seconds have elapsed without a
new update. Dispatch code can call
`app.dispatch.riders.get_available_riders(redis)` to retrieve fresh locations.

Location integration tests connect to the real Redis server configured by
`REDIS_URL` (default `redis://localhost:6379/0`); no in-memory Redis substitute
is used.

## Automatic dispatch

When an order enters `READY`, the same PostgreSQL transaction creates a durable
dispatch job. Run the worker in a second terminal alongside the API:

```powershell
python -m app.dispatch.worker
```

The worker searches Redis GEO within `DISPATCH_RADIUS_KM` of the restaurant's
saved pickup location, filters riders whose last Redis update is older than 60
seconds, and offers to the nearest rider with capacity. Restaurant pickup
coordinates can be included at registration or changed with
`PUT /api/restaurants/me/location`.

Riders can list offers with `GET /api/riders/{rider_id}/offers` and accept one
with `POST /api/riders/{rider_id}/offers/{offer_id}/accept`. Offers expire
after 30 seconds. PostgreSQL row locks serialize acceptance and expiry. Jobs
without an eligible rider remain pending and are retried by the worker.

## Live tracking (SSE)

`GET /api/orders/{order_id}/track` requires the same order-owner access as the
order read endpoint (a bearer header or `?token=` for browser `EventSource`)
and streams `text/event-stream`. It sends an immediate
`snapshot`, then `update` events when PostgreSQL order state or the assigned
rider's Redis location changes. The stream sends keepalives while idle and
closes after delivery or cancellation. Events include order status, assigned
rider, latest location, online state, and a distance/ETA estimate when the
order has dropoff coordinates and the rider has a recent location. The estimate
uses a development assumption of 20 km/h; the API leaves ETA empty when it
does not have the required coordinates.

## AI order support

`POST /api/support/ask` requires an authenticated user who can view the order.
It retrieves order state and rider assignment from PostgreSQL, rider location
from Redis, and calculates ETA from the saved drop-off coordinates and current
rider location. The configured OpenAI-compatible LLM selects the request intent
and can call only tools bound to that authorized order. The server composes the
customer-facing facts from tool results, so model-generated text cannot invent
status, coordinates, or ETA. Delay classifications are operational signals;
the application does not claim an order is late because no promised delivery
deadline is stored.

Configure the provider in `.env`:

```dotenv
SUPPORT_LLM_PROVIDER=openai_compatible
SUPPORT_LLM_BASE_URL=https://api.openai.com/v1
SUPPORT_LLM_API_KEY=your-private-provider-key
SUPPORT_LLM_MODEL=gpt-4o-mini
SUPPORT_LLM_TIMEOUT_SECONDS=15
```

The same settings work with another OpenAI-compatible endpoint by changing its
base URL and model. Keep the real key in `.env` or your deployment secret store;
do not commit it. If the key is absent, the provider is disabled, or a provider
request fails, the endpoint returns a deterministic response with
`source: "fallback"` and labels the answer as a fallback. Successful model
intent/tool selection returns `source: "llm"`. The response also includes
`delay_reason` and a `tracking` object with only available location and ETA data.

The deterministic fallback uses only the authorized order facts collected from
PostgreSQL and Redis. Missing rider location or drop-off coordinates produce an
unavailable location or ETA; the answer does not fill in missing values. No
promised delivery deadline is stored, so a delay classification does not prove
that an order is late. When enabled, the model receives collected order and
tracking facts for intent selection; approve the provider's data handling before
using it with real customer traffic.

### AI usage log and verification status

- The latest checked local configuration has no `SUPPORT_LLM_API_KEY`, so
  support uses the deterministic fallback.
- Automated tests use real order records and Redis location data for fallback
  behavior. The optional provider tool-call test uses fake HTTP responses to
  verify the integration contract; it is not evidence of a live provider call.
- The local order-to-delivery flow tested “Where is my order?” and “Why is it
  late?” against actual PostgreSQL and Redis data. Both returned
  `source: "fallback"`. No live LLM response is claimed.
- Responses include a `source` field. The application does not persist support
  prompts or answers as an AI conversation log.

## Evaluation actor hook

`POST /api/eval/actors` is disabled by default and returns 404 unless
`ENABLE_EVAL_ENDPOINTS=true` is set before starting the API. It accepts
`riders`, `restaurants`, `customers`, `near: {lat, lng}`, and `rider_capacity`.
Its response has `riders`, `restaurants`, and `customers` arrays. Each actor
contains `id` and `token`; rider entries also contain `capacity`. Rider
locations and restaurant pickup coordinates are seeded at `near` so the
actors can participate in dispatch tests.

## API endpoint reference

| Method | Path | Access |
|---|---|---|
| `GET` | `/health` | Public process check |
| `POST` | `/api/auth/register` | Public; customer, restaurant or rider |
| `POST` | `/api/auth/login` | Public |
| `POST` | `/api/orders` | Customer/admin; requires `Idempotency-Key` |
| `GET` | `/api/orders/{order_id}` | Customer, owning restaurant/rider, or admin |
| `GET` | `/api/orders/{order_id}/track` | Order participant/admin; SSE |
| `POST` | `/api/orders/{order_id}/status` | Owning restaurant/rider for allowed states; admin |
| `POST` | `/api/orders/{order_id}/cancel` | Customer owner or admin |
| `GET` | `/api/orders/restaurant/mine` | Restaurant |
| `GET` | `/api/orders/rider/available` | Rider |
| `POST` | `/api/orders/{order_id}/claim` | Rider |
| `PUT` | `/api/restaurants/me/location` | Restaurant |
| `POST` | `/api/riders/{rider_id}/location` | That rider |
| `GET` | `/api/riders/{rider_id}/offers` | That rider; returns `{"offers":[{"offer_id":"…","order_id":"…"}]}` |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/accept` | That rider |
| `POST` | `/api/payments/webhook` | Payment provider; valid `X-Signature` required |
| `POST` | `/api/support/ask` | Authenticated order participant/admin |
| `POST` | `/api/eval/actors` | Only when `ENABLE_EVAL_ENDPOINTS=true` |

Swagger UI is at `/docs`; the schema is at `/openapi.json`.

## Deployment commands

Deployment has not been performed. Provision PostgreSQL and Redis with network
access from both processes, set private production values for `DATABASE_URL`,
`REDIS_URL`, `JWT_SECRET_KEY`, and `PAYMENT_WEBHOOK_SECRET`, then apply
migrations 001 through 004 once as a release step. Do not use `--reload` in
production. Supervise the API and worker as separate processes.

On a Linux host, after provisioning the virtual environment and supplying these
environment variables through a secret manager or protected process environment,
start the API in one shell:

```bash
cd /opt/tomato-live
. .venv/bin/activate
export APP_ENV=production
export DEBUG=false
export ENABLE_EVAL_ENDPOINTS=false
export SUPPORT_LLM_PROVIDER=disabled
export DATABASE_URL='postgresql+psycopg://<db-user>:<private-password>@<postgres-host>:5432/<database>'
export REDIS_URL='redis://<redis-host>:6379/0'
export JWT_SECRET_KEY='<private-random-value-at-least-32-characters>'
export PAYMENT_WEBHOOK_SECRET='<private-webhook-secret>'
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Start the independent worker in a second shell with the same database and Redis
settings:

```bash
cd /opt/tomato-live
. .venv/bin/activate
export APP_ENV=production
export DATABASE_URL='postgresql+psycopg://<db-user>:<private-password>@<postgres-host>:5432/<database>'
export REDIS_URL='redis://<redis-host>:6379/0'
python -m app.dispatch.worker
```

Enable `ENABLE_EVAL_ENDPOINTS=true` only in the competition evaluator
environment. Put the API behind an HTTPS reverse proxy and configure automatic
restart for both processes. Docker launch commands are unavailable because this
workspace contains no Dockerfile or Compose file.

## Load simulator assessment

No 200-order/100-rider simulator exists in this repository. It could be added
safely as an opt-in tool that requires a dedicated disposable PostgreSQL
database and dedicated Redis instance/database, creates uniquely identified
actors, and cleans up only those actors. The current Redis GEO keys are global
and the worker consumes every due job in its configured database, so using the
shared development or production resources could affect other orders or riders.
No simulator was added or run in this audit.

## Project layout

```text
app/
  core/       Settings, PostgreSQL, Redis, and error handling
  auth/       Registration, login, JWT security, and admin provisioning
  models/     SQLAlchemy order, user, and payment models
  orders/     Order API, schemas, and lifecycle rules
  payments/   Signed payment webhook
  riders/     Redis GEO location and rider-presence services
  restaurants/Restaurant pickup location profile
  dispatch/   Durable dispatch queue, worker, and rider offer service
  support/    Database-grounded order support
  eval_actors/Feature-flagged competition actor provisioning
  main.py     FastAPI app and health route
tests/        API, PostgreSQL concurrency and Redis integration tests
migrations/   PostgreSQL schema SQL
README.md     Setup, endpoint and deployment guide
ARCHITECTURE.md System and data-flow notes
```
## Deployment

The Tomato Live API is deployed on Railway.

- API: https://tomatolive-production-fc3e5707.up.railway.app
- Swagger Documentation: https://tomatolive-production-fc3e5707.up.railway.app/docs
- Health Check: https://tomatolive-production-fc3e5707.up.railway.app/health

Services:
- FastAPI API
- PostgreSQL
- Redis
- Background Dispatch Worker

Production environment variables and secrets are configured in Railway.

### Deployment Services
- FastAPI backend
- PostgreSQL database
- Redis
- Background dispatch worker

Environment variables and secrets are configured in Railway and are not included in this repository.

## Known Limitations

- The 200-orders and 100-riders load simulation is not implemented.
- Live LLM-based AI responses require an LLM API configuration. The application includes a data-grounded fallback.
