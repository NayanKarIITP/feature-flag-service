import hashlib
import secrets
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import Depends, HTTPException, Request, status

from app.db import get_pool


@dataclass(frozen=True)
class AuthContext:
    key_id: UUID
    key_name: str
    key_prefix: str
    role: Literal["admin", "sdk"]
    project_id: UUID | None
    environment_id: UUID | None
    project_key: str | None
    environment_key: str | None

    @property
    def actor_label(self) -> str:
        return f"{self.key_name} ({self.key_prefix})"


def hash_api_key(raw_key: str) -> str:
    """Hash high-entropy API keys with SHA-256 (fast lookup, no plaintext at rest)."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key(role: Literal["admin", "sdk"]) -> tuple[str, str, str]:
    """Return (raw_key, key_prefix, key_hash) for a newly issued API key."""
    prefix = "ff_adm_" if role == "admin" else "ff_sdk_"
    raw_key = f"{prefix}{secrets.token_urlsafe(24)}"
    return raw_key, raw_key[:14], hash_api_key(raw_key)


def extract_api_key(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization")
    if auth_header:
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            return token.strip()
    api_key_header = request.headers.get("X-API-Key")
    if api_key_header and api_key_header.strip():
        return api_key_header.strip()
    return None


async def ensure_bootstrap_admin_key(pool: asyncpg.Pool, raw_key: str | None) -> None:
    """Idempotently register the configured bootstrap admin key if set."""
    if not raw_key:
        return
    key_hash = hash_api_key(raw_key)
    key_prefix = raw_key[:14]
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO api_keys (name, key_prefix, key_hash, role)
            VALUES ($1, $2, $3, 'admin')
            ON CONFLICT (key_hash) DO NOTHING
            """,
            "bootstrap-admin",
            key_prefix,
            key_hash,
        )


async def get_auth_context(
    request: Request,
    pool: asyncpg.Pool = Depends(get_pool),
) -> AuthContext:
    raw_key = extract_api_key(request)
    if not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key",
        )

    key_hash = hash_api_key(raw_key)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                k.id AS key_id,
                k.name AS key_name,
                k.key_prefix,
                k.role,
                k.project_id,
                k.environment_id,
                k.revoked_at,
                p.key AS project_key,
                e.key AS environment_key
            FROM api_keys k
            LEFT JOIN projects p ON p.id = k.project_id
            LEFT JOIN environments e ON e.id = k.environment_id
            WHERE k.key_hash = $1
            """,
            key_hash,
        )

    if row is None or row["revoked_at"] is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key",
        )

    return AuthContext(
        key_id=row["key_id"],
        key_name=row["key_name"],
        key_prefix=row["key_prefix"],
        role=row["role"],
        project_id=row["project_id"],
        environment_id=row["environment_id"],
        project_key=row["project_key"],
        environment_key=row["environment_key"],
    )


async def require_admin(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    if auth.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin API key required",
        )
    return auth


async def require_sdk(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    if auth.role != "sdk" or auth.environment_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="SDK API key required",
        )
    return auth


def assert_project_access(auth: AuthContext, project_id: UUID) -> None:
    if auth.project_id is not None and auth.project_id != project_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API key is scoped to a different project",
        )
