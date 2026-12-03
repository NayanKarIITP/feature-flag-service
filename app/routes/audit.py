import asyncpg
from fastapi import APIRouter, Depends, Query

from app.auth import AuthContext, require_admin
from app.db import get_pool
from app.routes.deps import get_project_or_404
from app.schemas import AuditLogOut

router = APIRouter(prefix="/projects/{project_key}/audit-logs", tags=["audit"])


@router.get("", response_model=list[AuditLogOut])
async def list_audit_logs(
    project_key: str,
    entity_key: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[AuditLogOut]:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        if entity_key is not None:
            rows = await conn.fetch(
                """
                SELECT id, project_id, environment_id, actor_key_id, actor_label,
                       entity_type, entity_key, action, before_state, after_state, created_at
                FROM audit_logs
                WHERE project_id = $1 AND entity_key = $2
                ORDER BY created_at DESC
                LIMIT $3 OFFSET $4
                """,
                project["id"],
                entity_key,
                limit,
                offset,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT id, project_id, environment_id, actor_key_id, actor_label,
                       entity_type, entity_key, action, before_state, after_state, created_at
                FROM audit_logs
                WHERE project_id = $1
                ORDER BY created_at DESC
                LIMIT $2 OFFSET $3
                """,
                project["id"],
                limit,
                offset,
            )
    return [AuditLogOut(**dict(r)) for r in rows]
