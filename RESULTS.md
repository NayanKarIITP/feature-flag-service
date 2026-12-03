# Load & Failure Test Results

All numbers below were measured on **2026-12-03** against the live Docker Compose stack
(`postgres`, `redis`, `api-1`, `api-2`, `api-3`, `nginx` on `:8080`). Nothing here is estimated.

**Environment:** Windows 11 laptop, Docker Desktop (8 CPUs, ~9.7 GiB allotted to the Docker VM).
k6 ran in a container on the same machine (`grafana/k6`, targeting `http://host.docker.internal:8080`),
so the load generator competed with the stack for CPU. Treat absolute numbers as a single-laptop
baseline, not production capacity.

## Summary

| Test | Metric | Measured Result |
| --- | --- | --- |
| `POST /evaluate` (k6, ramp to 50 VUs, 50 s) | `http_req_duration` p50 | **39.15 ms** |
| `POST /evaluate` (k6, ramp to 50 VUs, 50 s) | `http_req_duration` p95 | **118.54 ms** |
| `POST /evaluate` (k6, ramp to 50 VUs, 50 s) | `http_req_duration` p99 | **190.60 ms** |
| `POST /evaluate` (k6, ramp to 50 VUs, 50 s) | Throughput (`http_reqs`/s) | **554.72 req/s** (27,736 requests) |
| `POST /evaluate` (k6, ramp to 50 VUs, 50 s) | Error rate (`http_req_failed` / failed checks) | **0.00%** (0 of 27,736) |
| Flag flip -> SSE delivery through nginx (`seed_and_benchmark.py`, 10 runs) | End-to-end propagation | **median 40.01 ms** (min 35.63, max 48.72) - target < 1000 ms ✅ |

The summary row is k6 run 2 (first run on the final build). All runs are listed below, because
run-to-run variance on one laptop is significant.

## `POST /evaluate` load test (k6)

Script: [`load/evaluate_load.js`](load/evaluate_load.js) - stages 10 s -> 20 VUs, 30 s -> 50 VUs,
10 s -> 0. Each request evaluates the seeded `new-checkout-page` flag for a varying user/attribute set.

```bash
docker run --rm -i -e BASE_URL=http://host.docker.internal:8080 -e SDK_KEY=<SDK_KEY> \
  grafana/k6 run --summary-trend-stats="avg,min,med,p(90),p(95),p(99),max" - < load/evaluate_load.js
```

| Run | Build | Requests | Throughput | p50 | p90 | p95 | p99 | max | Errors |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | before failure-drill fixes | 19,508 | 390.15 req/s | 45.79 ms | 150.32 ms | 227.47 ms | 380.35 ms | 634.14 ms | 0.00% |
| 2 | final | 27,736 | 554.72 req/s | 39.15 ms | 98.47 ms | 118.54 ms | 190.60 ms | 379.13 ms | 0.00% |
| 3 | final | 25,526 | 510.50 req/s | 46.41 ms | 96.81 ms | 110.96 ms | 141.95 ms | 203.45 ms | 0.00% |

The fixes between run 1 and runs 2-3 only change behaviour when Redis or an instance is unavailable;
the healthy-path `/evaluate` code did not change. The gap between run 1 and runs 2-3 is most likely
warm-up and laptop noise, not an optimization.

## SSE propagation (flag flip -> SDK stream event)

Script: [`load/seed_and_benchmark.py`](load/seed_and_benchmark.py). It opens `/sdk/stream` through nginx,
flips the flag via the admin API (also through nginx, so the writer and the SSE holder are frequently
different instances and the update crosses Redis Pub/Sub), and times until the new config arrives.

| Build | Runs (ms) | Median | Min | Max |
| --- | --- | --- | --- | --- |
| before fixes | 55.37, 45.97, 45.41, 44.25, 41.56, 36.90, 43.50, 47.08, 46.51, 34.80 | 44.83 ms | 34.80 ms | 55.37 ms |
| final | 48.72, 45.32, 40.37, 39.65, 39.53, 35.63, 36.98, 40.41, 46.78, 39.54 | 40.01 ms | 35.63 ms | 48.72 ms |

All 20 runs were well under the 1000 ms target.

## Load balancing

9 sequential `GET /health` calls through nginx returned `instance_id` `api-1` x3, `api-2` x3, `api-3` x3
(round-robin). Each reported `"postgres":"ok","redis":"ok"`.

## Failure drills

### 1. Kill one API instance (`docker compose stop api-2`)

**Initial run - problem found.** All 30 `/evaluate` + 30 `/sdk/config` requests returned 200, but
**one `/evaluate` took 60.08 s**. nginx had resolved `api-2` to a fixed IP at startup and kept
sending traffic to the stopped container. The connect hung until nginx's default 60 s
`proxy_connect_timeout`, and only then did nginx retry another upstream (nginx log:
`upstream timed out (110: Operation timed out) while connecting to upstream`).
While `api-2` was down, `nginx -s reload` also failed with
`host not found in upstream "api-2:8000"`, so nginx could not have been restarted either.

**Fix** ([`nginx/nginx.conf`](nginx/nginx.conf)): resolve upstreams at runtime through Docker DNS
(`resolver 127.0.0.11 valid=5s` + `zone` + `server api-N:8000 resolve`, nginx 1.27.5), plus
`proxy_connect_timeout 1s` as a backstop.

**Re-run after fix:**

| Scenario | `/evaluate` | `/sdk/config` |
| --- | --- | --- |
| api-2 already stopped, config reloaded | 60/60 x 200, max 17.9 ms | 60/60 x 200, max 33.6 ms |
| api-2 freshly stopped (stale-IP window) | 100/100 x 200, max 57.4 ms | 100/100 x 200, max 37.7 ms |

`/health` was served only by `api-1`/`api-3` while `api-2` was stopped. After
`docker compose start api-2`, `api-2` rejoined the rotation (3/3/3).

### 2. Redis restart / outage

Drill script: an SDK-key SSE listener on each of the 3 instances, plus a continuous `/evaluate`
loop (~20 ms between requests), while Redis is restarted and then stopped and started.

**Initial run - two problems found.**

1. **Slow degradation.** With Redis stopped, every request still succeeded from Postgres, and
   `/health` correctly reported `"redis":"degraded"`. But the Redis client had no socket timeouts,
   so each request waited for Redis connect attempts before falling back:
   `/evaluate` and `/sdk/config` took **7.8-11.6 s**, a flag `PUT` took 9.6 s, and `/health` 3.9 s.
2. **Stale flags after recovery.** Redis restores its on-shutdown RDB snapshot, and on reconnect the
   instances only refreshed environments that had active SSE subscribers. A flag changed during the
   outage (`true` -> `false`) was evaluated as **`true` (pre-outage value) on all 6 requests
   after Redis came back**, with the stale `env_config:*` key still holding 190 s of its 300 s TTL.

**Fixes** ([`app/main.py`](app/main.py), [`app/store.py`](app/store.py), [`app/pubsub.py`](app/pubsub.py)):
- 0.5 s Redis `socket_connect_timeout` / `socket_timeout`.
- A 2 s read-path circuit breaker after Redis errors.
- The Redis read cache is bypassed whenever Pub/Sub is not subscribed.
- On every (re)subscribe, all `env_config:*` keys are invalidated before the caches are re-enabled and
  catch-up runs.

**Re-run after fixes** (final build):

| Phase | Observation |
| --- | --- |
| `docker compose restart redis` | 92/92 `/evaluate` x 200; p50 58.2 ms; one spike, max 1,522.9 ms, during the restart |
| Flip after restart | All 3 SSE listeners (one per instance) received the new version -> Pub/Sub reconnected |
| `docker compose stop redis` | 79/79 `/evaluate` x 200 while Redis was down; p50 60.0 ms, max 68.9 ms (was 7.8-11.6 s) |
| Flag flip while Redis is down | `PUT` succeeded (200). Only the writer instance's SSE listener got it immediately; the other two could not (no Pub/Sub) |
| `docker compose start redis` | Both remaining listeners caught up to the outage-time version ~1.40 s after the start command was issued; 6/6 round-robin `/sdk/config` reads returned the new version |
| Stale-cache check (no SSE subscribers) | `/evaluate` returned the correct post-outage value on every request at 1 s, 2 s, ... 8 s after Redis start (6/6 each) |
| Whole drill | 272/272 `/evaluate` x 200; API containers: `RestartCount=0` and unchanged `StartedAt` - no crashes |

### 3. All API instances down - SDK keeps evaluating (`demo/app.py`)

`demo/app.py` was run on `:8090` with `FLAG_SERVER_URL=http://localhost:8080` and an SDK key.

| Step | Observation |
| --- | --- |
| Live updates | Flips `on`->`off`->`on` were reflected in `GET /checkout` within 0.5 s (config versions 10 -> 11 -> 12); targeted user `beta-1` got `true` while the default was `off` |
| `docker compose stop api-1 api-2 api-3` | nginx returned `502` for `/sdk/config` |
| During outage (~20 s, 10 requests) | Every `GET /checkout` returned 200 from the SDK's last known config (`config_version: 12`, `new_checkout_page: true`) for both `user-1` and `beta-1` |
| SDK logs | `SSE disconnected (502 Bad Gateway) ... falling back to polling`, repeated poll failures; no crash |
| `docker compose start api-1 api-2 api-3` | API healthy ~11 s after start. A flip to `off` made as soon as it was healthy was picked up by the demo (`config_version: 13`, `new_checkout_page: false`) **22 s after the flip** |

The 22 s recovery delay is SDK reconnect backoff: retries double up to `max_backoff=30.0`
([`sdk/feature_flags/client.py`](sdk/feature_flags/client.py)), and after a ~40 s API outage the backoff
had grown large. Lowering `max_backoff` would shorten worst-case recovery at the cost of more retry
traffic during long outages.

## v0.2.0 re-checks (observability, hardening, admin UI)

Measured on 2026-12-03 after adding the observability middleware, per-key rate limiting, body size
limit, and the SDK backoff change. Same laptop and method as above.

| Check | Result |
| --- | --- |
| k6 `POST /evaluate` (same script) | 19,833 requests, **396.68 req/s**, p50 54.66 ms, p95 161.32 ms, p99 206.75 ms, max 338.82 ms, **0.00% errors** |
| Rate limiter under that load | `ff_rate_limited_total` = **0** (500 req/s per key per instance) |
| All API instances down ~44 s, SDK recovery | Demo `/checkout` answered from last known config (v35) throughout; picked up a flip made after recovery **1.0 s later** (was 22 s with the old 30 s max backoff) |
| Prometheus | Scraping `api-1`, `api-2`, `api-3`; 30 evaluations through nginx were counted 10 / 10 / 10 |
| Oversized body (600 KB) | `413`, rejected before parsing |

This throughput run is below the earlier 510-555 req/s runs, and inside the 390-555 req/s
spread already seen on this machine. Single runs on a shared laptop can't separate the new per-request
middleware cost from noise; a dedicated benchmark host would be needed to quantify it.

## Test suite

`pytest -v`: **47 passed** (35 unit + 12 integration) against the live Postgres/Redis containers.
That is the original 29 unit + 8 integration tests, plus tests for the Redis circuit breaker and
stale-cache invalidation, rate limiting, body limits, metrics, logging, stale flags, and the admin UI route.

Fixes made to get the original suite green:
- `test_health_endpoint` compared `/health` to exactly `{"status": "ok"}`, but the endpoint has also
  returned `postgres`/`redis`/`instance_id` since M4.
- The SSE integration test streamed through httpx's `ASGITransport`, which buffers the full response
  body, so an endless SSE stream could never be consumed and the test always timed out. It now
  drives the ASGI app directly.

## How to Reproduce

```bash
# If a native PostgreSQL already listens on 5432, publish the container on another port:
export POSTGRES_HOST_PORT=55432            # PowerShell: $env:POSTGRES_HOST_PORT=55432
docker compose up --build -d

# Tests (integration tests TRUNCATE the database and FLUSH Redis - reseed afterwards)
TEST_DATABASE_URL=postgresql://flags:flags_dev_password@localhost:55432/flags pytest -v

# Seed + SSE propagation (prints SDK_KEY and SSE_PROPAGATION_MS)
python load/seed_and_benchmark.py --base-url http://localhost:8080

# k6 (Docker Desktop on Windows/macOS: use host.docker.internal instead of --network host)
docker run --rm -i -e BASE_URL=http://host.docker.internal:8080 -e SDK_KEY=<SDK_KEY> \
  grafana/k6 run --summary-trend-stats="avg,min,med,p(90),p(95),p(99),max" - < load/evaluate_load.js
```
