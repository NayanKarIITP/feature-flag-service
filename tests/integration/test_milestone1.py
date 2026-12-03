from tests.integration.conftest import BOOTSTRAP_KEY


def auth_headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_health_endpoint(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["postgres"] == "ok"
    assert "instance_id" in body


async def test_auth_boundaries_and_key_revocation(client):
    # Unauthenticated request fails with 401.
    resp = await client.get("/projects")
    assert resp.status_code == 401

    # Create project and environment with bootstrap admin key.
    resp = await client.post(
        "/projects",
        json={"key": "shop", "name": "Shop App"},
        headers=auth_headers(BOOTSTRAP_KEY),
    )
    assert resp.status_code == 201

    resp = await client.post(
        "/projects/shop/environments",
        json={"key": "prod", "name": "Production"},
        headers=auth_headers(BOOTSTRAP_KEY),
    )
    assert resp.status_code == 201
    assert resp.json()["version"] == 1

    # Issue a read-only SDK key scoped to prod.
    resp = await client.post(
        "/projects/shop/keys",
        json={"name": "prod-backend", "role": "sdk", "environment_key": "prod"},
        headers=auth_headers(BOOTSTRAP_KEY),
    )
    assert resp.status_code == 201
    key_data = resp.json()
    sdk_key = key_data["raw_key"]
    assert sdk_key.startswith("ff_sdk_")

    # SDK key cannot call admin routes (403) and admin key cannot call /sdk/config (403).
    resp = await client.get("/projects", headers=auth_headers(sdk_key))
    assert resp.status_code == 403

    resp = await client.get("/sdk/config", headers=auth_headers(BOOTSTRAP_KEY))
    assert resp.status_code == 403

    # SDK key can fetch its environment config.
    resp = await client.get("/sdk/config", headers=auth_headers(sdk_key))
    assert resp.status_code == 200
    assert resp.json() == {
        "project_key": "shop",
        "environment_key": "prod",
        "version": 1,
        "flags": [],
    }

    # Revoking the SDK key immediately blocks it with 401.
    resp = await client.delete(
        f"/projects/shop/keys/{key_data['id']}",
        headers=auth_headers(BOOTSTRAP_KEY),
    )
    assert resp.status_code == 204

    resp = await client.get("/sdk/config", headers=auth_headers(sdk_key))
    assert resp.status_code == 401


async def test_flag_crud_and_per_environment_isolation(client):
    headers = auth_headers(BOOTSTRAP_KEY)

    await client.post("/projects", json={"key": "checkout", "name": "Checkout"}, headers=headers)
    await client.post(
        "/projects/checkout/environments",
        json={"key": "dev", "name": "Development"},
        headers=headers,
    )
    await client.post(
        "/projects/checkout/environments",
        json={"key": "prod", "name": "Production"},
        headers=headers,
    )

    # Create a multivariate JSON flag; both environments get default disabled configs.
    resp = await client.post(
        "/projects/checkout/flags",
        json={
            "key": "checkout-banner",
            "name": "Checkout Banner",
            "flag_type": "json",
            "variations": [
                {"key": "control", "value": {"theme": "light"}},
                {"key": "experiment", "value": {"theme": "dark", "badge": "fast"}},
            ],
            "off_variation": "control",
            "default_variation": "control",
        },
        headers=headers,
    )
    assert resp.status_code == 201
    flag = resp.json()
    assert len(flag["environments"]) == 2
    assert all(env["enabled"] is False for env in flag["environments"])

    # Enable with targeting and rollout in dev only; prod stays disabled.
    resp = await client.put(
        "/projects/checkout/flags/checkout-banner/environments/dev",
        json={
            "enabled": True,
            "off_variation": "control",
            "targets": {"experiment": ["user-beta-1"]},
            "rules": [
                {
                    "id": "city-rollout",
                    "clauses": [{"attribute": "city", "operator": "equals", "value": "Pune"}],
                    "rollout": [
                        {"variation": "experiment", "weight": 20_000},
                        {"variation": "control", "weight": 80_000},
                    ],
                }
            ],
            "default_rule": {"variation": "control"},
        },
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["enabled"] is True

    # Issue SDK keys for dev and prod and verify environment isolation.
    dev_key = (
        await client.post(
            "/projects/checkout/keys",
            json={"name": "dev-sdk", "role": "sdk", "environment_key": "dev"},
            headers=headers,
        )
    ).json()["raw_key"]
    prod_key = (
        await client.post(
            "/projects/checkout/keys",
            json={"name": "prod-sdk", "role": "sdk", "environment_key": "prod"},
            headers=headers,
        )
    ).json()["raw_key"]

    dev_cfg = (await client.get("/sdk/config", headers=auth_headers(dev_key))).json()
    prod_cfg = (await client.get("/sdk/config", headers=auth_headers(prod_key))).json()

    assert dev_cfg["flags"][0]["enabled"] is True
    assert dev_cfg["flags"][0]["targets"] == {"experiment": ["user-beta-1"]}
    assert prod_cfg["flags"][0]["enabled"] is False
    assert prod_cfg["flags"][0]["targets"] == {}

    # Adding a new environment later backfills existing flags as disabled.
    resp = await client.post(
        "/projects/checkout/environments",
        json={"key": "staging", "name": "Staging"},
        headers=headers,
    )
    assert resp.status_code == 201

    fetched = (
        await client.get("/projects/checkout/flags/checkout-banner", headers=headers)
    ).json()
    assert [e["environment_key"] for e in fetched["environments"]] == ["dev", "prod", "staging"]
    assert fetched["environments"][2]["enabled"] is False
