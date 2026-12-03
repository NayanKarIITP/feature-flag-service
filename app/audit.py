from typing import Any
from uuid import UUID

import asyncpg


async def record_audit_log(
    conn: asyncpg.Connection,
    *,
    project_id: UUID,
    environment_id: UUID | None,
    actor_key_id: UUID | None,
    actor_label: str,
    entity_type: str,
    entity_key: str,
    action: str,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO audit_logs (
            project_id, environment_id, actor_key_id, actor_label,
            entity_type, entity_key, action, before_state, after_state
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb)
        """,
        project_id,
        environment_id,
        actor_key_id,
        actor_label,
        entity_type,
        entity_key,
        action,
        before_state,
        after_state,
    )
