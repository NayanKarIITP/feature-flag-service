from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from redis.asyncio import Redis

from app.auth import ensure_bootstrap_admin_key
from app.config import settings
from app.db import create_pool, run_migrations
from app.pubsub import PubSubManager, StreamHub
from app.routes.audit import router as audit_router
from app.routes.evaluate import router as evaluate_router
from app.routes.flags import admin_router as flags_admin_router
from app.routes.flags import sdk_router as flags_sdk_router
from app.routes.health import router as health_router
from app.routes.keys import router as keys_router
from app.routes.projects import router as projects_router
from app.routes.stream import router as stream_router
from app.store import ConfigStore

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await create_pool(settings.database_url)
    redis = Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=settings.redis_socket_timeout_seconds,
        socket_timeout=settings.redis_socket_timeout_seconds,
    )
    store = ConfigStore(
        pool=pool,
        redis=redis,
        cache_ttl_seconds=settings.cache_ttl_seconds,
    )
    hub = StreamHub()
    pubsub = PubSubManager(redis=redis, store=store, hub=hub)

    app.state.pool = pool
    app.state.redis = redis
    app.state.store = store
    app.state.hub = hub
    app.state.pubsub = pubsub

    try:
        await run_migrations(pool, MIGRATIONS_DIR)
        await ensure_bootstrap_admin_key(pool, settings.bootstrap_admin_key)
        pubsub.start()
        yield
    finally:
        await pubsub.stop()
        await redis.aclose()
        await pool.close()


app = FastAPI(title="Feature Flag Service", version="0.1.0", lifespan=lifespan)

app.include_router(health_router)
app.include_router(projects_router)
app.include_router(keys_router)
app.include_router(flags_admin_router)
app.include_router(flags_sdk_router)
app.include_router(stream_router)
app.include_router(evaluate_router)
app.include_router(audit_router)
