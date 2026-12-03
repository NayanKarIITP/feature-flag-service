import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from app.audit import record_audit_log
from app.auth import AuthContext, require_admin
from app.db import get_pool
from app.routes.deps import get_project_or_404
from app.schemas import EnvironmentCreate, EnvironmentOut, ProjectCreate, ProjectOut

router = APIRouter(prefix="/projects", tags=["projects"])


@router.post("", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
async def create_project(
    payload: ProjectCreate,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ProjectOut:
    if auth.project_id is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Project-scoped keys cannot create new projects",
        )
    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO projects (key, name)
                VALUES ($1, $2)
                RETURNING id, key, name, created_at
                """,
                payload.key,
                payload.name,
            )
        except asyncpg.UniqueViolationError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Project '{payload.key}' already exists",
            ) from exc
    return ProjectOut(**dict(row))


@router.get("", response_model=list[ProjectOut])
async def list_projects(
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[ProjectOut]:
    async with pool.acquire() as conn:
        if auth.project_id is not None:
            rows = await conn.fetch(
                "SELECT id, key, name, created_at FROM projects WHERE id = $1 ORDER BY created_at",
                auth.project_id,
            )
        else:
            rows = await conn.fetch(
                "SELECT id, key, name, created_at FROM projects ORDER BY created_at"
            )
    return [ProjectOut(**dict(r)) for r in rows]


@router.get("/{project_key}", response_model=ProjectOut)
async def get_project(
    project_key: str,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ProjectOut:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
    return ProjectOut(**dict(project))


@router.post(
    "/{project_key}/environments",
    response_model=EnvironmentOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_environment(
    project_key: str,
    payload: EnvironmentCreate,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> EnvironmentOut:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        async with conn.transaction():
            try:
                env_row = await conn.fetchrow(
                    """
                    INSERT INTO environments (project_id, key, name)
                    VALUES ($1, $2, $3)
                    RETURNING id, project_id, key, name, version, created_at
                    """,
                    project["id"],
                    payload.key,
                    payload.name,
                )
            except asyncpg.UniqueViolationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Environment '{payload.key}' already exists in project '{project_key}'",
                ) from exc

            # Ensure every existing project flag gets a disabled default config in the new environment.
            existing_flags = await conn.fetch(
                "SELECT id, variations FROM flags WHERE project_id = $1",
                project["id"],
            )
            for flag in existing_flags:
                fallback_var = flag["variations"][0]["key"]
                await conn.execute(
                    """
                    INSERT INTO flag_environments (
                        flag_id, environment_id, enabled, off_variation, targets, rules, default_rule
                    )
                    VALUES ($1, $2, false, $3, '{}'::jsonb, '[]'::jsonb, $4::jsonb)
                    """,
                    flag["id"],
                    env_row["id"],
                    fallback_var,
                    {"variation": fallback_var},
                )

            await record_audit_log(
                conn,
                project_id=project["id"],
                environment_id=env_row["id"],
                actor_key_id=auth.key_id,
                actor_label=auth.actor_label,
                entity_type="environment",
                entity_key=payload.key,
                action="created",
                after_state={"key": payload.key, "name": payload.name},
            )

    return EnvironmentOut(**dict(env_row))


@router.get("/{project_key}/environments", response_model=list[EnvironmentOut])
async def list_environments(
    project_key: str,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[EnvironmentOut]:
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        rows = await conn.fetch(
            """
            SELECT id, project_id, key, name, version, created_at
            FROM environments
            WHERE project_id = $1
            ORDER BY created_at
            """,
            project["id"],
        )
    return [EnvironmentOut(**dict(r)) for r in rows]
