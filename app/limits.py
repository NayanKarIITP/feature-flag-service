"""Per-key rate limiting and request body size limits."""

import json
import math
import time
from collections import OrderedDict

from fastapi import Depends, HTTPException, Request, status
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.auth import AuthContext, require_sdk
from app.observability import RATE_LIMITED


class TokenBucketLimiter:
    """In-memory token bucket per key.

    Limits are per API instance: behind nginx with N instances the effective
    ceiling for one key is roughly N x rate. That is intentional - it protects
    each instance from a single noisy SDK key without a Redis round-trip on the
    hot path, and keeps working when Redis is down.
    """

    def __init__(self, rate_per_second: float, burst: int, max_keys: int = 10_000) -> None:
        if rate_per_second <= 0 or burst <= 0:
            raise ValueError("rate_per_second and burst must be positive")
        self.rate = rate_per_second
        self.burst = float(burst)
        self.max_keys = max_keys
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def acquire(self, key: str, now: float | None = None) -> float:
        """Take one token. Returns 0.0 if allowed, else seconds until a token frees up."""
        now = time.monotonic() if now is None else now
        tokens, last = self._buckets.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens >= 1.0:
            self._buckets[key] = (tokens - 1.0, now)
            self._buckets.move_to_end(key)
            self._evict()
            return 0.0
        self._buckets[key] = (tokens, now)
        self._buckets.move_to_end(key)
        self._evict()
        return (1.0 - tokens) / self.rate

    def _evict(self) -> None:
        while len(self._buckets) > self.max_keys:
            self._buckets.popitem(last=False)


async def sdk_rate_limited(
    request: Request,
    auth: AuthContext = Depends(require_sdk),
) -> AuthContext:
    """`require_sdk` plus a per-SDK-key rate limit (if a limiter is configured)."""
    limiter: TokenBucketLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if limiter is not None:
        retry_after = limiter.acquire(str(auth.key_id))
        if retry_after > 0:
            route = getattr(request.scope.get("route"), "path", request.url.path)
            RATE_LIMITED.labels(route=route).inc()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded for this SDK key",
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )
    return auth


class _BodyTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Reject request bodies larger than `max_bytes` with 413 before the app parses them."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = 0
                if declared > self.max_bytes:
                    await self._reject(send)
                    return
                break

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if not response_started:
                await self._reject(send)

    async def _reject(self, send: Send) -> None:
        body = json.dumps(
            {"detail": f"Request body exceeds {self.max_bytes} bytes"}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
