# Feature Flag Service

[![CI](https://github.com/Nayan-NYX/feature-flag-service/actions/workflows/ci.yml/badge.svg)](https://github.com/Nayan-NYX/feature-flag-service/actions/workflows/ci.yml)

A self-hosted feature flag service in the spirit of LaunchDarkly and Unleash, built with **Python
(FastAPI + asyncpg)**, **PostgreSQL**, **Redis**, and **nginx**. Flip a flag in the dashboard and every
connected app has the change in about 40 ms. If every server goes down, apps keep evaluating flags
from their last known config.

![Admin dashboard: flags with on/off switches, and an editor with a 25% rollout and targeted users](docs/images/admin-ui.png)

## Highlights

Measured on a laptop running Docker Desktop, with k6 on the same machine. Method and every run are in [RESULTS.md](RESULTS.md).

| | |
| --- | --- |
| Flag change reaching every connected SDK, across 3 instances | **~40 ms median** (10 runs, max 48.7 ms) |
| `POST /evaluate` under k6, ramping to 50 users | **390-555 req/s** over 4 runs, **0 errors** |
| One API instance killed | 320/320 requests OK through nginx, max 57 ms |
| Redis stopped | Every request still served from Postgres, p50 60 ms |
| All API instances stopped | SDK keeps answering from its last config; back in sync 1.0 s after recovery |
| Tests | 47 (unit + integration against real Postgres/Redis) in CI, plus an end-to-end job on the full stack |

**Bugs found by breaking the live stack on purpose** (all fixed, with before/after numbers in [RESULTS.md](RESULTS.md)):

- A 60-second stall when an instance died: nginx kept routing to the stopped container's old IP.
- 8-12 s requests while Redis was down: no socket timeouts, so every request waited on Redis first.
- Stale flag values after Redis restarted: Redis restored an old snapshot that nothing invalidated.

## Architecture

```mermaid
flowchart LR
    Admin["Admin UI / CI"] -->|"REST (admin key)"| Nginx["nginx :8080<br/>round-robin, runtime DNS"]
    SDKApp["Your app + Python SDK"] -->|"SSE /sdk/stream<br/>poll /sdk/config"| Nginx
    Thin["Thin client"] -->|"POST /evaluate"| Nginx

    Nginx --> API1["api-1"]
    Nginx --> API2["api-2"]
    Nginx --> API3["api-3"]

    API1 & API2 & API3 <-->|"source of truth, audit log"| PG[("PostgreSQL 16")]
    API1 & API2 & API3 <-->|"config cache + Pub/Sub"| Redis[("Redis 7")]
    Prom["Prometheus :9090"] -.->|"scrapes /metrics"| API1 & API2 & API3
```

**A flag change, start to finish:**

1. The admin's `PUT` lands on any instance through nginx.
2. In one Postgres transaction, the rules are saved, the environment's `version` goes up, and an audit row is written.
3. That instance refreshes the Redis cache, publishes `{environment_id, version}` on `flag_updates:<env>`, and pushes to its own SSE clients.
4. The other instances receive the message, reload that environment from Postgres, and push to their SSE clients.
5. SDKs swap in the new config and evaluate locally, with no network call per flag check.

There's a fuller illustrated walkthrough in [docs/architecture.html](docs/architecture.html) (download and open it in a browser), and
the trade-offs behind each choice are in [DESIGN.md](DESIGN.md).

## Features

- **Projects and environments**: separate `dev` / `staging` / `prod` state per flag, read-only `ff_sdk_` keys per environment, and `ff_adm_` admin keys. Only SHA-256 hashes of keys are stored.
- **Flag types**: `boolean`, `string`, `number`, `json`. Evaluation order: off → individual user targets → ordered attribute rules (`equals`, `in`, `not_in`, `contains`, `starts_with`, `gt`, `lt`) → default rule.
- **Sticky percentage rollouts**: `SHA-1(flagKey:userKey) mod 100,000`. The same user gets the same answer on every instance and after restarts, and raising 10% → 20% keeps everyone who was already in.
- **Real-time updates**: SSE with `Last-Event-ID` resume, and a polling fallback that returns `304 Not Modified` when nothing changed.
- **Python SDK**: local evaluation with the same evaluator code as the server, reconnect with jittered backoff (max 5 s), and code defaults if it never connected.
- **Admin dashboard** at `/ui`: toggle flags, edit rollouts, targets and rules, create flags, projects, environments and SDK keys, browse the audit log, and find stale flags. It updates live when someone else makes a change.
- **Audit log**: before/after state of every change, written in the same transaction as the change.
- **Stale flag cleanup**: `GET /projects/{key}/flags/stale?days=30` finds flags nobody has touched, and says which are safe to hard-code and delete.
- **Observability**: Prometheus metrics (latency by route, evaluations by reason, SSE clients, Redis fallbacks, Pub/Sub state, rate-limit rejections), JSON logs tagged with instance and request ID, and an `X-Request-ID` on every response.
- **Hardening**: a per-SDK-key rate limit (429 + `Retry-After`), a 512 KiB request body limit, fail-fast Redis timeouts with a circuit breaker, and automatic Redis cache invalidation on reconnect.

## Quick start

Requires Docker.

```bash
docker compose up --build -d
```

> If PostgreSQL is already installed on your machine and using port 5432, publish the container on
> another port: `POSTGRES_HOST_PORT=55432 docker compose up --build -d` (PowerShell:
> `$env:POSTGRES_HOST_PORT="55432"` first).

Then open:

| URL | What |
| --- | --- |
| http://localhost:8080/ui/ | Admin dashboard. Sign in with the dev key `ff_adm_dev_bootstrap_key_change_me` (there's a button for it on localhost) |
| http://localhost:8080/docs | Interactive API docs |
| http://localhost:8080/health | Shows which of the 3 instances answered; refresh to see round-robin |
| http://localhost:9090 | Prometheus, e.g. query `sum by (instance) (rate(ff_http_requests_total[1m]))` |

Seed a sample flag and measure live propagation (this prints an SDK key):

```bash
pip install httpx
python load/seed_and_benchmark.py --base-url http://localhost:8080
```

## Using the SDK

```python
from feature_flags import FeatureFlagClient

client = FeatureFlagClient(base_url="http://localhost:8080", sdk_key="ff_sdk_...")
await client.start()   # downloads config, then stays current over SSE

if client.bool_variation("new-checkout-page", user_key="user-42",
                         attributes={"city": "Pune", "plan": "pro"}, default=False):
    ...

await client.close()
```

There's a runnable example in [demo/app.py](demo/app.py):

```bash
FLAG_SERVER_URL=http://localhost:8080 FLAG_SDK_KEY=ff_sdk_... uvicorn demo.app:app --port 8090
# http://localhost:8090/checkout?user_id=user-42&city=Pune
```

Clients without the SDK can call the server instead:

```bash
curl -X POST http://localhost:8080/evaluate \
  -H "Authorization: Bearer ff_sdk_..." -H "Content-Type: application/json" \
  -d '{"key": "user-42", "attributes": {"city": "Pune"}}'
```

## Running the tests

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ./sdk -e ".[dev]"

pytest tests/unit -v                                 # no services needed

docker compose up -d postgres redis
pytest -v                                            # unit + integration
```

Integration tests **truncate the database and flush Redis**, including the dev admin key. If the full
stack is running, restart the APIs (`docker compose restart api-1 api-2 api-3`) to re-register the key,
then reseed. Set `TEST_DATABASE_URL` / `TEST_REDIS_URL` if your services aren't on the default ports.

[CI](.github/workflows/ci.yml) runs the full suite against Postgres and Redis service containers. It
then boots the whole 3-instance stack, checks load balancing and propagation time, stops an
instance, and confirms requests keep succeeding.

## Load and failure testing

```bash
# k6 via Docker (on Docker Desktop use host.docker.internal; on Linux, --network host)
docker run --rm -i -e BASE_URL=http://host.docker.internal:8080 -e SDK_KEY=ff_sdk_... \
  grafana/k6 run - < load/evaluate_load.js

docker compose stop api-2                  # one instance down
docker compose restart redis               # Redis restart
docker compose stop api-1 api-2 api-3      # everything down; the SDK keeps working
```

[RESULTS.md](RESULTS.md) has every measured number and what each drill showed.

## Configuration

Environment variables (see [app/config.py](app/config.py)):

| Variable | Default | |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://flags:...@localhost:5432/flags` | |
| `REDIS_URL` | `redis://localhost:6379/0` | |
| `BOOTSTRAP_ADMIN_KEY` | unset | Registered on startup. **Use a strong random value outside local dev** |
| `INSTANCE_ID` | `api-local` | Shown in `/health` and logs |
| `CACHE_TTL_SECONDS` | `300` | Redis config cache TTL |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | `0.5` | How quickly to give up on Redis and use Postgres |
| `SDK_RATE_LIMIT_PER_SECOND` / `SDK_RATE_LIMIT_BURST` | `500` / `1000` | Per SDK key, per instance; `0` disables |
| `MAX_REQUEST_BODY_BYTES` | `524288` | |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `json` | `text` for human-readable logs |

## Project layout

```
app/                FastAPI service
  routes/           projects, environments, keys, flags, sdk config + stream, evaluate, audit, metrics
  store.py          config loading: memory cache -> Redis -> Postgres, with circuit breaker
  pubsub.py         Redis Pub/Sub fan-out, reconnect, catch-up, cache invalidation
  limits.py         rate limiter and body size limit
  observability.py  metrics, JSON logging, request IDs
  ui/index.html     admin dashboard (no build step, no dependencies)
sdk/feature_flags/  Python SDK and the shared evaluator
migrations/         SQL migrations, applied at startup under an advisory lock
nginx/ prometheus/  load balancer and metrics config
load/               seed + propagation benchmark, k6 script
demo/               example app using the SDK
docs/               architecture page, screenshots
```

## Deploying

Any host that runs Docker Compose can run the full stack as-is. For a platform like Render, Railway, or
Fly.io, run the API container (port 8000) with managed Postgres and Redis, and set `DATABASE_URL`,
`REDIS_URL`, and a strong `BOOTSTRAP_ADMIN_KEY`. If you put your own proxy in front, disable response
buffering on `/sdk/stream` so SSE events aren't held back.
