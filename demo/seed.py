"""Seed the "demo-shop" project used by the storefront demo.

Idempotent: re-running never overwrites flags you have changed in the dashboard.
Environment rules are only written when a flag is created for the first time.

Usage (from the repo root):
    python -m demo.seed --base-url http://localhost:8080
"""

import argparse
import os
import time
from typing import Any

import httpx

PROJECT = {"key": "demo-shop", "name": "Brewline Coffee (demo)"}
ENVIRONMENTS = [("dev", "Development"), ("staging", "Staging"), ("prod", "Production")]
STOREFRONT_KEY_NAME = "demo-storefront"

BOOL = [{"key": "on", "value": True}, {"key": "off", "value": False}]


def _rule(rule_id: str, attribute: str, operator: str, value: Any, serve: str) -> dict:
    return {
        "id": rule_id,
        "clauses": [{"attribute": attribute, "operator": operator, "value": value}],
        "variation": serve,
    }


def _env(enabled: bool, off: str, default: dict, rules=None, targets=None) -> dict:
    return {
        "enabled": enabled,
        "off_variation": off,
        "targets": targets or {},
        "rules": rules or [],
        "default_rule": default,
    }


# Each flag: definition + per-environment config applied only on first creation.
FLAGS: list[dict[str, Any]] = [
    {
        "flag": {
            "key": "new-checkout-page",
            "name": "One-page checkout",
            "description": "Replaces the 3-step checkout with a single page",
            "flag_type": "boolean",
            "variations": BOOL,
            "off_variation": "off",
            "default_variation": "off",
        },
        "envs": {
            "dev": _env(True, "off", {"variation": "on"}),
            "staging": _env(True, "off", {"variation": "on"}),
            "prod": _env(
                True,
                "off",
                {"rollout": [{"variation": "on", "weight": 20_000}, {"variation": "off", "weight": 80_000}]},
                rules=[_rule("pune-pilot", "city", "equals", "Pune", "on")],
                targets={"on": ["beta-tester"]},
            ),
        },
    },
    {
        "flag": {
            "key": "checkout-banner",
            "name": "Checkout banner",
            "description": "Promotional banner above the cart",
            "flag_type": "json",
            "variations": [
                {"key": "none", "value": {"show": False}},
                {
                    "key": "holiday",
                    "value": {"show": True, "tone": "festive", "text": "Holiday blend is back: 20% off this week"},
                },
                {
                    "key": "free-shipping",
                    "value": {"show": True, "tone": "info", "text": "Free shipping on every order for pro members"},
                },
            ],
            "off_variation": "none",
            "default_variation": "holiday",
        },
        "envs": {
            "dev": _env(True, "none", {"variation": "holiday"}),
            "staging": _env(True, "none", {"variation": "holiday"}),
            "prod": _env(
                True,
                "none",
                {"variation": "holiday"},
                rules=[_rule("pro-members", "plan", "in", ["pro", "enterprise"], "free-shipping")],
            ),
        },
    },
    {
        "flag": {
            "key": "one-tap-pay",
            "name": "Pay in one tap",
            "description": "Saved-card express payment button",
            "flag_type": "boolean",
            "variations": BOOL,
            "off_variation": "off",
            "default_variation": "off",
        },
        "envs": {
            "dev": _env(True, "off", {"variation": "on"}),
            "staging": _env(True, "off", {"variation": "off"}, rules=[_rule("paid-plans", "plan", "in", ["pro", "enterprise"], "on")]),
            "prod": _env(True, "off", {"variation": "off"}, rules=[_rule("paid-plans", "plan", "in", ["pro", "enterprise"], "on")]),
        },
    },
    {
        "flag": {
            "key": "recommendations",
            "name": "Recommendations model",
            "description": "Which product suggestions appear under the cart",
            "flag_type": "string",
            "variations": [
                {"key": "bestsellers", "value": "bestsellers"},
                {"key": "personalized", "value": "personalized"},
            ],
            "off_variation": "bestsellers",
            "default_variation": "bestsellers",
        },
        "envs": {
            "dev": _env(True, "bestsellers", {"variation": "personalized"}),
            "staging": _env(True, "bestsellers", {"variation": "personalized"}),
            "prod": _env(
                True,
                "bestsellers",
                {"rollout": [{"variation": "personalized", "weight": 50_000}, {"variation": "bestsellers", "weight": 50_000}]},
            ),
        },
    },
    {
        "flag": {
            "key": "dark-theme",
            "name": "Dark theme",
            "description": "Night-roast colour scheme for the storefront",
            "flag_type": "boolean",
            "variations": BOOL,
            "off_variation": "off",
            "default_variation": "on",
        },
        "envs": {
            "dev": _env(True, "off", {"variation": "on"}),
            "staging": _env(False, "off", {"variation": "on"}),
            "prod": _env(False, "off", {"variation": "on"}),
        },
    },
]


def wait_for_api(client: httpx.Client, timeout: float = 300.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = client.get("/projects")
            if resp.status_code == 200:
                return
            last_error = RuntimeError(f"/projects returned {resp.status_code}")
        except httpx.HTTPError as exc:
            last_error = exc
        time.sleep(2.0)
    raise RuntimeError(f"Flag API not ready after {timeout:.0f}s: {last_error}")


def _ok(resp: httpx.Response, *allowed: int) -> httpx.Response:
    if resp.status_code not in allowed:
        raise RuntimeError(f"{resp.request.method} {resp.request.url.path} -> {resp.status_code}: {resp.text}")
    return resp


def seed(base_url: str, admin_key: str, sdk_env: str = "prod") -> str:
    """Create the demo project if needed and return a fresh SDK key for `sdk_env`."""
    with httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {admin_key}"}, timeout=10) as c:
        wait_for_api(c)
        p = PROJECT["key"]
        _ok(c.post("/projects", json=PROJECT), 201, 409)
        for key, name in ENVIRONMENTS:
            _ok(c.post(f"/projects/{p}/environments", json={"key": key, "name": name}), 201, 409)

        for item in FLAGS:
            created = _ok(c.post(f"/projects/{p}/flags", json=item["flag"]), 201, 409).status_code == 201
            if created:
                for env_key, cfg in item["envs"].items():
                    _ok(c.put(f"/projects/{p}/flags/{item['flag']['key']}/environments/{env_key}", json=cfg), 200)

        # Rotate the storefront key: revoke old ones, issue a new one.
        for key in _ok(c.get(f"/projects/{p}/keys"), 200).json():
            if key["name"] == STOREFRONT_KEY_NAME and key["revoked_at"] is None:
                _ok(c.delete(f"/projects/{p}/keys/{key['id']}"), 204)
        created_key = _ok(
            c.post(
                f"/projects/{p}/keys",
                json={"name": STOREFRONT_KEY_NAME, "role": "sdk", "environment_key": sdk_env},
            ),
            201,
        ).json()
        return created_key["raw_key"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=os.getenv("FLAG_SERVER_URL", "http://localhost:8080"))
    parser.add_argument(
        "--admin-key",
        default=os.getenv("FLAG_ADMIN_KEY", "ff_adm_dev_bootstrap_key_change_me"),
    )
    parser.add_argument("--env", default="prod", help="Environment the printed SDK key reads")
    args = parser.parse_args()
    sdk_key = seed(args.base_url, args.admin_key, args.env)
    print(f"Seeded project '{PROJECT['key']}' ({len(FLAGS)} flags, environments: dev, staging, prod)")
    print(f"SDK_KEY={sdk_key}")


if __name__ == "__main__":
    main()
