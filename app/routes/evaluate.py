import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from app.auth import AuthContext, require_sdk
from app.db import get_pool
from app.evaluator import EvaluationContext, evaluate_all_flags
from app.schemas import EvaluatedFlagOut, EvaluateRequest, EvaluateResponse
from app.store import load_environment_config_from_db

router = APIRouter(tags=["evaluate"])


@router.post("/evaluate", response_model=EvaluateResponse)
async def evaluate_flags(
    payload: EvaluateRequest,
    auth: AuthContext = Depends(require_sdk),
    pool: asyncpg.Pool = Depends(get_pool),
) -> EvaluateResponse:
    assert auth.environment_id is not None

    async with pool.acquire() as conn:
        config = await load_environment_config_from_db(conn, auth.environment_id)
    if config is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Environment not found",
        )

    flags = config["flags"]
    if payload.flag_keys is not None:
        wanted = set(payload.flag_keys)
        flags = [f for f in flags if f["key"] in wanted]

    ctx = EvaluationContext(key=payload.key, attributes=payload.attributes)
    evaluated = evaluate_all_flags(flags, ctx)

    return EvaluateResponse(
        project_key=config["project_key"],
        environment_key=config["environment_key"],
        version=config["version"],
        flags={
            k: EvaluatedFlagOut(variation=res.variation, value=res.value, reason=res.reason)
            for k, res in evaluated.items()
        },
    )
