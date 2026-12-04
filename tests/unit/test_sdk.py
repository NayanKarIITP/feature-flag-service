import asyncio
import json

import httpx

from feature_flags import FeatureFlagClient


def _sample_config(version: int, enabled: bool) -> dict:
    return {
        "project_key": "shop",
        "environment_key": "prod",
        "version": version,
        "flags": [
            {
                "key": "new-checkout",
                "flag_type": "boolean",
                "variations": [
                    {"key": "on", "value": True},
                    {"key": "off", "value": False},
                ],
                "enabled": enabled,
                "off_variation": "off",
                "targets": {"on": ["beta-user"]},
                "rules": [],
                "default_rule": {"variation": "on"},
            }
        ],
    }


async def test_sdk_serves_code_default_when_server_unreachable_at_startup():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("server down", request=request)

    client = FeatureFlagClient(
        "http://flags.local",
        "ff_sdk_dummy",
        initial_backoff=0.05,
        transport=httpx.MockTransport(handler),
    )
    await client.start()
    try:
        assert client.is_initialized is False
        assert client.bool_variation("new-checkout", "u-1", default=False) is False
        assert client.variation("missing-flag", "u-1", default="fallback") == "fallback"
        assert client.connection_state == "offline"
        assert client.status()["initialized"] is False
    finally:
        await client.close()


async def test_sdk_receives_sse_update_and_retains_last_known_config_on_outage():
    server_down = False
    updates: list[int] = []

    class _SSEStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'id: 1\nevent: config\ndata: ' + json.dumps(_sample_config(1, False)).encode() + b"\n\n"
            await asyncio.sleep(0.05)
            yield b'id: 2\nevent: config\ndata: ' + json.dumps(_sample_config(2, True)).encode() + b"\n\n"
            await asyncio.sleep(0.2)

    def handler(request: httpx.Request) -> httpx.Response:
        if server_down:
            raise httpx.ConnectError("outage", request=request)
        if request.url.path == "/sdk/config":
            if request.url.params.get("version") == "1":
                return httpx.Response(304)
            return httpx.Response(200, json=_sample_config(1, False))
        if request.url.path == "/sdk/stream":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_SSEStream(),
            )
        return httpx.Response(404)

    client = FeatureFlagClient(
        "http://flags.local",
        "ff_sdk_dummy",
        initial_backoff=0.05,
        max_backoff=0.1,
        on_update=lambda cfg: updates.append(cfg["version"]),
        transport=httpx.MockTransport(handler),
    )
    await client.start()
    try:
        assert client.version == 1
        assert client.bool_variation("new-checkout", "regular-user", default=True) is False

        # Wait for SSE event version 2.
        for _ in range(30):
            if client.version == 2:
                break
            await asyncio.sleep(0.02)

        assert client.version == 2
        assert client.bool_variation("new-checkout", "regular-user", default=False) is True
        assert updates == [1, 2]
        assert client.connection_state == "streaming"
        assert client.explain_all("beta-user")["new-checkout"] == {
            "value": True,
            "variation": "on",
            "reason": "TARGET_MATCH",
        }

        # Even if the server goes completely down, SDK keeps serving version 2.
        server_down = True
        await asyncio.sleep(0.15)
        assert client.bool_variation("new-checkout", "regular-user", default=False) is True
        assert client.bool_variation("new-checkout", "beta-user", default=False) is True
        # Once the open stream ends and reconnects fail, the SDK reports offline
        # while still serving the last known config.
        for _ in range(40):
            if client.connection_state == "offline":
                break
            await asyncio.sleep(0.02)
        assert client.connection_state == "offline"
        assert client.status()["version"] == 2
        assert client.bool_variation("new-checkout", "regular-user", default=False) is True
    finally:
        await client.close()


async def test_sdk_falls_back_to_polling_when_sse_unavailable():
    current_version = 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sdk/stream":
            return httpx.Response(503)
        if request.url.path == "/sdk/config":
            client_v = request.url.params.get("version")
            if client_v == str(current_version):
                return httpx.Response(304)
            return httpx.Response(200, json=_sample_config(current_version, current_version >= 2))
        return httpx.Response(404)

    client = FeatureFlagClient(
        "http://flags.local",
        "ff_sdk_dummy",
        initial_backoff=0.03,
        max_backoff=0.05,
        transport=httpx.MockTransport(handler),
    )
    await client.start()
    try:
        assert client.version == 1
        assert client.bool_variation("new-checkout", "u-1", default=True) is False

        # Flip server config to version 2 while SSE is 503; polling fallback picks it up.
        current_version = 2
        for _ in range(30):
            if client.version == 2:
                break
            await asyncio.sleep(0.02)

        assert client.version == 2
        assert client.bool_variation("new-checkout", "u-1", default=False) is True
    finally:
        await client.close()
