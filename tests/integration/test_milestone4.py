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
    two_events = asyncio.Event()
    disconnect = asyncio.Event()
    status_codes: list[int] = []

    # httpx's ASGITransport buffers the whole response body before returning,
    # so an endless SSE stream can't be consumed through it. Drive the ASGI app
    # directly instead, parsing body chunks as they are sent.
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/sdk/stream",
        "raw_path": b"/sdk/stream",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"test"),
            (b"authorization", f"Bearer {sdk_key}".encode()),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    buffer = ""

    async def send(message):
        nonlocal buffer
        if message["type"] == "http.response.start":
            status_codes.append(message["status"])
        elif message["type"] == "http.response.body":
            buffer += message.get("body", b"").decode()
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                lines = block.split("\n")
                if "event: config" in lines:
                    data = next(l for l in lines if l.startswith("data: "))
                    events.append(json.loads(data.removeprefix("data: ")))
                    if len(events) >= 2:
                        two_events.set()

    consumer = asyncio.create_task(app(scope, receive, send))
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

    try:
        await asyncio.wait_for(two_events.wait(), timeout=3.0)
    finally:
        disconnect.set()
        await asyncio.wait_for(consumer, timeout=3.0)
    assert status_codes == [200]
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
