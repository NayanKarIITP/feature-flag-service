import json

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY

from app.limits import BodySizeLimitMiddleware, TokenBucketLimiter
from app.observability import JsonFormatter, ObservabilityMiddleware, request_id_var


def test_token_bucket_allows_burst_then_limits_and_refills():
    limiter = TokenBucketLimiter(rate_per_second=10, burst=3)
    assert [limiter.acquire("k", now=100.0) for _ in range(3)] == [0.0, 0.0, 0.0]
    wait = limiter.acquire("k", now=100.0)
    assert 0.09 < wait <= 0.1  # one token takes 1/10 s to refill
    assert limiter.acquire("k", now=100.11) == 0.0
    # Keys are independent.
    assert limiter.acquire("other", now=100.0) == 0.0


def test_token_bucket_evicts_least_recently_used_keys():
    limiter = TokenBucketLimiter(rate_per_second=1, burst=1, max_keys=2)
    limiter.acquire("a", now=0)
    limiter.acquire("b", now=0)
    limiter.acquire("c", now=0)
    assert list(limiter._buckets) == ["b", "c"]


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=100)
    app.add_middleware(ObservabilityMiddleware)

    @app.post("/echo/{item}")
    async def echo(item: str, request: Request):
        body = await request.body()
        return {"item": item, "size": len(body), "request_id": request_id_var.get()}

    return app


def _sample(route: str, status: str) -> float:
    return REGISTRY.get_sample_value(
        "ff_http_requests_total", {"method": "POST", "route": route, "status": status}
    ) or 0.0


async def test_body_limit_rejects_large_payloads_and_metrics_use_route_template():
    before_ok = _sample("/echo/{item}", "200")
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        ok = await c.post("/echo/one", content=b"x" * 100, headers={"X-Request-ID": "abc123"})
        assert ok.status_code == 200
        assert ok.json() == {"item": "one", "size": 100, "request_id": "abc123"}
        assert ok.headers["x-request-id"] == "abc123"

        too_big = await c.post("/echo/two", content=b"x" * 101)
        assert too_big.status_code == 413
        assert "exceeds 100 bytes" in too_big.json()["detail"]
        assert len(too_big.headers["x-request-id"]) == 32  # generated

    assert _sample("/echo/{item}", "200") == before_ok + 1


def test_json_formatter_includes_instance_and_request_id():
    import logging

    token = request_id_var.set("req-1")
    try:
        record = logging.LogRecord("app.x", logging.WARNING, __file__, 1, "hello %s", ("world",), None)
        line = json.loads(JsonFormatter("api-9").format(record))
    finally:
        request_id_var.reset(token)
    assert line["msg"] == "hello world"
    assert line["instance"] == "api-9"
    assert line["request_id"] == "req-1"
    assert line["level"] == "WARNING"
