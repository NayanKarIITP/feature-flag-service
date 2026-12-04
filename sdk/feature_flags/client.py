import asyncio
import json
import logging
import random
import time
from typing import Any, Callable, Literal

import httpx

from feature_flags.evaluator import EvaluationContext, evaluate_flag

logger = logging.getLogger(__name__)

ConnectionState = Literal["starting", "streaming", "polling", "offline"]


class FeatureFlagClient:
    """Async server-side SDK that evaluates flags locally with SSE + polling fallback."""

    def __init__(
        self,
        base_url: str,
        sdk_key: str,
        *,
        poll_interval: float = 5.0,
        request_timeout: float = 5.0,
        stream_read_timeout: float = 30.0,
        initial_backoff: float = 0.5,
        max_backoff: float = 5.0,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.sdk_key = sdk_key
        self.poll_interval = poll_interval
        self.request_timeout = request_timeout
        self.stream_read_timeout = stream_read_timeout
        self.initial_backoff = initial_backoff
        self.max_backoff = max_backoff
        self.on_update = on_update

        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.sdk_key}"},
            transport=transport,
        )
        self._config: dict[str, Any] | None = None
        self._flags_by_key: dict[str, dict[str, Any]] = {}
        self._stop_event = asyncio.Event()
        self._sync_task: asyncio.Task[None] | None = None
        self._state: ConnectionState = "starting"
        self._last_contact: float | None = None

    @property
    def version(self) -> int | None:
        return self._config["version"] if self._config is not None else None

    @property
    def is_initialized(self) -> bool:
        return self._config is not None

    @property
    def connection_state(self) -> "ConnectionState":
        """'streaming' (live SSE), 'polling' (SSE down, server reachable),
        'offline' (server unreachable: serving last known config or code defaults),
        or 'starting'."""
        return self._state

    def status(self) -> dict[str, Any]:
        """Snapshot for dashboards and health endpoints."""
        return {
            "state": self._state,
            "version": self.version,
            "environment": self._config.get("environment_key") if self._config else None,
            "initialized": self.is_initialized,
            "flag_count": len(self._flags_by_key),
            "seconds_since_contact": (
                round(time.monotonic() - self._last_contact, 1)
                if self._last_contact is not None
                else None
            ),
        }

    def _mark_contact(self, state: "ConnectionState") -> None:
        self._last_contact = time.monotonic()
        self._state = state

    async def __aenter__(self) -> "FeatureFlagClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Fetch initial config (non-fatal if server is down) and launch background sync."""
        self._stop_event.clear()
        await self.poll_once()
        if self._sync_task is None:
            self._sync_task = asyncio.create_task(self._sync_loop(), name="ff-sdk-sync")

    async def close(self) -> None:
        self._stop_event.set()
        if self._sync_task is not None:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass
            self._sync_task = None
        await self._http.aclose()

    def _apply_config(self, config: dict[str, Any]) -> bool:
        current = self.version
        incoming = config.get("version")
        if current is not None and incoming is not None and incoming <= current:
            return False

        self._config = config
        self._flags_by_key = {f["key"]: f for f in config.get("flags", [])}
        if self.on_update is not None:
            self.on_update(config)
        return True

    async def poll_once(self) -> bool:
        """Download config if version changed. Returns True if server responded cleanly."""
        params = {"version": self.version} if self.version is not None else None
        try:
            resp = await self._http.get(
                "/sdk/config",
                params=params,
                timeout=self.request_timeout,
            )
            if resp.status_code == 304:
                self._mark_contact("streaming" if self._state == "streaming" else "polling")
                return True
            resp.raise_for_status()
            self._apply_config(resp.json())
            self._mark_contact("streaming" if self._state == "streaming" else "polling")
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("FeatureFlagClient poll failed: %s", exc)
            self._state = "offline"
            return False

    async def _listen_sse_once(self) -> None:
        params = {"since_version": self.version} if self.version is not None else None
        headers = {"Last-Event-ID": str(self.version)} if self.version is not None else {}
        timeout = httpx.Timeout(
            connect=self.request_timeout,
            read=self.stream_read_timeout,
            write=self.request_timeout,
            pool=self.request_timeout,
        )
        async with self._http.stream(
            "GET",
            "/sdk/stream",
            params=params,
            headers=headers,
            timeout=timeout,
        ) as resp:
            resp.raise_for_status()
            self._mark_contact("streaming")
            event_name: str | None = None
            data_lines: list[str] = []

            async for line in resp.aiter_lines():
                if self._stop_event.is_set():
                    return
                self._mark_contact("streaming")  # data and keepalives both prove liveness
                if line == "":
                    if event_name == "config" and data_lines:
                        payload = json.loads("\n".join(data_lines))
                        self._apply_config(payload)
                    event_name = None
                    data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line.partition(":")[2].strip()
                elif line.startswith("data:"):
                    data_lines.append(line.partition(":")[2].strip())

    async def _sync_loop(self) -> None:
        backoff = self.initial_backoff
        while not self._stop_event.is_set():
            try:
                await self._listen_sse_once()
                backoff = self.initial_backoff
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("FeatureFlagClient SSE disconnected (%s); falling back to polling", exc)
                if self._state == "streaming":
                    self._state = "polling"
                if await self.poll_once():
                    backoff = self.initial_backoff

            if self._stop_event.is_set():
                break

            jitter = random.uniform(0, backoff * 0.25)
            wait_for = min(backoff + jitter, self.max_backoff)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_for)
            except asyncio.TimeoutError:
                pass

            # Poll once before retrying SSE so updates during outage are captured immediately.
            await self.poll_once()
            backoff = min(max(backoff * 2, self.initial_backoff), self.max_backoff)

    def variation(
        self,
        flag_key: str,
        user_key: str,
        attributes: dict[str, Any] | None = None,
        default: Any = None,
    ) -> Any:
        flag = self._flags_by_key.get(flag_key)
        if flag is None:
            return default
        ctx = EvaluationContext(key=user_key, attributes=attributes or {})
        try:
            return evaluate_flag(flag, ctx).value
        except Exception as exc:
            logger.warning("Local evaluation failed for '%s': %s", flag_key, exc)
            return default

    def bool_variation(
        self,
        flag_key: str,
        user_key: str,
        attributes: dict[str, Any] | None = None,
        default: bool = False,
    ) -> bool:
        val = self.variation(flag_key, user_key, attributes=attributes, default=default)
        return val if isinstance(val, bool) else default

    def explain_all(
        self,
        user_key: str,
        attributes: dict[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Like evaluate_all, but with the matched variation and the reason for each flag."""
        ctx = EvaluationContext(key=user_key, attributes=attributes or {})
        out: dict[str, dict[str, Any]] = {}
        for key, flag in self._flags_by_key.items():
            res = evaluate_flag(flag, ctx)
            out[key] = {"value": res.value, "variation": res.variation, "reason": res.reason}
        return out

    def evaluate_all(
        self,
        user_key: str,
        attributes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ctx = EvaluationContext(key=user_key, attributes=attributes or {})
        return {
            key: evaluate_flag(flag, ctx).value
            for key, flag in self._flags_by_key.items()
        }
