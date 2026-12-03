import json
import logging
import time
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.observability import REDIS_FALLBACKS

logger = logging.getLogger(__name__)


def _redis_config_key(environment_id: UUID) -> str:
    return f"env_config:{environment_id}"


async def load_environment_config_from_db(
    conn: asyncpg.Connection,
    environment_id: UUID,
) -> dict[str, Any] | None:
    env_row = await conn.fetchrow(
        """
        SELECT e.version, e.key AS environment_key, p.key AS project_key
        FROM environments e
        JOIN projects p ON p.id = e.project_id
        WHERE e.id = $1
        """,
        environment_id,
    )
    if env_row is None:
        return None

    flag_rows = await conn.fetch(
        """
        SELECT
            f.key,
            f.flag_type,
            f.variations,
            fe.enabled,
            fe.off_variation,
            fe.targets,
            fe.rules,
            fe.default_rule
        FROM flag_environments fe
        JOIN flags f ON f.id = fe.flag_id
        WHERE fe.environment_id = $1
        ORDER BY f.created_at
        """,
        environment_id,
    )

    return {
        "project_key": env_row["project_key"],
        "environment_key": env_row["environment_key"],
        "version": env_row["version"],
        "flags": [dict(r) for r in flag_rows],
    }


class ConfigStore:
    """Loads environment flag configs with Redis caching and DB fallback.

    In Milestone 4, SSE + Redis Pub/Sub hooks into `memory_cache` and `refresh_environment`.
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        redis: Redis | None,
        cache_ttl_seconds: int = 300,
        redis_failure_cooldown_seconds: float = 2.0,
    ) -> None:
        self.pool = pool
        self.redis = redis
        self.cache_ttl_seconds = cache_ttl_seconds
        # Read-path circuit breaker: after a Redis error, serve straight from
        # Postgres for a short cooldown instead of paying the Redis timeout on
        # every request while Redis is down.
        self.redis_failure_cooldown_seconds = redis_failure_cooldown_seconds
        self._redis_skip_until = 0.0
        # Cleared by PubSubManager while it is not subscribed: Redis may hold
        # stale entries until the reconnect path has invalidated them.
        self.redis_read_cache_enabled = True
        self.memory_cache: dict[UUID, dict[str, Any]] = {}
        self.memory_cache_enabled: bool = False

    def enable_memory_cache(self) -> None:
        self.memory_cache_enabled = True

    def disable_and_clear_memory_cache(self) -> None:
        self.memory_cache_enabled = False
        self.memory_cache.clear()

    def _redis_read_path_usable(self) -> bool:
        return (
            self.redis is not None
            and self.redis_read_cache_enabled
            and time.monotonic() >= self._redis_skip_until
        )

    def _record_redis_failure(self) -> None:
        self._redis_skip_until = time.monotonic() + self.redis_failure_cooldown_seconds

    def mark_redis_healthy(self) -> None:
        self._redis_skip_until = 0.0
        self.redis_read_cache_enabled = True

    def mark_redis_disconnected(self) -> None:
        self.redis_read_cache_enabled = False

    async def invalidate_redis_cache(self) -> int:
        """Drop every cached env config from Redis.

        Called whenever Pub/Sub (re)subscribes: while this instance was cut off,
        writes may have landed in Postgres without reaching Redis, and Redis may
        have restored a pre-outage snapshot from disk, so cached entries can be
        stale. Raises RedisError so the caller can retry the reconnect.
        """
        if self.redis is None:
            return 0
        keys = [key async for key in self.redis.scan_iter(match="env_config:*", count=500)]
        if keys:
            await self.redis.delete(*keys)
        return len(keys)

    async def get_environment_config(self, environment_id: UUID) -> dict[str, Any] | None:
        if self.memory_cache_enabled and environment_id in self.memory_cache:
            return self.memory_cache[environment_id]

        if self._redis_read_path_usable():
            try:
                cached = await self.redis.get(_redis_config_key(environment_id))
                if cached is not None:
                    config = json.loads(cached)
                    if self.memory_cache_enabled:
                        self.memory_cache[environment_id] = config
                    return config
            except RedisError as exc:
                REDIS_FALLBACKS.labels(operation="get").inc()
                self._record_redis_failure()
                logger.warning("Redis read failed for env %s, falling back to Postgres: %s", environment_id, exc)

        async with self.pool.acquire() as conn:
            config = await load_environment_config_from_db(conn, environment_id)

        if config is not None:
            if self.memory_cache_enabled:
                self.memory_cache[environment_id] = config
            if self._redis_read_path_usable():
                try:
                    await self.redis.set(
                        _redis_config_key(environment_id),
                        json.dumps(config),
                        ex=self.cache_ttl_seconds,
                    )
                except RedisError as exc:
                    REDIS_FALLBACKS.labels(operation="set").inc()
                    self._record_redis_failure()
                    logger.warning("Redis write failed for env %s: %s", environment_id, exc)

        return config

    async def refresh_environment(self, environment_id: UUID) -> dict[str, Any] | None:
        """Reload authoritative config from Postgres and update Redis + local cache."""
        async with self.pool.acquire() as conn:
            config = await load_environment_config_from_db(conn, environment_id)

        if config is None:
            self.memory_cache.pop(environment_id, None)
            if self.redis is not None:
                try:
                    await self.redis.delete(_redis_config_key(environment_id))
                except RedisError as exc:
                    REDIS_FALLBACKS.labels(operation="delete").inc()
                    logger.warning("Redis delete failed for env %s: %s", environment_id, exc)
            return None

        if self.memory_cache_enabled:
            self.memory_cache[environment_id] = config
        if self.redis is not None:
            try:
                await self.redis.set(
                    _redis_config_key(environment_id),
                    json.dumps(config),
                    ex=self.cache_ttl_seconds,
                )
            except RedisError as exc:
                REDIS_FALLBACKS.labels(operation="refresh").inc()
                logger.warning("Redis cache refresh failed for env %s: %s", environment_id, exc)
        return config


def get_store(request: Request) -> ConfigStore:
    return request.app.state.store
