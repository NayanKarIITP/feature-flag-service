import json
from pathlib import Path

import asyncpg
from fastapi import Request

MIGRATIONS_LOCK_ID = 741852963


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )
    await conn.set_type_codec(
        "json",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )


async def create_pool(database_url: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn=database_url,
        min_size=2,
        max_size=20,
        init=_init_connection,
    )


async def run_migrations(pool: asyncpg.Pool, migrations_dir: Path) -> list[str]:
    """Apply unapplied .sql migrations in filename order under an advisory lock."""
    migration_files = sorted(migrations_dir.glob("*.sql"))
    applied_now: list[str] = []

    async with pool.acquire() as conn:
        async with conn.transaction():
            # Prevent concurrent app instances from racing on schema migrations.
            await conn.execute("SELECT pg_advisory_xact_lock($1)", MIGRATIONS_LOCK_ID)
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            rows = await conn.fetch("SELECT filename FROM schema_migrations")
            already_applied = {row["filename"] for row in rows}

            for path in migration_files:
                if path.name in already_applied:
                    continue
                sql = path.read_text(encoding="utf-8")
                await conn.execute(sql)
                await conn.execute(
                    "INSERT INTO schema_migrations (filename) VALUES ($1)",
                    path.name,
                )
                applied_now.append(path.name)

    return applied_now


def get_pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool
