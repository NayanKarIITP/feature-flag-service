# Design Decisions

This document records the major architectural choices, alternatives considered, and trade-offs across Milestones 1–6.

---

## 1. Schema Split (`flags` vs `flag_environments`) & `JSONB` Rules
- **Decision:** Store project-wide flag metadata (`key`, `name`, `flag_type`, `variations`) in `flags`, and per-environment evaluation state (`enabled`, `off_variation`, `targets`, `rules`, `default_rule`) in `flag_environments` using `JSONB`.
- **Alternatives:** (a) One flat table duplicating variations per environment; (b) fully normalized child tables (`flag_rules`, `rule_clauses`, `rollout_slices`).
- **Why:** Variation contracts belong to the project, whereas kill switches and rollouts differ across `dev`, `staging`, and `prod`. Storing rules/targets as `JSONB` avoids 4–5 way joins when loading an environment config and preserves rule array ordering directly.
- **Trade-off:** Foreign keys cannot be enforced inside `JSONB`, so Pydantic + `validate_flag_env_against_variations` validate variation references before every write.

## 2. Raw SQL + `asyncpg` + Advisory Migration Locks
- **Decision:** Use `asyncpg` with numbered `.sql` files applied on startup under `pg_advisory_xact_lock`.
- **Alternative:** SQLAlchemy ORM + Alembic.
- **Why:** Direct SQL keeps queries transparent and fast, and the PostgreSQL advisory lock prevents `api-1`, `api-2`, and `api-3` from racing when booting concurrently.

## 3. SHA-256 Hashing for API Keys
- **Decision:** Issue 32-byte random keys (`ff_adm_` / `ff_sdk_`) and store only `key_prefix` + `SHA-256(raw_key)`.
- **Alternative:** Plaintext storage or `bcrypt`/`argon2`.
- **Why:** Plaintext leaks secrets on a DB snapshot; `bcrypt` adds ~50–100 ms of CPU cost per request. High-entropy random tokens are immune to dictionary attacks, so `SHA-256` gives safe, sub-millisecond verification.

## 4. Deterministic Sticky Hashing (`SHA-1(flagKey:userKey) mod 100000`)
- **Decision:** Compute `int.from_bytes(sha1(f"{flag_key}:{user_key}").digest()[:8], "big") % 100_000`.
- **Alternatives:** Python's built-in `hash()`, random rollouts, or `murmur3`.
- **Why:** Python's built-in `hash()` is salted per process (`PYTHONHASHSEED`), so two instances or restarts would give different answers for the same user. `SHA-1` is built into Python's stdlib (no C extension drift between server and SDK), deterministic everywhere, and uniformly distributed across 100,000 buckets (`0.001%` precision). Including `flag_key` ensures the same users are not always in the first 10% of every experiment, and cumulative bucket comparison keeps existing users enabled when raising `10% -> 20%`.

## 5. Local SDK Evaluation vs Server-Side `POST /evaluate`
- **Decision:** Support both: `sdk/feature_flags/evaluator.py` is the single shared pure-Python evaluator used both locally in the SDK (`FeatureFlagClient`) and on the server (`POST /evaluate`).
- **Alternative:** Only server-side `/evaluate`, or duplicating evaluator code separately in SDK and server.
- **Why:** Local evaluation in server-side apps eliminates per-request network latency and keeps apps working even if all flag servers are down. `POST /evaluate` remains available for lightweight/non-SDK clients, and sharing one package (`feature-flags-sdk`) guarantees zero evaluation drift.

## 6. SSE vs WebSockets vs Polling
- **Decision:** Push config updates over **Server-Sent Events (`GET /sdk/stream`)** with automatic **polling fallback (`GET /sdk/config?version=...` returning `304 Not Modified`)**.
- **Alternatives:** WebSockets or pure short-interval polling.
- **Why:** Config updates are strictly server-to-client. Polling alone either wastes bandwidth or introduces seconds of propagation delay. WebSockets require full-duplex connection upgrades and custom framing for a one-way stream. SSE works over standard HTTP/1.1 with built-in `Last-Event-ID` resume and clean nginx proxying (`proxy_buffering off`).

## 7. Failure Modes: Redis Outage, Failed Publish, and Instance Crash
- **What happens if `redis.publish` fails after the PostgreSQL commit?**
  - PostgreSQL has already committed the new config and incremented `environments.version` inside a transaction (`audit_logs` is also committed atomically).
  - `PubSubManager.notify_change` catches `RedisError` and logs a warning instead of failing the HTTP write—the API stays consistent with PostgreSQL.
  - The handling instance still notifies its own local SSE subscribers immediately. Other instances bound staleness via the Redis cache TTL (`cache_ttl_seconds`) and reconnect catch-up.
- **What happens if Redis restarts or drops Pub/Sub messages?**
  - Redis Pub/Sub is fire-and-forget and does not replay missed messages. Whenever `PubSubManager._listen_loop` disconnects, it immediately disables and clears the instance's `memory_cache` so reads fall back to PostgreSQL instead of serving stale in-memory configs.
  - Upon reconnecting to Redis Pub/Sub, the instance runs `catch_up_active_environments()`, reloading active environment configs from PostgreSQL and pushing any missed version increments to connected SSE clients.
- **What happens if one API instance or all API instances go down?**
  - *One API instance dies:* nginx routes `/evaluate` and `/sdk/config` to the healthy instances, and SDK clients connected to that instance's `/sdk/stream` reconnect with exponential backoff + jitter and pass `?since_version=`.
  - *All API instances go down:* the SDK continues evaluating locally using its last downloaded config (and falls back to code defaults if it never completed an initial fetch).
