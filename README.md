# Feature Flag Service

Self-hosted feature flag service inspired by LaunchDarkly and Unleash, built with **Python (FastAPI + `asyncpg`)**, **PostgreSQL**, **Redis (Cache + Pub/Sub)**, **nginx**, and **k6**.

## Architecture

```mermaid
flowchart LR
    Admin["Admin / CI Client"] -->|"REST CRUD (Admin Key)"| Nginx["nginx Load Balancer (:8080)"]
    SDKApp["Backend App + Python SDK"] -->|"GET /sdk/config & SSE /sdk/stream"| Nginx
    ThinClient["Non-SDK Client"] -->|"POST /evaluate"| Nginx

    Nginx --> API1["api-1 (FastAPI + local cache)"]
    Nginx --> API2["api-2 (FastAPI + local cache)"]
    Nginx --> API3["api-3 (FastAPI + local cache)"]

    API1 <-->|"Source of Truth + Audit Logs"| PG["PostgreSQL 16"]
    API2 <-->|"Source of Truth + Audit Logs"| PG
    API3 <-->|"Source of Truth + Audit Logs"| PG

    API1 <-->|"Config Cache + Pub/Sub"| Redis["Redis 7"]
    API2 <-->|"Config Cache + Pub/Sub"| Redis
    API3 <-->|"Config Cache + Pub/Sub"| Redis
```

## Features
- **Projects & Environments:** Isolated `dev`, `staging`, `prod` environments per project, each with its own read-only `ff_sdk_` key and separate `ff_adm_` admin keys (stored as SHA-256 hashes).
- **Boolean & Multivariate Flags:** `boolean`, `string`, `number`, and `json` variations with strict evaluation order (`OFF` → individual targets → ordered attribute rules → default rule).
- **Sticky Percentage Rollouts:** Deterministic `SHA-1(flagKey:userKey) mod 100000` bucketing across 100,000 buckets.
- **Versioned Config & Conditional Fetch:** Monotonic per-environment `version` with `ETag` / `?version=` returning `304 Not Modified`.
- **Real-Time Propagation:** Flag mutations commit to PostgreSQL, refresh Redis cache, and publish over Redis Pub/Sub so all 3 instances push SSE updates (`GET /sdk/stream`) in under a second.
- **Audit Log:** Transactional before/after history of environment, key, and flag changes (`GET /projects/{project_key}/audit-logs`).
- **Python SDK & Demo App:** Standalone `feature-flags-sdk` ([sdk/](file:///c:/Users/nkar9/feature-flag-service/sdk/)) with local evaluation, SSE reconnect + jittered backoff, polling fallback, and offline defaults, showcased in [demo/app.py](file:///c:/Users/nkar9/feature-flag-service/demo/app.py).

## Quick Start (3 API Instances + nginx + Postgres + Redis)

```bash
docker compose up --build
```

The load-balanced API is available at `http://localhost:8080` with bootstrap admin key `ff_adm_dev_bootstrap_key_change_me`.

Check which instance handled your request:
```bash
curl http://localhost:8080/health
```

## Running Tests

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e ./sdk -e ".[dev]"

# Unit tests (evaluation engine, stickiness, auth, schemas, cache fallback, Pub/Sub, SDK)
pytest tests/unit -v

# Integration tests (requires PostgreSQL + Redis running)
docker compose up -d postgres redis
pytest tests/integration -v
```

## Running the Demo App

```bash
set FLAG_SERVER_URL=http://localhost:8080
set FLAG_SDK_KEY=<your_ff_sdk_key>
uvicorn demo.app:app --port 9000
```

Then visit `http://localhost:9000/checkout?user_id=user-42&city=Pune&plan=pro`.

## Deployment Notes
To deploy to a public URL (e.g., Render, Railway, Fly.io, or a VM with Docker Compose):
1. Set `DATABASE_URL`, `REDIS_URL`, and a strong `BOOTSTRAP_ADMIN_KEY` in your platform's environment config.
2. Expose port `8000` (single container) or port `80` via `nginx` for multi-instance SSE without proxy buffering (`proxy_buffering off`).
3. See [DESIGN.md](file:///c:/Users/nkar9/feature-flag-service/DESIGN.md) for trade-offs and [RESULTS.md](file:///c:/Users/nkar9/feature-flag-service/RESULTS.md) for k6 load-testing instructions.
