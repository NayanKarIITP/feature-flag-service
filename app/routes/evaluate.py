from fastapi import APIRouter, Depends, HTTPException, status

from app.auth import AuthContext
from app.evaluator import EvaluationContext, evaluate_all_flags
from app.limits import sdk_rate_limited
from app.observability import record_evaluation_reasons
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

    config = await store.get_environment_config(auth.environment_id)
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
    record_evaluation_reasons([res.reason for res in evaluated.values()])

    return EvaluateResponse(
        project_key=config["project_key"],
        environment_key=config["environment_key"],
        version=config["version"],
        flags={
            k: EvaluatedFlagOut(variation=res.variation, value=res.value, reason=res.reason)
            for k, res in evaluated.items()
        },
    )
