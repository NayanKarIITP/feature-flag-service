import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Response, status

from app.auth import AuthContext, require_admin, require_sdk
from app.db import get_pool
from app.routes.deps import get_environment_or_404, get_project_or_404
from app.schemas import (
    FlagCreate,
    FlagEnvironmentConfigOut,
    FlagEnvironmentConfigUpdate,
    FlagOut,
    SdkConfigOut,
    SdkFlagOut,
    validate_flag_env_against_variations,
)

admin_router = APIRouter(prefix="/projects/{project_key}/flags", tags=["flags"])
sdk_router = APIRouter(prefix="/sdk", tags=["sdk"])


async def _fetch_flag_out(conn: asyncpg.Connection, flag_row: asyncpg.Record) -> FlagOut:
    env_rows = await conn.fetch(
        """
        SELECT
            e.key AS environment_key,
            fe.enabled,
            fe.off_variation,
            fe.targets,
            fe.rules,
            fe.default_rule,
            fe.updated_at
        FROM flag_environments fe
        JOIN environments e ON e.id = fe.environment_id
        WHERE fe.flag_id = $1
        ORDER BY e.created_at
        """,
        flag_row["id"],
    )
    return FlagOut(
        **dict(flag_row),
        environments=[FlagEnvironmentConfigOut(**dict(r)) for r in env_rows],
    )


@admin_router.post("", response_model=FlagOut, status_code=status.HTTP_201_CREATED)
async def create_flag(
    project_key: str,
    payload: FlagCreate,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> FlagOut:
    variations_json = [v.model_dump() for v in payload.variations]
    default_rule_json = {"variation": payload.default_variation}

    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        async with conn.transaction():
            try:
                flag_row = await conn.fetchrow(
                    """
                    INSERT INTO flags (project_id, key, name, description, flag_type, variations)
                    VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                    RETURNING id, project_id, key, name, description, flag_type, variations, created_at, updated_at
                    """,
                    project["id"],
                    payload.key,
                    payload.name,
                    payload.description,
                    payload.flag_type,
                    variations_json,
                )
            except asyncpg.UniqueViolationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Flag '{payload.key}' already exists in project '{project_key}'",
                ) from exc

            envs = await conn.fetch(
                "SELECT id FROM environments WHERE project_id = $1 ORDER BY created_at",
                project["id"],
            )
            for env in envs:
                await conn.execute(
                    """
                    INSERT INTO flag_environments (
                        flag_id, environment_id, enabled, off_variation, targets, rules, default_rule
                    )
                    VALUES ($1, $2, false, $3, '{}'::jsonb, '[]'::jsonb, $4::jsonb)
                    """,
                    flag_row["id"],
                    env["id"],
                    payload.off_variation,
                    default_rule_json,
                )

            return await _fetch_flag_out(conn, flag_row)


@admin_router.get("", response_model=list[FlagOut])
async def list_flags(
    project_key: str,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[FlagOut]:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        flag_rows = await conn.fetch(
            """
            SELECT id, project_id, key, name, description, flag_type, variations, created_at, updated_at
            FROM flags
            WHERE project_id = $1
            ORDER BY created_at
            """,
            project["id"],
        )
        return [await _fetch_flag_out(conn, row) for row in flag_rows]


@admin_router.get("/{flag_key}", response_model=FlagOut)
async def get_flag(
    project_key: str,
    flag_key: str,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> FlagOut:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        flag_row = await conn.fetchrow(
            """
            SELECT id, project_id, key, name, description, flag_type, variations, created_at, updated_at
            FROM flags
            WHERE project_id = $1 AND key = $2
            """,
            project["id"],
            flag_key,
        )
        if flag_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Flag '{flag_key}' not found",
            )
        return await _fetch_flag_out(conn, flag_row)


@admin_router.put(
    "/{flag_key}/environments/{env_key}",
    response_model=FlagEnvironmentConfigOut,
)
async def update_flag_environment(
    project_key: str,
    flag_key: str,
    env_key: str,
    payload: FlagEnvironmentConfigUpdate,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> FlagEnvironmentConfigOut:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        env = await get_environment_or_404(conn, project["id"], env_key)
        flag_row = await conn.fetchrow(
            "SELECT id, variations FROM flags WHERE project_id = $1 AND key = $2",
            project["id"],
            flag_key,
        )
        if flag_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Flag '{flag_key}' not found",
            )

        variation_keys = {v["key"] for v in flag_row["variations"]}
        try:
            validate_flag_env_against_variations(payload, variation_keys)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

        row = await conn.fetchrow(
            """
            UPDATE flag_environments
            SET
                enabled = $1,
                off_variation = $2,
                targets = $3::jsonb,
                rules = $4::jsonb,
                default_rule = $5::jsonb,
                updated_at = now()
            WHERE flag_id = $6 AND environment_id = $7
            RETURNING enabled, off_variation, targets, rules, default_rule, updated_at
            """,
            payload.enabled,
            payload.off_variation,
            payload.targets,
            [r.model_dump(exclude_none=True) for r in payload.rules],
            payload.default_rule.model_dump(exclude_none=True),
            flag_row["id"],
            env["id"],
        )
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Flag config not found for environment '{env_key}'",
            )

    return FlagEnvironmentConfigOut(environment_key=env_key, **dict(row))


@admin_router.delete("/{flag_key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_flag(
    project_key: str,
    flag_key: str,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> Response:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        deleted = await conn.fetchval(
            "DELETE FROM flags WHERE project_id = $1 AND key = $2 RETURNING id",
            project["id"],
            flag_key,
        )
    if deleted is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Flag '{flag_key}' not found",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@sdk_router.get("/config", response_model=SdkConfigOut)
async def get_sdk_config(
    auth: AuthContext = Depends(require_sdk),
    pool: asyncpg.Pool = Depends(get_pool),
) -> SdkConfigOut:
    assert auth.environment_id is not None
    assert auth.project_key is not None
    assert auth.environment_key is not None

    async with pool.acquire() as conn:
        version = await conn.fetchval(
            "SELECT version FROM environments WHERE id = $1",
            auth.environment_id,
        )
        rows = await conn.fetch(
            """
            SELECT
                f.key,
                f.flag_type,
                f.variations,
                fe.enabled,
                fe.off_variation,
                fe.targets,
                fe.rules,
                fe.default_rule
            FROM flag_environments fe
            JOIN flags f ON f.id = fe.flag_id
            WHERE fe.environment_id = $1
            ORDER BY f.created_at
            """,
            auth.environment_id,
        )

    return SdkConfigOut(
        project_key=auth.project_key,
        environment_key=auth.environment_key,
        version=version,
        flags=[SdkFlagOut(**dict(r)) for r in rows],
    )
