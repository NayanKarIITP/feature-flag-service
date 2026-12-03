import asyncio
import json

import pytest

from app.main import app
from tests.integration.conftest import BOOTSTRAP_KEY


def auth_headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_sse_stream_receives_initial_and_live_updates(client):
    admin_h = auth_headers(BOOTSTRAP_KEY)
    await client.post("/projects", json={"key": "liveapp", "name": "Live App"}, headers=admin_h)
    await client.post(
        "/projects/liveapp/environments",
        json={"key": "prod", "name": "Prod"},
        headers=admin_h,
    )
    sdk_key = (
        await client.post(
            "/projects/liveapp/keys",
            json={"name": "live-sdk", "role": "sdk", "environment_key": "prod"},
            headers=admin_h,
        )
    ).json()["raw_key"]

    await client.post(
        "/projects/liveapp/flags",
        json={
            "key": "checkout-v2",
            "name": "Checkout v2",
            "flag_type": "boolean",
            "variations": [{"key": "on", "value": True}, {"key": "off", "value": False}],
            "off_variation": "off",
            "default_variation": "off",
        },
        headers=admin_h,
    )

    events: list[dict] = []

    async def _consume_sse():
        async with client.stream("GET", "/sdk/stream", headers=auth_headers(sdk_key)) as resp:
            assert resp.status_code == 200
            current_event = None
            async for line in resp.aiter_lines():
                if line.startswith("event: "):
                    current_event = line.removeprefix("event: ").strip()
                elif line.startswith("data: ") and current_event == "config":
                    events.append(json.loads(line.removeprefix("data: ")))
                    if len(events) >= 2:
                        break

    consumer = asyncio.create_task(_consume_sse())
    await asyncio.sleep(0.15)

    await client.put(
        "/projects/liveapp/flags/checkout-v2/environments/prod",
        json={
            "enabled": True,
            "off_variation": "off",
            "targets": {},
            "rules": [],
            "default_rule": {"variation": "on"},
        },
        headers=admin_h,
    )

    await asyncio.wait_for(consumer, timeout=3.0)
    assert len(events) == 2
    assert events[0]["flags"][0]["enabled"] is False
    assert events[1]["flags"][0]["enabled"] is True
    assert events[1]["version"] > events[0]["version"]


async def test_redis_pubsub_propagates_to_second_listener(client, redis_client):
    if redis_client is None:
        pytest.skip("Redis unavailable")

    admin_h = auth_headers(BOOTSTRAP_KEY)
    await client.post("/projects", json={"key": "mesh", "name": "Mesh"}, headers=admin_h)
    env = (
        await client.post(
            "/projects/mesh/environments",
            json={"key": "prod", "name": "Prod"},
            headers=admin_h,
        )
    ).json()

    pubsub = redis_client.pubsub()
    await pubsub.psubscribe("flag_updates:*")
    try:
        # Drain subscribe ack
        await pubsub.get_message(timeout=1.0)

        await client.post(
            "/projects/mesh/flags",
            json={
                "key": "mesh-flag",
                "name": "Mesh Flag",
                "flag_type": "boolean",
                "variations": [{"key": "on", "value": True}, {"key": "off", "value": False}],
                "off_variation": "off",
                "default_variation": "on",
            },
            headers=admin_h,
        )

        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=2.0)
        assert msg is not None
        payload = json.loads(msg["data"])
        assert payload["environment_id"] == env["id"]
        assert payload["version"] == 2
    finally:
        await pubsub.aclose()
        _ = app
