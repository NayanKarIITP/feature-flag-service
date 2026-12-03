import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query

from feature_flags import FeatureFlagClient

FLAG_SERVER_URL = os.getenv("FLAG_SERVER_URL", "http://localhost:8080")
SDK_KEY = os.getenv("FLAG_SDK_KEY", "")


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = FeatureFlagClient(base_url=FLAG_SERVER_URL, sdk_key=SDK_KEY)
    await client.start()
    app.state.flags = client
    try:
        yield
    finally:
        await client.close()


app = FastAPI(title="Checkout Demo App", lifespan=lifespan)


@app.get("/checkout")
async def checkout(
    user_id: str = Query(default="user-1"),
    city: str | None = Query(default=None),
    plan: str = Query(default="free"),
) -> dict:
    client: FeatureFlagClient = app.state.flags
    attrs = {"plan": plan}
    if city:
        attrs["city"] = city

    new_checkout = client.bool_variation(
        "new-checkout-page",
        user_key=user_id,
        attributes=attrs,
        default=False,
    )
    banner = client.variation(
        "checkout-banner",
        user_key=user_id,
        attributes=attrs,
        default={"theme": "light"},
    )
    return {
        "user_id": user_id,
        "config_version": client.version,
        "new_checkout_page": new_checkout,
        "checkout_banner": banner,
    }
