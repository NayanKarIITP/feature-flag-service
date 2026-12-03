import os
from pathlib import Path

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from app.auth import ensure_bootstrap_admin_key
from app.db import create_pool, run_migrations
from app.main import app
from app.pubsub import PubSubManager, StreamHub
from app.store import ConfigStore

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
BOOTSTRAP_KEY = "ff_adm_test_bootstrap_key_123456"


@pytest.fixture
async def db_pool():
    dsn = os.getenv(
        "TEST_DATABASE_URL",
        "postgresql://flags:flags_dev_password@localhost:5432/flags",
    )
    try:
        pool = await create_pool(dsn)
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable at {dsn}: {exc}")

    await run_migrations(pool, MIGRATIONS_DIR)
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE projects, api_keys CASCADE")
    await ensure_bootstrap_admin_key(pool, BOOTSTRAP_KEY)
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
async def redis_client():
    redis_url = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/0")
    client = Redis.from_url(redis_url, decode_responses=True)
    try:
        await client.ping()
        await client.flushdb()
        yield client
    except Exception:
        yield None
    finally:
        await client.aclose()


@pytest.fixture
async def client(db_pool: asyncpg.Pool, redis_client):
    store = ConfigStore(pool=db_pool, redis=redis_client)
    hub = StreamHub()
    pubsub = PubSubManager(redis=redis_client, store=store, hub=hub)
    app.state.pool = db_pool
    app.state.redis = redis_client
    app.state.store = store
    app.state.hub = hub
    app.state.pubsub = pubsub
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
