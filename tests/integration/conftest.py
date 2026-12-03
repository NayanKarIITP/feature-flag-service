import os
from pathlib import Path

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.auth import ensure_bootstrap_admin_key
from app.db import create_pool, run_migrations
from app.main import app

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
async def client(db_pool: asyncpg.Pool):
    app.state.pool = db_pool
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
