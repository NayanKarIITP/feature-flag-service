import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from app.auth import AuthContext, require_admin
from app.db import get_pool
from app.evaluator import EvaluationContext, evaluate_all_flags
from app.limits import sdk_rate_limited
from app.observability import record_evaluation_reasons
from app.routes.deps import get_environment_or_404, get_project_or_404
from app.schemas import EvaluatedFlagOut, EvaluateRequest, EvaluateResponse
from app.store import ConfigStore, get_store

router = APIRouter(tags=["evaluate"])


@router.post("/evaluate", response_model=EvaluateResponse)
async def evaluate_flags(
    payload: EvaluateRequest,
    auth: AuthContext = Depends(sdk_rate_limited),
    store: ConfigStore = Depends(get_store),
) -> EvaluateResponse:
    assert auth.environment_id is not None
    response = await _evaluate(store, auth.environment_id, payload)
    record_evaluation_reasons([f.reason for f in response.flags.values()])
    return response


@router.post(
    "/projects/{project_key}/environments/{env_key}/evaluate",
    response_model=EvaluateResponse,
    tags=["evaluate"],
)
async def evaluate_flags_as_admin(
    project_key: str,
    env_key: str,
    payload: EvaluateRequest,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
    store: ConfigStore = Depends(get_store),
) -> EvaluateResponse:
    """Evaluate any environment as an admin (dashboard playground / debugging).

    Same evaluator and config path as POST /evaluate, but addressed by project and
    environment instead of an SDK key. Not counted in evaluation metrics.
    """
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        env = await get_environment_or_404(conn, project["id"], env_key)
    return await _evaluate(store, env["id"], payload)


async def _evaluate(store: ConfigStore, environment_id, payload: EvaluateRequest) -> EvaluateResponse:
    config = await store.get_environment_config(environment_id)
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
