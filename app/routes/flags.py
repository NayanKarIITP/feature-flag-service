import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status

from app.audit import record_audit_log
from app.auth import AuthContext, require_admin, require_sdk
from app.db import get_pool
from app.limits import sdk_rate_limited
from app.pubsub import PubSubManager, get_pubsub
from app.routes.deps import get_environment_or_404, get_project_or_404
from app.schemas import (
    FlagCreate,
    FlagEnvironmentConfigOut,
    FlagEnvironmentConfigUpdate,
    FlagOut,
    SdkConfigOut,
    StaleFlagEnvOut,
    StaleFlagOut,
    SdkFlagOut,
    validate_flag_env_against_variations,
)
from app.store import ConfigStore, get_store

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


def _snapshot_flag_env(row: asyncpg.Record) -> dict:
    return {
        "enabled": row["enabled"],
        "off_variation": row["off_variation"],
        "targets": row["targets"],
        "rules": row["rules"],
        "default_rule": row["default_rule"],
    }


def _parse_client_version(version: int | None, if_none_match: str | None) -> int | None:
    if version is not None:
        return version
    if if_none_match:
        cleaned = if_none_match.strip().strip('"')
        if cleaned.startswith("W/"):
            cleaned = cleaned[2:].strip().strip('"')
        if cleaned.isdigit():
            return int(cleaned)
    return None


@admin_router.post("", response_model=FlagOut, status_code=status.HTTP_201_CREATED)
async def create_flag(
    project_key: str,
    payload: FlagCreate,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
    store: ConfigStore = Depends(get_store),
    pubsub: PubSubManager = Depends(get_pubsub),
) -> FlagOut:
    variations_json = [v.model_dump() for v in payload.variations]
    default_rule_json = {"variation": payload.default_variation}
    affected_env_ids = []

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
                """
                UPDATE environments
                SET version = version + 1
                WHERE project_id = $1
                RETURNING id
                """,
                project["id"],
            )
            for env in envs:
                affected_env_ids.append(env["id"])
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

            await record_audit_log(
                conn,
                project_id=project["id"],
                environment_id=None,
                actor_key_id=auth.key_id,
                actor_label=auth.actor_label,
                entity_type="flag",
                entity_key=payload.key,
                action="created",
                before_state=None,
                after_state={
                    "key": payload.key,
                    "flag_type": payload.flag_type,
                    "variations": variations_json,
                    "off_variation": payload.off_variation,
                    "default_variation": payload.default_variation,
                },
            )
            result = await _fetch_flag_out(conn, flag_row)

    for env_id in affected_env_ids:
        config = await store.refresh_environment(env_id)
        await pubsub.notify_change(env_id, config)
    return result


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


def _classify_flag_env(row: asyncpg.Record) -> StaleFlagEnvOut:
    if not row["enabled"]:
        return StaleFlagEnvOut(
            environment_key=row["environment_key"], state="off", serving=row["off_variation"]
        )
    has_targets = any(users for users in (row["targets"] or {}).values())
    default_rule = row["default_rule"] or {}
    if not has_targets and not row["rules"] and default_rule.get("variation"):
        return StaleFlagEnvOut(
            environment_key=row["environment_key"],
            state="uniform",
            serving=default_rule["variation"],
        )
    return StaleFlagEnvOut(environment_key=row["environment_key"], state="targeted")


# Registered before "/{flag_key}" so "stale" is not captured as a flag key.
@admin_router.get("/stale", response_model=list[StaleFlagOut])
async def list_stale_flags(
    project_key: str,
    days: int = Query(default=30, ge=0, le=3650),
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[StaleFlagOut]:
    """Flags not changed in `days` days, with a cleanup suggestion.

    A flag is *removable* when every environment serves the same single
    variation to everyone (fully rolled out, or switched off everywhere):
    the flag check can be replaced by that value in code.
    """
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        flag_rows = await conn.fetch(
            """
            SELECT f.id, f.key, f.name, f.flag_type,
                   GREATEST(f.updated_at, COALESCE(MAX(fe.updated_at), f.updated_at)) AS last_changed,
                   now() AS db_now
            FROM flags f
            LEFT JOIN flag_environments fe ON fe.flag_id = f.id
            WHERE f.project_id = $1
            GROUP BY f.id
            HAVING GREATEST(f.updated_at, COALESCE(MAX(fe.updated_at), f.updated_at))
                   <= now() - make_interval(days => $2)
            ORDER BY last_changed
            """,
            project["id"],
            days,
        )
        result: list[StaleFlagOut] = []
        for flag in flag_rows:
            env_rows = await conn.fetch(
                """
                SELECT e.key AS environment_key, fe.enabled, fe.off_variation,
                       fe.targets, fe.rules, fe.default_rule
                FROM flag_environments fe
                JOIN environments e ON e.id = fe.environment_id
                WHERE fe.flag_id = $1
                ORDER BY e.created_at
                """,
                flag["id"],
            )
            envs = [_classify_flag_env(r) for r in env_rows]
            served = {e.serving for e in envs}
            removable = bool(envs) and all(e.state != "targeted" for e in envs) and len(served) == 1
            if removable:
                suggestion = f"Every environment serves '{served.pop()}'. Hard-code it and delete the flag."
            elif all(e.state != "targeted" for e in envs):
                suggestion = "Environments serve different fixed values. Finish the rollout or remove it."
            else:
                suggestion = "Still targeting or rolling out. Review whether the rollout is finished."
            result.append(
                StaleFlagOut(
                    key=flag["key"],
                    name=flag["name"],
                    flag_type=flag["flag_type"],
                    last_changed=flag["last_changed"],
                    days_unchanged=(flag["db_now"] - flag["last_changed"]).days,
                    environments=envs,
                    removable=removable,
                    suggestion=suggestion,
                )
            )
    return result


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
    store: ConfigStore = Depends(get_store),
    pubsub: PubSubManager = Depends(get_pubsub),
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

        async with conn.transaction():
            before_row = await conn.fetchrow(
                """
                SELECT enabled, off_variation, targets, rules, default_rule
                FROM flag_environments
                WHERE flag_id = $1 AND environment_id = $2
                FOR UPDATE
                """,
                flag_row["id"],
                env["id"],
            )
            if before_row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Flag config not found for environment '{env_key}'",
                )

            rules_json = [r.model_dump(exclude_none=True) for r in payload.rules]
            default_rule_json = payload.default_rule.model_dump(exclude_none=True)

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
                rules_json,
                default_rule_json,
                flag_row["id"],
                env["id"],
            )

            await conn.execute(
                "UPDATE environments SET version = version + 1 WHERE id = $1",
                env["id"],
            )

            await record_audit_log(
                conn,
                project_id=project["id"],
                environment_id=env["id"],
                actor_key_id=auth.key_id,
                actor_label=auth.actor_label,
                entity_type="flag_environment",
                entity_key=f"{flag_key}@{env_key}",
                action="updated",
                before_state=_snapshot_flag_env(before_row),
                after_state=_snapshot_flag_env(row),
            )

    config = await store.refresh_environment(env["id"])
    await pubsub.notify_change(env["id"], config)
    return FlagEnvironmentConfigOut(environment_key=env_key, **dict(row))


@admin_router.delete("/{flag_key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_flag(
    project_key: str,
    flag_key: str,
    auth: AuthContext = Depends(require_admin),
    pool: asyncpg.Pool = Depends(get_pool),
    store: ConfigStore = Depends(get_store),
    pubsub: PubSubManager = Depends(get_pubsub),
) -> Response:
    affected_env_ids = []
    async with pool.acquire() as conn:
        project = await get_project_or_404(conn, project_key, auth)
        async with conn.transaction():
            deleted_row = await conn.fetchrow(
                """
                DELETE FROM flags
                WHERE project_id = $1 AND key = $2
                RETURNING id, key, flag_type, variations
                """,
                project["id"],
                flag_key,
            )
            if deleted_row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Flag '{flag_key}' not found",
                )

            envs = await conn.fetch(
                """
                UPDATE environments
                SET version = version + 1
                WHERE project_id = $1
                RETURNING id
                """,
                project["id"],
            )
            affected_env_ids = [e["id"] for e in envs]

            await record_audit_log(
                conn,
                project_id=project["id"],
                environment_id=None,
                actor_key_id=auth.key_id,
                actor_label=auth.actor_label,
                entity_type="flag",
                entity_key=flag_key,
                action="deleted",
                before_state={
                    "key": deleted_row["key"],
                    "flag_type": deleted_row["flag_type"],
                    "variations": deleted_row["variations"],
                },
                after_state=None,
            )

    for env_id in affected_env_ids:
        config = await store.refresh_environment(env_id)
        await pubsub.notify_change(env_id, config)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@sdk_router.get("/config", response_model=SdkConfigOut)
async def get_sdk_config(
    response: Response,
    version: int | None = Query(default=None, ge=1),
    if_none_match: str | None = Header(default=None),
    auth: AuthContext = Depends(sdk_rate_limited),
    store: ConfigStore = Depends(get_store),
) -> SdkConfigOut | Response:
    assert auth.environment_id is not None

    config = await store.get_environment_config(auth.environment_id)
    if config is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Environment not found",
        )

    current_version = config["version"]
    etag = f'"{current_version}"'
    client_version = _parse_client_version(version, if_none_match)
    if client_version is not None and client_version == current_version:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})

    response.headers["ETag"] = etag
    return SdkConfigOut(
        project_key=config["project_key"],
        environment_key=config["environment_key"],
        version=current_version,
        flags=[SdkFlagOut(**f) for f in config["flags"]],
    )
