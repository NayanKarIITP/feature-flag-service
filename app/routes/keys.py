from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Response, status

from app.audit import record_audit_log
from app.auth import AuthContext, generate_api_key, require_admin
from app.db import get_pool
from app.routes.deps import get_environment_or_404, get_project_or_404
from app.schemas import ApiKeyCreate, ApiKeyCreatedOut, ApiKeyOut

router = APIRouter(prefix="/projects/{project_key}/keys", tags=["api-keys"])


@router.post("", response_model=ApiKeyCreatedOut, status_code=status.HTTP_201_CREATED)
async def create_api_key(
    project_key: str,
    payload: ApiKeyCreate,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ApiKeyCreatedOut:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        env_id: UUID | None = None
        if payload.role == "sdk":
            assert payload.environment_key is not None
            env = await get_environment_or_404(conn, project["id"], payload.environment_key)
            env_id = env["id"]

        raw_key, key_prefix, key_hash = generate_api_key(payload.role)
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO api_keys (name, key_prefix, key_hash, role, project_id, environment_id)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id, name, key_prefix, role, project_id, environment_id, revoked_at, created_at
                """,
                payload.name,
                key_prefix,
                key_hash,
                payload.role,
                project["id"],
                env_id,
            )
            await record_audit_log(
                conn,
                project_id=project["id"],
                environment_id=env_id,
                actor_key_id=auth.key_id,
                actor_label=auth.actor_label,
                entity_type="api_key",
                entity_key=key_prefix,
                action="created",
                after_state={"name": payload.name, "role": payload.role, "key_prefix": key_prefix},
            )
    return ApiKeyCreatedOut(**dict(row), raw_key=raw_key)


@router.get("", response_model=list[ApiKeyOut])
async def list_api_keys(
    project_key: str,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[ApiKeyOut]:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        rows = await conn.fetch(
            """
            SELECT id, name, key_prefix, role, project_id, environment_id, revoked_at, created_at
            FROM api_keys
            WHERE project_id = $1
            ORDER BY created_at DESC
            """,
            project["id"],
        )
    return [ApiKeyOut(**dict(r)) for r in rows]


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(
    project_key: str,
    key_id: UUID,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> Response:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE api_keys
                SET revoked_at = COALESCE(revoked_at, now())
                WHERE id = $1 AND project_id = $2
                RETURNING id, key_prefix, environment_id
                """,
                key_id,
                project["id"],
            )
            if row is not None:
                await record_audit_log(
                    conn,
                    project_id=project["id"],
                    environment_id=row["environment_id"],
                    actor_key_id=auth.key_id,
                    actor_label=auth.actor_label,
                    entity_type="api_key",
                    entity_key=row["key_prefix"],
                    action="revoked",
                )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
