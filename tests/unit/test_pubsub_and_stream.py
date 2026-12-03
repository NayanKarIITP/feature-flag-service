import json
from uuid import uuid4

from redis.exceptions import ConnectionError as RedisConnectionError

from app.pubsub import PubSubManager, StreamHub
from app.routes.stream import format_sse_event


class _FakeStore:
    def __init__(self, config):
        self.config = config
        self.memory_cache = {}
        self.refresh_calls = 0

    async def refresh_environment(self, env_id):
        self.refresh_calls += 1
        self.memory_cache[env_id] = self.config
        return self.config


class _FailingPublishRedis:
    async def publish(self, channel: str, payload: str):
        raise RedisConnectionError("publish failed")


def test_format_sse_event():
    frame = format_sse_event("config", {"version": 5}, event_id=5)
    assert frame == 'id: 5\nevent: config\ndata: {"version": 5}\n\n'


def test_stream_hub_drops_oldest_when_queue_full():
    hub = StreamHub(max_queue_size=2)
    env_id = uuid4()
    q = hub.subscribe(env_id)

    hub.publish_local(env_id, {"version": 1})
    hub.publish_local(env_id, {"version": 2})
    hub.publish_local(env_id, {"version": 3})

    assert q.get_nowait()["version"] == 2
    assert q.get_nowait()["version"] == 3
    hub.unsubscribe(env_id, q)
    assert hub.active_environment_ids() == []


async def test_pubsub_notify_continues_when_redis_publish_fails():
    env_id = uuid4()
    hub = StreamHub()
    q = hub.subscribe(env_id)
    store = _FakeStore({"version": 4})
    pubsub = PubSubManager(redis=_FailingPublishRedis(), store=store, hub=hub)

    # Should not raise even though Redis publish fails after DB commit.
    await pubsub.notify_change(env_id, {"version": 4})
    assert q.get_nowait()["version"] == 4


async def test_pubsub_catch_up_refreshes_active_subscribers():
    env_id = uuid4()
    hub = StreamHub()
    q = hub.subscribe(env_id)
    store = _FakeStore({"version": 9, "flags": []})
    pubsub = PubSubManager(redis=None, store=store, hub=hub)

    await pubsub.catch_up_active_environments()
    assert store.refresh_calls == 1
    assert q.get_nowait()["version"] == 9


async def test_pubsub_handle_message_skips_redundant_refresh_when_already_current():
    env_id = uuid4()
    hub = StreamHub()
    q = hub.subscribe(env_id)
    store = _FakeStore({"version": 5})
    store.memory_cache[env_id] = {"version": 5}
    pubsub = PubSubManager(redis=None, store=store, hub=hub)

    await pubsub.handle_message(json.dumps({"environment_id": str(env_id), "version": 5}))
    assert store.refresh_calls == 0
    assert q.get_nowait()["version"] == 5
