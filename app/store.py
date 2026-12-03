import json
import logging
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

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
    ) -> None:
        self.pool = pool
        self.redis = redis
        self.cache_ttl_seconds = cache_ttl_seconds
        self.memory_cache: dict[UUID, dict[str, Any]] = {}
        self.memory_cache_enabled: bool = False

    def enable_memory_cache(self) -> None:
        self.memory_cache_enabled = True

    def disable_and_clear_memory_cache(self) -> None:
        self.memory_cache_enabled = False
        self.memory_cache.clear()

    async def get_environment_config(self, environment_id: UUID) -> dict[str, Any] | None:
        if self.memory_cache_enabled and environment_id in self.memory_cache:
            return self.memory_cache[environment_id]

        if self.redis is not None:
            try:
                cached = await self.redis.get(_redis_config_key(environment_id))
                if cached is not None:
                    config = json.loads(cached)
                    if self.memory_cache_enabled:
                        self.memory_cache[environment_id] = config
                    return config
            except RedisError as exc:
                logger.warning("Redis read failed for env %s, falling back to Postgres: %s", environment_id, exc)

        async with self.pool.acquire() as conn:
            config = await load_environment_config_from_db(conn, environment_id)

        if config is not None:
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
                logger.warning("Redis cache refresh failed for env %s: %s", environment_id, exc)
        return config


def get_store(request: Request) -> ConfigStore:
    return request.app.state.store
