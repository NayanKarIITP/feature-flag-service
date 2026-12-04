import asyncio
import json
import logging
from collections import defaultdict
from typing import Any
from uuid import UUID

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.observability import PUBSUB_CONNECTED, REDIS_FALLBACKS
from app.store import ConfigStore

logger = logging.getLogger(__name__)

CHANNEL_PREFIX = "flag_updates:"


class StreamHub:
    """Tracks per-environment SSE subscriber queues on this API instance."""

    def __init__(self, max_queue_size: int = 32) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: dict[UUID, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    def subscribe(self, environment_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers[environment_id].add(queue)
        return queue

    def unsubscribe(
        self, environment_id: UUID, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        queues = self._subscribers.get(environment_id)
        if not queues:
            return
        queues.discard(queue)
        if not queues:
            self._subscribers.pop(environment_id, None)

    def subscriber_count(self) -> int:
        return sum(len(queues) for queues in self._subscribers.values())

    def active_environment_ids(self) -> list[UUID]:
        return list(self._subscribers.keys())

    def publish_local(self, environment_id: UUID, config: dict[str, Any]) -> None:
        queues = list(self._subscribers.get(environment_id, ()))
        for queue in queues:
            if queue.full():
                # Drop oldest buffered snapshot so slow clients don't stall updates.
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(config)
            except asyncio.QueueFull:
                pass


class PubSubManager:
    """Broadcasts config updates via Redis Pub/Sub and catches up on reconnect."""

    def __init__(
        self,
        redis: Redis | None,
        store: ConfigStore,
        hub: StreamHub,
    ) -> None:
        self.redis = redis
        self.store = store
        self.hub = hub
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self.redis is None:
            # Single-instance mode: this process makes every change and refreshes the
            # memory cache itself, so the cache can't go stale.
            self.store.enable_memory_cache()
            return
        if self._task is not None:
            return
        self._stop_event.clear()
        # Don't trust the Redis config cache until the first subscribe has
        # invalidated it (see _listen_loop).
        self.store.mark_redis_disconnected()
        self._task = asyncio.create_task(self._listen_loop(), name="redis-pubsub-listener")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.store.disable_and_clear_memory_cache()

    async def notify_change(self, environment_id: UUID, config: dict[str, Any] | None) -> None:
        """Push update locally and broadcast to peer instances over Redis Pub/Sub."""
        if config is not None:
            self.hub.publish_local(environment_id, config)

        if self.redis is None:
            return

        payload = json.dumps(
            {
                "environment_id": str(environment_id),
                "version": config["version"] if config is not None else None,
            }
        )
        try:
            await self.redis.publish(f"{CHANNEL_PREFIX}{environment_id}", payload)
        except RedisError as exc:
            REDIS_FALLBACKS.labels(operation="publish").inc()
            logger.warning(
                "Redis publish failed for env %s after DB commit: %s",
                environment_id,
                exc,
            )

    async def handle_message(self, raw_data: str) -> None:
        try:
            data = json.loads(raw_data)
            env_id = UUID(data["environment_id"])
            incoming_version = data.get("version")
        except (ValueError, KeyError, TypeError):
            logger.warning("Ignoring malformed pubsub payload: %r", raw_data)
            return

        cached = self.store.memory_cache.get(env_id)
        if (
            cached is not None
            and incoming_version is not None
            and cached["version"] >= incoming_version
        ):
            # Already refreshed locally (e.g. publisher instance); ensure subscribers are notified.
            self.hub.publish_local(env_id, cached)
            return

        config = await self.store.refresh_environment(env_id)
        if config is not None:
            self.hub.publish_local(env_id, config)

    async def catch_up_active_environments(self) -> None:
        env_ids = set(self.store.memory_cache.keys()) | set(self.hub.active_environment_ids())
        for env_id in env_ids:
            try:
                config = await self.store.refresh_environment(env_id)
                if config is not None:
                    self.hub.publish_local(env_id, config)
            except Exception as exc:
                logger.warning("Catch-up refresh failed for env %s: %s", env_id, exc)

    async def _listen_loop(self) -> None:
        assert self.redis is not None
        backoff = 0.5
        while not self._stop_event.is_set():
            pubsub = self.redis.pubsub()
            try:
                await pubsub.psubscribe(f"{CHANNEL_PREFIX}*")
                # Subscribe first so no update is missed, then discard any Redis
                # entries that may have gone stale while we were disconnected.
                dropped = await self.store.invalidate_redis_cache()
                if dropped:
                    logger.info("Invalidated %d cached env configs after (re)subscribe", dropped)
                self.store.mark_redis_healthy()
                self.store.enable_memory_cache()
                PUBSUB_CONNECTED.set(1)
                await self.catch_up_active_environments()
                backoff = 0.5
                logger.info("Subscribed to Redis Pub/Sub %s*", CHANNEL_PREFIX)

                while not self._stop_event.is_set():
                    msg = await pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=1.0,
                    )
                    if msg is None:
                        continue
                    if msg.get("type") == "pmessage" and isinstance(msg.get("data"), str):
                        await self.handle_message(msg["data"])
            except asyncio.CancelledError:
                raise
            except (RedisError, OSError) as exc:
                logger.warning("Redis Pub/Sub disconnected (%s); reconnecting in %.1fs", exc, backoff)
                PUBSUB_CONNECTED.set(0)
                self.store.disable_and_clear_memory_cache()
                self.store.mark_redis_disconnected()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5.0)
            finally:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass


def get_hub(request: Request) -> StreamHub:
    return request.app.state.hub


def get_pubsub(request: Request) -> PubSubManager:
    return request.app.state.pubsub
