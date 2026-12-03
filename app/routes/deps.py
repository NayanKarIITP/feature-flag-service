import asyncpg
from fastapi import HTTPException, status

from app.auth import AuthContext, assert_project_access


async def get_project_or_404(
    conn: asyncpg.Connection,
    project_key: str,
    auth: AuthContext,
) -> asyncpg.Record:
    project = await conn.fetchrow(
        "SELECT id, key, name, created_at FROM projects WHERE key = $1",
        project_key,
    )
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project '{project_key}' not found",
        )
    assert_project_access(auth, project["id"])
    return project


async def get_environment_or_404(
    conn: asyncpg.Connection,
    project_id,
    env_key: str,
) -> asyncpg.Record:
    env = await conn.fetchrow(
        """
        SELECT id, project_id, key, name, version, created_at
        FROM environments
        WHERE project_id = $1 AND key = $2
        """,
        project_id,
        env_key,
    )
    if env is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Environment '{env_key}' not found",
        )
    return env
