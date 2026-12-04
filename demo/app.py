"""Brewline Coffee: a demo storefront whose features are driven by feature flags.

Every flag is evaluated locally by the Python SDK (no network call per check).
Open the dashboard, change a flag, and the storefront updates within a second;
stop every API instance and it keeps working from the last known config.

Environment:
    FLAG_SERVER_URL   flag service base URL (default http://localhost:8080)
    FLAG_SERVER_HOST  alternative: public hostname only, served over https (used on Render)
    FLAG_SDK_KEY      SDK key; if empty, the app seeds the demo project itself
    FLAG_ADMIN_KEY    admin key used only for that self-seeding
    DASHBOARD_URL     link shown in the page (default <FLAG_SERVER_URL>/ui/)
"""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse

from feature_flags import FeatureFlagClient

# On Render the API's public hostname arrives as FLAG_SERVER_HOST (no scheme).
_FLAG_SERVER_HOST = os.getenv("FLAG_SERVER_HOST", "")
_DEFAULT_SERVER = f"https://{_FLAG_SERVER_HOST}" if _FLAG_SERVER_HOST else "http://localhost:8080"
FLAG_SERVER_URL = os.getenv("FLAG_SERVER_URL", _DEFAULT_SERVER).rstrip("/")
SDK_KEY = os.getenv("FLAG_SDK_KEY", "")
ADMIN_KEY = os.getenv("FLAG_ADMIN_KEY", "ff_adm_dev_bootstrap_key_change_me")
DASHBOARD_URL = os.getenv("DASHBOARD_URL", f"{FLAG_SERVER_URL}/ui/")
STATIC = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    sdk_key = SDK_KEY
    if not sdk_key:
        from demo.seed import seed

        sdk_key = await asyncio.to_thread(seed, FLAG_SERVER_URL, ADMIN_KEY, "prod")
    client = FeatureFlagClient(base_url=FLAG_SERVER_URL, sdk_key=sdk_key)
    await client.start()
    app.state.flags = client
    try:
        yield
    finally:
        await client.close()


app = FastAPI(title="Brewline Coffee demo storefront", lifespan=lifespan)


@app.get("/", include_in_schema=False)
async def storefront() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/state")
async def state(
    user_id: str = Query(default="guest-4821", max_length=128),
    city: str | None = Query(default=None, max_length=64),
    plan: str = Query(default="free", max_length=32),
) -> dict:
    """Everything the storefront needs: flag values with reasons, plus SDK health."""
    client: FeatureFlagClient = app.state.flags
    attrs: dict[str, str] = {"plan": plan}
    if city:
        attrs["city"] = city
    return {
        "user": {"key": user_id, "attributes": attrs},
        "sdk": client.status(),
        "dashboard_url": DASHBOARD_URL,
        "flags": client.explain_all(user_id, attrs),
    }


@app.get("/checkout")
async def checkout(
    user_id: str = Query(default="user-1"),
    city: str | None = Query(default=None),
    plan: str = Query(default="free"),
) -> dict:
    """Minimal JSON example of SDK usage (kept for the README and API users)."""
    client: FeatureFlagClient = app.state.flags
    attrs = {"plan": plan}
    if city:
        attrs["city"] = city
    return {
        "user_id": user_id,
        "config_version": client.version,
        "new_checkout_page": client.bool_variation(
            "new-checkout-page", user_key=user_id, attributes=attrs, default=False
        ),
        "checkout_banner": client.variation(
            "checkout-banner", user_key=user_id, attributes=attrs, default={"show": False}
        ),
    }
