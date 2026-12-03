"""Seed sample flags and verify multi-instance SSE propagation latency (<1s).

Usage:
    python load/seed_and_benchmark.py --base-url http://localhost:8080 \
        --admin-key ff_adm_dev_bootstrap_key_change_me
"""

import argparse
import asyncio
import json
import time

import httpx


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--admin-key", default="ff_adm_dev_bootstrap_key_change_me")
    args = parser.parse_args()

    admin_headers = {"Authorization": f"Bearer {args.admin_key}"}
    async with httpx.AsyncClient(base_url=args.base_url, timeout=10.0) as client:
        await client.post(
            "/projects",
            json={"key": "bench", "name": "Benchmark Project"},
            headers=admin_headers,
        )
        await client.post(
            "/projects/bench/environments",
            json={"key": "prod", "name": "Production"},
            headers=admin_headers,
        )
        key_resp = await client.post(
            "/projects/bench/keys",
            json={"name": "bench-sdk", "role": "sdk", "environment_key": "prod"},
            headers=admin_headers,
        )
        key_resp.raise_for_status()
        sdk_key = key_resp.json()["raw_key"]

        await client.post(
            "/projects/bench/flags",
            json={
                "key": "new-checkout-page",
                "name": "New Checkout Page",
                "flag_type": "boolean",
                "variations": [{"key": "on", "value": True}, {"key": "off", "value": False}],
                "off_variation": "off",
                "default_variation": "off",
            },
            headers=admin_headers,
        )
        await client.put(
            "/projects/bench/flags/new-checkout-page/environments/prod",
            json={
                "enabled": True,
                "off_variation": "off",
                "targets": {"on": ["beta-1"]},
                "rules": [
                    {
                        "id": "pune-rollout",
                        "clauses": [{"attribute": "city", "operator": "equals", "value": "Pune"}],
                        "rollout": [
                            {"variation": "on", "weight": 20_000},
                            {"variation": "off", "weight": 80_000},
                        ],
                    }
                ],
                "default_rule": {"variation": "off"},
            },
            headers=admin_headers,
        )

        # Measure SSE propagation across nginx-balanced instances.
        received = asyncio.Event()
        prop_latency_ms = None
        flip_started = 0.0

        async def listen_sse() -> None:
            nonlocal prop_latency_ms
            async with client.stream(
                "GET",
                "/sdk/stream",
                headers={"Authorization": f"Bearer {sdk_key}"},
                timeout=None,
            ) as resp:
                resp.raise_for_status()
                event_name = None
                async for line in resp.aiter_lines():
                    if line.startswith("event: "):
                        event_name = line.removeprefix("event: ").strip()
                    elif line.startswith("data: ") and event_name == "config":
                        data = json.loads(line.removeprefix("data: "))
                        if data["flags"][0]["default_rule"].get("variation") == "on":
                            prop_latency_ms = (time.perf_counter() - flip_started) * 1000.0
                            received.set()
                            return

        listener = asyncio.create_task(listen_sse())
        await asyncio.sleep(0.3)

        flip_started = time.perf_counter()
        await client.put(
            "/projects/bench/flags/new-checkout-page/environments/prod",
            json={
                "enabled": True,
                "off_variation": "off",
                "targets": {"on": ["beta-1"]},
                "rules": [],
                "default_rule": {"variation": "on"},
            },
            headers=admin_headers,
        )
        await asyncio.wait_for(received.wait(), timeout=5.0)
        await listener

        print(f"SDK_KEY={sdk_key}")
        print(f"SSE_PROPAGATION_MS={prop_latency_ms:.2f}")


if __name__ == "__main__":
    asyncio.run(main())
