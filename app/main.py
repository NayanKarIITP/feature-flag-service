from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from app.auth import ensure_bootstrap_admin_key
from app.config import settings
from app.db import create_pool, run_migrations
from app.routes.evaluate import router as evaluate_router
from app.routes.flags import admin_router as flags_admin_router
from app.routes.flags import sdk_router as flags_sdk_router
from app.routes.health import router as health_router
from app.routes.keys import router as keys_router
from app.routes.projects import router as projects_router

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await create_pool(settings.database_url)
    app.state.pool = pool
    try:
        await run_migrations(pool, MIGRATIONS_DIR)
        await ensure_bootstrap_admin_key(pool, settings.bootstrap_admin_key)
        yield
    finally:
        await pool.close()


app = FastAPI(title="Feature Flag Service", version="0.1.0", lifespan=lifespan)

app.include_router(health_router)
app.include_router(projects_router)
app.include_router(keys_router)
app.include_router(flags_admin_router)
app.include_router(flags_sdk_router)
app.include_router(evaluate_router)
