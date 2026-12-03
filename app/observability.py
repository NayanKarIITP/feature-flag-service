"""Structured logging, Prometheus metrics, and request-ID middleware."""

import json
import logging
import time
import uuid
from contextvars import ContextVar
from typing import Any

from prometheus_client import Counter, Gauge, Histogram
from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# --- Metrics ---------------------------------------------------------------

HTTP_REQUESTS = Counter(
    "ff_http_requests_total",
    "HTTP requests handled, by route template and status code.",
    ["method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    "ff_http_request_duration_seconds",
    "HTTP request latency by route template (SSE streams excluded).",
    ["method", "route"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
FLAG_EVALUATIONS = Counter(
    "ff_flag_evaluations_total",
    "Server-side flag evaluations by reason kind (OFF, TARGET_MATCH, RULE_MATCH, ...).",
    ["reason"],
)
SSE_CLIENTS = Gauge(
    "ff_sse_clients",
    "SSE clients currently connected to this instance.",
)
REDIS_FALLBACKS = Counter(
    "ff_redis_fallbacks_total",
    "Redis operations that failed and fell back to Postgres or were skipped.",
    ["operation"],
)
PUBSUB_CONNECTED = Gauge(
    "ff_pubsub_connected",
    "1 while this instance is subscribed to Redis Pub/Sub, else 0.",
)
RATE_LIMITED = Counter(
    "ff_rate_limited_total",
    "Requests rejected with 429 by the per-key rate limiter.",
    ["route"],
)

UNTIMED_ROUTES = {"/sdk/stream"}


def record_evaluation_reasons(reasons: list[str]) -> None:
    for reason in reasons:
        FLAG_EVALUATIONS.labels(reason=reason.split(":", 1)[0]).inc()


# --- Logging ---------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    def __init__(self, instance_id: str) -> None:
        super().__init__()
        self.instance_id = instance_id

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "instance": self.instance_id,
            "msg": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id:
            payload["request_id"] = request_id
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str, fmt: str, instance_id: str) -> None:
    handler = logging.StreamHandler()
    if fmt == "json":
        handler.setFormatter(JsonFormatter(instance_id))
    else:
        handler.setFormatter(
            logging.Formatter(f"%(asctime)s %(levelname)s [{instance_id}] %(name)s: %(message)s")
        )
    app_logger = logging.getLogger("app")
    app_logger.handlers = [handler]
    app_logger.setLevel(level.upper())
    app_logger.propagate = False


# --- Middleware ------------------------------------------------------------


class ObservabilityMiddleware:
    """Pure ASGI middleware (does not buffer streaming/SSE responses).

    - Accepts or generates an X-Request-ID and echoes it on the response.
    - Records request count and latency labelled by the matched route template,
      so `/projects/{project_key}/flags` is one series regardless of key.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = None
        for name, value in scope.get("headers", []):
            if name == b"x-request-id":
                incoming = value.decode("latin-1")[:128]
                break
        request_id = incoming or uuid.uuid4().hex
        token = request_id_var.set(request_id)
        status_code = 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            route = scope.get("route")
            template = getattr(route, "path", None) or "unmatched"
            method = scope.get("method", "GET")
            HTTP_REQUESTS.labels(method=method, route=template, status=str(status_code)).inc()
            if template not in UNTIMED_ROUTES:
                HTTP_LATENCY.labels(method=method, route=template).observe(
                    time.perf_counter() - start
                )
            request_id_var.reset(token)
