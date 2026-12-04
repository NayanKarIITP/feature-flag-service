from app.limits import TokenBucketLimiter
from app.main import app
from tests.integration.conftest import BOOTSTRAP_KEY


def auth_headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def _setup(client, project="ops"):
    admin_h = auth_headers(BOOTSTRAP_KEY)
    await client.post("/projects", json={"key": project, "name": "Ops"}, headers=admin_h)
    for env in ("staging", "prod"):
        await client.post(
            f"/projects/{project}/environments", json={"key": env, "name": env}, headers=admin_h
        )
    sdk_key = (
        await client.post(
            f"/projects/{project}/keys",
            json={"name": "sdk", "role": "sdk", "environment_key": "prod"},
            headers=admin_h,
        )
    ).json()["raw_key"]
    return admin_h, sdk_key


def _bool_flag(key):
    return {
        "key": key,
        "name": key,
        "flag_type": "boolean",
        "variations": [{"key": "on", "value": True}, {"key": "off", "value": False}],
        "off_variation": "off",
        "default_variation": "on",
    }


def _env_body(enabled, variation="on", rules=None):
    return {
        "enabled": enabled,
        "off_variation": "off",
        "targets": {},
        "rules": rules or [],
        "default_rule": {"variation": variation},
    }


async def test_stale_flags_classifies_environments(client):
    admin_h, _ = await _setup(client)
    for key in ("done-rollout", "half-done", "still-testing"):
        await client.post("/projects/ops/flags", json=_bool_flag(key), headers=admin_h)

    for env in ("staging", "prod"):
        await client.put(
            f"/projects/ops/flags/done-rollout/environments/{env}", json=_env_body(True), headers=admin_h
        )
    await client.put(
        "/projects/ops/flags/half-done/environments/prod", json=_env_body(True), headers=admin_h
    )
    rule = {"id": "r1", "clauses": [{"attribute": "plan", "operator": "equals", "value": "pro"}], "variation": "on"}
    await client.put(
        "/projects/ops/flags/still-testing/environments/prod",
        json=_env_body(True, "off", rules=[rule]),
        headers=admin_h,
    )

    resp = await client.get("/projects/ops/flags/stale?days=0", headers=admin_h)
    assert resp.status_code == 200
    by_key = {f["key"]: f for f in resp.json()}
    assert set(by_key) == {"done-rollout", "half-done", "still-testing"}

    done = by_key["done-rollout"]
    assert done["removable"] is True
    assert [e["state"] for e in done["environments"]] == ["uniform", "uniform"]
    assert "'on'" in done["suggestion"]

    half = by_key["half-done"]  # staging off (serves 'off'), prod serves 'on'
    assert half["removable"] is False
    assert {e["environment_key"]: e["serving"] for e in half["environments"]} == {
        "staging": "off",
        "prod": "on",
    }
    assert by_key["still-testing"]["environments"][1]["state"] == "targeted"

    # Nothing has been unchanged for 30 days yet.
    assert (await client.get("/projects/ops/flags/stale", headers=admin_h)).json() == []
    # The literal path must not shadow real flag lookups.
    assert (await client.get("/projects/ops/flags/half-done", headers=admin_h)).status_code == 200


async def test_evaluate_rate_limited_per_sdk_key(client):
    admin_h, sdk_key = await _setup(client, project="rl")
    await client.post("/projects/rl/flags", json=_bool_flag("f"), headers=admin_h)
    app.state.rate_limiter = TokenBucketLimiter(rate_per_second=0.001, burst=2)
    try:
        codes = []
        for _ in range(3):
            r = await client.post("/evaluate", json={"key": "u"}, headers=auth_headers(sdk_key))
            codes.append(r.status_code)
        assert codes == [200, 200, 429]
        assert int(r.headers["retry-after"]) >= 1
        # /sdk/config shares the same per-key bucket.
        assert (await client.get("/sdk/config", headers=auth_headers(sdk_key))).status_code == 429
    finally:
        app.state.rate_limiter = None


async def test_metrics_endpoint_exposes_request_and_evaluation_counters(client):
    admin_h, sdk_key = await _setup(client, project="obs")
    await client.post("/projects/obs/flags", json=_bool_flag("m"), headers=admin_h)
    await client.post("/evaluate", json={"key": "u"}, headers=auth_headers(sdk_key))

    resp = await client.get("/metrics")
    assert resp.status_code == 200
    text = resp.text
    assert 'ff_http_requests_total{method="POST",route="/evaluate",status="200"}' in text
    assert 'ff_flag_evaluations_total{reason="OFF"}' in text
    assert "ff_sse_clients" in text
    assert resp.headers["x-request-id"]


async def test_admin_ui_is_served_and_root_redirects(client):
    root = await client.get("/")
    assert root.status_code == 307
    assert root.headers["location"] == "/ui/"
    ui = await client.get("/ui/")
    assert ui.status_code == 200
    assert "text/html" in ui.headers["content-type"]
    assert "<title>Feature Flags Admin</title>" in ui.text


async def test_admin_playground_evaluate_explains_any_environment(client):
    admin_h, sdk_key = await _setup(client, project="play")
    await client.post("/projects/play/flags", json=_bool_flag("beta"), headers=admin_h)
    rule = {"id": "pro", "clauses": [{"attribute": "plan", "operator": "equals", "value": "pro"}], "variation": "on"}
    await client.put(
        "/projects/play/flags/beta/environments/staging",
        json=_env_body(True, "off", rules=[rule]),
        headers=admin_h,
    )

    resp = await client.post(
        "/projects/play/environments/staging/evaluate",
        json={"key": "u1", "attributes": {"plan": "pro"}},
        headers=admin_h,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["environment_key"] == "staging"
    assert body["flags"]["beta"] == {"variation": "on", "value": True, "reason": "RULE_MATCH:pro"}

    # prod is still off for the same user
    prod = await client.post(
        "/projects/play/environments/prod/evaluate", json={"key": "u1", "attributes": {"plan": "pro"}}, headers=admin_h
    )
    assert prod.json()["flags"]["beta"]["reason"] == "OFF"

    # SDK keys cannot use the admin playground; unknown environments 404
    assert (
        await client.post("/projects/play/environments/prod/evaluate", json={"key": "u"}, headers=auth_headers(sdk_key))
    ).status_code == 403
    assert (
        await client.post("/projects/play/environments/nope/evaluate", json={"key": "u"}, headers=admin_h)
    ).status_code == 404
