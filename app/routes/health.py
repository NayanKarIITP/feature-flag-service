import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request, status
from redis.exceptions import RedisError

from app.config import settings
from app.db import get_pool

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(request: Request, pool: asyncpg.Pool = Depends(get_pool)) -> dict[str, str]:
    try:
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from exc

    redis_status = "disabled"
    redis = getattr(request.app.state, "redis", None)
    if redis is not None:
        try:
            await redis.ping()
            redis_status = "ok"
        except RedisError:
            redis_status = "degraded"

    return {
        "status": "ok",
        "postgres": "ok",
        "redis": redis_status,
        "instance_id": settings.instance_id,
    }
