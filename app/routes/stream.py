import asyncio
import json
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from app.auth import AuthContext, require_sdk
from app.pubsub import StreamHub, get_hub
from app.store import ConfigStore, get_store

router = APIRouter(prefix="/sdk", tags=["sdk"])

HEARTBEAT_INTERVAL_SECONDS = 15.0


def format_sse_event(event: str, data: dict[str, Any], event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data)}")
    return "\n".join(lines) + "\n\n"


@router.get("/stream")
async def stream_sdk_config(
    request: Request,
    since_version: int | None = Query(default=None, ge=0),
    last_event_id: str | None = Header(default=None),
    auth: AuthContext = Depends(require_sdk),
    store: ConfigStore = Depends(get_store),
    hub: StreamHub = Depends(get_hub),
) -> StreamingResponse:
    assert auth.environment_id is not None
    env_id = auth.environment_id

    client_version = since_version
    if client_version is None and last_event_id and last_event_id.strip().isdigit():
        client_version = int(last_event_id.strip())

    initial_config = await store.get_environment_config(env_id)
    if initial_config is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Environment not found",
        )

    queue = hub.subscribe(env_id)

    async def event_generator() -> AsyncIterator[str]:
        last_sent_version = client_version if client_version is not None else -1
        try:
            if initial_config["version"] > last_sent_version:
                last_sent_version = initial_config["version"]
                yield format_sse_event("config", initial_config, event_id=last_sent_version)
            else:
                yield format_sse_event(
                    "connected",
                    {"version": initial_config["version"]},
                    event_id=initial_config["version"],
                )

            while True:
                if await request.is_disconnected():
                    break
                try:
                    config = await asyncio.wait_for(
                        queue.get(),
                        timeout=HEARTBEAT_INTERVAL_SECONDS,
                    )
                    if config["version"] > last_sent_version:
                        last_sent_version = config["version"]
                        yield format_sse_event("config", config, event_id=last_sent_version)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            hub.unsubscribe(env_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
