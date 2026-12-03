from typing import Any
from uuid import UUID

import asyncpg


async def load_environment_config_from_db(
    conn: asyncpg.Connection,
    environment_id: UUID,
) -> dict[str, Any] | None:
    env_row = await conn.fetchrow(
        """
        SELECT e.version, e.key AS environment_key, p.key AS project_key
        FROM environments e
        JOIN projects p ON p.id = e.project_id
        WHERE e.id = $1
        """,
        environment_id,
    )
    if env_row is None:
        return None

    flag_rows = await conn.fetch(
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
        environment_id,
    )

    return {
        "project_key": env_row["project_key"],
        "environment_key": env_row["environment_key"],
        "version": env_row["version"],
        "flags": [dict(r) for r in flag_rows],
    }
