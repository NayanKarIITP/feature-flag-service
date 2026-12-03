import pytest

from tests.integration.conftest import BOOTSTRAP_KEY


def auth_headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_version_bumping_304_and_audit_logs(client):
    admin_h = auth_headers(BOOTSTRAP_KEY)
    await client.post("/projects", json={"key": "billing", "name": "Billing"}, headers=admin_h)
    await client.post(
        "/projects/billing/environments",
        json={"key": "prod", "name": "Production"},
        headers=admin_h,
    )
    sdk_key = (
        await client.post(
            "/projects/billing/keys",
            json={"name": "billing-sdk", "role": "sdk", "environment_key": "prod"},
            headers=admin_h,
        )
    ).json()["raw_key"]

    # Initial config is version 1.
    r1 = await client.get("/sdk/config", headers=auth_headers(sdk_key))
    assert r1.status_code == 200
    assert r1.json()["version"] == 1
    assert r1.headers["ETag"] == '"1"'

    # Matching version returns 304 Not Modified.
    r_not_mod = await client.get("/sdk/config?version=1", headers=auth_headers(sdk_key))
    assert r_not_mod.status_code == 304

    r_etag = await client.get(
        "/sdk/config",
        headers={**auth_headers(sdk_key), "If-None-Match": '"1"'},
    )
    assert r_etag.status_code == 304

    # Creating a flag bumps version -> 2.
    await client.post(
        "/projects/billing/flags",
        json={
            "key": "invoice-pdf",
            "name": "Invoice PDF",
            "flag_type": "boolean",
            "variations": [{"key": "on", "value": True}, {"key": "off", "value": False}],
            "off_variation": "off",
            "default_variation": "off",
        },
        headers=admin_h,
    )

    r2 = await client.get("/sdk/config?version=1", headers=auth_headers(sdk_key))
    assert r2.status_code == 200
    assert r2.json()["version"] == 2

    # Updating the flag environment bumps version -> 3 and records before/after audit log.
    await client.put(
        "/projects/billing/flags/invoice-pdf/environments/prod",
        json={
            "enabled": True,
            "off_variation": "off",
            "targets": {},
            "rules": [],
            "default_rule": {"variation": "on"},
        },
        headers=admin_h,
    )

    r3 = await client.get("/sdk/config", headers=auth_headers(sdk_key))
    assert r3.status_code == 200
    assert r3.json()["version"] == 3

    logs = (await client.get("/projects/billing/audit-logs", headers=admin_h)).json()
    assert len(logs) >= 4
    latest = logs[0]
    assert latest["entity_type"] == "flag_environment"
    assert latest["entity_key"] == "invoice-pdf@prod"
    assert latest["action"] == "updated"
    assert latest["before_state"]["enabled"] is False
    assert latest["after_state"]["enabled"] is True


async def test_redis_cache_populated_on_read(client, redis_client):
    if redis_client is None:
        pytest.skip("Redis unavailable")

    admin_h = auth_headers(BOOTSTRAP_KEY)
    await client.post("/projects", json={"key": "cacheapp", "name": "Cache App"}, headers=admin_h)
    env_id = (
        await client.post(
            "/projects/cacheapp/environments",
            json={"key": "prod", "name": "Prod"},
            headers=admin_h,
        )
    ).json()["id"]
    sdk_key = (
        await client.post(
            "/projects/cacheapp/keys",
            json={"name": "sdk", "role": "sdk", "environment_key": "prod"},
            headers=admin_h,
        )
    ).json()["raw_key"]

    await client.get("/sdk/config", headers=auth_headers(sdk_key))
    assert await redis_client.get(f"env_config:{env_id}") is not None
