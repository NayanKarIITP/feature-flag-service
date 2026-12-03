from tests.integration.conftest import BOOTSTRAP_KEY


def auth_headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_post_evaluate_endpoint(client):
    admin_h = auth_headers(BOOTSTRAP_KEY)
    await client.post("/projects", json={"key": "web", "name": "Web"}, headers=admin_h)
    await client.post(
        "/projects/web/environments",
        json={"key": "prod", "name": "Prod"},
        headers=admin_h,
    )
    sdk_key = (
        await client.post(
            "/projects/web/keys",
            json={"name": "web-sdk", "role": "sdk", "environment_key": "prod"},
            headers=admin_h,
        )
    ).json()["raw_key"]

    await client.post(
        "/projects/web/flags",
        json={
            "key": "banner-text",
            "name": "Banner Text",
            "flag_type": "string",
            "variations": [
                {"key": "old", "value": "Welcome"},
                {"key": "vip", "value": "VIP Access"},
            ],
            "off_variation": "old",
            "default_variation": "old",
        },
        headers=admin_h,
    )
    await client.put(
        "/projects/web/flags/banner-text/environments/prod",
        json={
            "enabled": True,
            "off_variation": "old",
            "targets": {"vip": ["u-vip"]},
            "rules": [
                {
                    "id": "pune-rule",
                    "clauses": [{"attribute": "city", "operator": "equals", "value": "Pune"}],
                    "variation": "vip",
                }
            ],
            "default_rule": {"variation": "old"},
        },
        headers=admin_h,
    )

    resp = await client.post(
        "/evaluate",
        json={"key": "u-123", "attributes": {"city": "Pune"}},
        headers=auth_headers(sdk_key),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["project_key"] == "web"
    assert body["environment_key"] == "prod"
    assert body["flags"]["banner-text"] == {
        "variation": "vip",
        "value": "VIP Access",
        "reason": "RULE_MATCH:pune-rule",
    }
