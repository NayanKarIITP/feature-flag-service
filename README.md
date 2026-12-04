# Feature Flag Service

[![CI](https://github.com/NayanKarIITP/feature-flag-service/actions/workflows/ci.yml/badge.svg)](https://github.com/NayanKarIITP/feature-flag-service/actions/workflows/ci.yml)

A self-hosted feature flag service in the spirit of LaunchDarkly and Unleash, built with **Python
(FastAPI + asyncpg)**, **PostgreSQL**, **Redis**, and **nginx**. Flip a flag in the dashboard and every
connected app has the change in about 40 ms. If every server goes down, apps keep evaluating flags
from their last known config.

**Try it in two minutes:** `docker compose up --build -d`, then open the demo store at
http://localhost:8090 and the dashboard at http://localhost:8080/ui/. Flip a flag in one window and watch
the other change.

![Demo storefront: a coffee shop whose banner, checkout, payment button and recommendations are each controlled by a flag, with a panel showing every flag's value and the rule that produced it](docs/images/storefront.png)

| Admin dashboard | Playground: "what does this user get, and why?" |
| --- | --- |
| ![Flags list with switches, per-environment status, and an editor showing a 20% rollout, a targeted user and a rule](docs/images/admin-ui.png) | ![Playground evaluating every flag for a Pune pro-plan user, with the matching rule for each](docs/images/playground.png) |

## Highlights

Measured on a laptop running Docker Desktop, with k6 on the same machine. Method and every run are in [RESULTS.md](RESULTS.md).

| | |
| --- | --- |
| Flag change reaching every connected SDK, across 3 instances | **~40 ms median** (10 runs, max 48.7 ms) |
| `POST /evaluate` under k6, ramping to 50 users | **390-555 req/s** over 4 runs, **0 errors** |
| One API instance killed | 320/320 requests OK through nginx, max 57 ms |
| Redis stopped | Every request still served from Postgres, p50 60 ms |
| All API instances stopped | SDK keeps answering from its last config; back in sync 1.0 s after recovery |
| Tests | 49 (unit + integration against real Postgres/Redis) in CI, plus an end-to-end job on the full stack and demo |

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
- **Admin dashboard** at `/ui`: toggle flags, edit rollouts, targets and rules, see each flag's state across environments, create flags, projects, environments and SDK keys, browse the audit log, and find stale flags. It updates live when someone else makes a change.
- **Playground**: enter any user key and attributes and see what every flag returns and which rule decided it (`POST /projects/{p}/environments/{e}/evaluate`, admin only).
- **Demo storefront** (`demo/`): a small coffee shop built on the SDK, seeded automatically, with presets for different shoppers and a live view of the SDK's connection state. Useful for showing the system, and as a reference integration.
- **Audit log**: before/after state of every change, written in the same transaction as the change.
- **Stale flag cleanup**: `GET /projects/{key}/flags/stale?days=30` finds flags nobody has touched, and says which are safe to hard-code and delete.
- **Observability**: Prometheus metrics (latency by route, evaluations by reason, SSE clients, Redis fallbacks, Pub/Sub state, rate-limit rejections), JSON logs tagged with instance and request ID, and an `X-Request-ID` on every response.
- **Hardening**: a per-SDK-key rate limit (429 + `Retry-After`), a 512 KiB request body limit, fail-fast Redis timeouts with a circuit breaker, and automatic Redis cache invalidation on reconnect.

## Quick start

Requires Docker (Docker Desktop on Windows/macOS). One command boots Postgres, Redis, three API
instances, nginx, Prometheus and the demo store, and seeds the demo project:

```bash
docker compose up --build -d
```

> **Port already in use?** Copy `.env.example` to `.env` and change the port there, e.g.
> `POSTGRES_HOST_PORT=55432` if PostgreSQL is already installed locally. Compose reads `.env` automatically.

Then open:

| URL | What |
| --- | --- |
| http://localhost:8090 | **Demo store.** Switch shoppers, then change flags in the dashboard and watch the page update |
| http://localhost:8080/ui/ | Admin dashboard. Sign in with the dev key `ff_adm_dev_bootstrap_key_change_me` (there's a button for it on localhost), then pick the **Brewline Coffee (demo)** project |
| http://localhost:8080/docs | Interactive API docs |
| http://localhost:8080/health | Shows which of the 3 instances answered; refresh to see round-robin |
| http://localhost:9090 | Prometheus, e.g. query `sum by (instance) (rate(ff_http_requests_total[1m]))` |

### A 2-minute tour

1. In the dashboard, choose project **demo-shop** and environment **prod**.
2. Turn on **dark-theme**. The store goes dark within a second.
3. In the store, pick **Asha (Pune, pro)**: she gets the one-page checkout from the `pune-pilot` rule,
   free shipping from `pro-members`, and the one-tap button from `paid-plans`. The side panel says why.
4. Open **Playground** in the dashboard and try any user and attributes.
5. Run `docker compose stop api-1 api-2 api-3`. The store says the service is unreachable but keeps
   working from its last config. `docker compose start api-1 api-2 api-3` and it's live again.
6. **Audit log** shows every change you made, with before/after.

To stop everything: `docker compose down` (add `-v` to also delete the data).

Seed a separate sample flag and measure live propagation (this prints an SDK key):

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

`client.status()` reports the connection state (`streaming`, `polling` or `offline`) and config version,
and `client.explain_all(user_key, attributes)` returns every flag's value with the reason, which is what
the demo store's side panel shows. The store in [demo/app.py](demo/app.py) is a complete example; to run it
outside Docker:

```bash
pip install -e ./sdk fastapi uvicorn httpx
uvicorn demo.app:app --port 8091    # seeds demo-shop with the dev admin key and gets its own SDK key
# or point it at an existing key: FLAG_SDK_KEY=ff_sdk_... uvicorn demo.app:app --port 8091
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
stack is running, restart the APIs and the demo afterwards (`docker compose restart api-1 api-2 api-3 demo`)
to re-register the key and reseed. Set `TEST_DATABASE_URL` / `TEST_REDIS_URL` if your services aren't on the default ports.

[CI](.github/workflows/ci.yml) runs the full suite against Postgres and Redis service containers. It
then boots the whole 3-instance stack, checks load balancing and propagation time, checks the demo
store seeded itself and is streaming, stops an instance, and confirms requests keep succeeding.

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
| `REDIS_URL` | `redis://localhost:6379/0` | `disabled` runs a single instance without Redis |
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
demo/               demo store (FastAPI + SDK), its seed script, and static page
docs/               architecture page, screenshots
```

## Deploying

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/NayanKarIITP/feature-flag-service)

[render.yaml](render.yaml) is a Render Blueprint that creates the flag API, the demo store and Postgres on
the free plan. The API gets a random `BOOTSTRAP_ADMIN_KEY` (find it under the API
service's **Environment** tab) and the demo store seeds itself with it. On the free plan:

- services sleep after 15 minutes without traffic, so the first visit takes about a minute;
- the free Postgres database expires after 30 days. For a long-lived deployment, set `DATABASE_URL` to
  another Postgres (for example a free Neon database);
- it runs one API instance without Redis (`REDIS_URL=disabled`), since Render allows one free Key Value
  per account. The 3-instance + nginx + Redis setup is what `docker compose` runs locally.

Any host that runs Docker Compose can run the full stack as-is. If you put your own proxy in front,
disable response buffering on `/sdk/stream` so SSE events aren't held back.

## License

Copyright (c) 2026 Nayan Kar. **All rights reserved.** This code is public so it can be reviewed, for
example by recruiters and interviewers. You may view it and run it locally to evaluate it, but you may
not copy, modify, reuse, or submit any part of it as your own work without written permission. See
[LICENSE](LICENSE).
