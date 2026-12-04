from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis

from app.auth import ensure_bootstrap_admin_key
from app.config import settings
from app.db import create_pool, run_migrations
from app.limits import BodySizeLimitMiddleware, TokenBucketLimiter
from app.observability import PUBSUB_CONNECTED, SSE_CLIENTS, ObservabilityMiddleware, configure_logging
from app.pubsub import PubSubManager, StreamHub
from app.routes.audit import router as audit_router
from app.routes.evaluate import router as evaluate_router
from app.routes.flags import admin_router as flags_admin_router
from app.routes.flags import sdk_router as flags_sdk_router
from app.routes.health import router as health_router
from app.routes.keys import router as keys_router
from app.routes.metrics import router as metrics_router
from app.routes.projects import router as projects_router
from app.routes.stream import router as stream_router
from app.store import ConfigStore

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
UI_DIR = Path(__file__).resolve().parent / "ui"


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(settings.log_level, settings.log_format, settings.instance_id)
    pool = await create_pool(settings.database_url)
    # REDIS_URL empty, "none" or "disabled" runs a single instance without Redis
    # (no cross-instance fan-out, so only for one-instance deployments).
    redis = (
        Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=settings.redis_socket_timeout_seconds,
            socket_timeout=settings.redis_socket_timeout_seconds,
        )
        if settings.redis_url.strip().lower() not in {"", "none", "disabled"}
        else None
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
    app.state.rate_limiter = (
        TokenBucketLimiter(settings.sdk_rate_limit_per_second, settings.sdk_rate_limit_burst)
        if settings.sdk_rate_limit_per_second > 0
        else None
    )
    SSE_CLIENTS.set_function(hub.subscriber_count)
    PUBSUB_CONNECTED.set(0)

    try:
        await run_migrations(pool, MIGRATIONS_DIR)
        await ensure_bootstrap_admin_key(pool, settings.bootstrap_admin_key)
        pubsub.start()
        yield
    finally:
        await pubsub.stop()
        if redis is not None:
            await redis.aclose()
        await pool.close()


app = FastAPI(title="Feature Flag Service", version="0.2.0", lifespan=lifespan)
# Middleware added last runs first: observability wraps the size limit so 413s are counted.
app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)
app.add_middleware(ObservabilityMiddleware)

app.include_router(health_router)
app.include_router(metrics_router)
app.include_router(projects_router)
app.include_router(keys_router)
app.include_router(flags_admin_router)
app.include_router(flags_sdk_router)
app.include_router(stream_router)
app.include_router(evaluate_router)
app.include_router(audit_router)

# Admin dashboard: a static single-page app that calls the API with an admin key.
app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse(url="/ui/")
