import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from app.db import get_pool

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(pool: asyncpg.Pool = Depends(get_pool)) -> dict[str, str]:
    try:
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from exc
    return {"status": "ok"}
