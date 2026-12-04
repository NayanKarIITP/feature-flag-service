import json
from uuid import uuid4

from redis.exceptions import ConnectionError as RedisConnectionError

from app.routes.flags import _parse_client_version
from app.store import ConfigStore, _redis_config_key


class FakeRedis:
    def __init__(self, fail: bool = False):
        self.data: dict[str, str] = {}
        self.fail = fail

    async def get(self, key: str):
        if self.fail:
            raise RedisConnectionError("redis down")
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        if self.fail:
            raise RedisConnectionError("redis down")
        self.data[key] = value

    async def delete(self, *keys: str):
        if self.fail:
            raise RedisConnectionError("redis down")
        for key in keys:
            self.data.pop(key, None)

    async def scan_iter(self, match: str | None = None, count: int | None = None):
        if self.fail:
            raise RedisConnectionError("redis down")
        prefix = (match or "").rstrip("*")
        for key in list(self.data):
            if key.startswith(prefix):
                yield key


class FakeConn:
    def __init__(self, env_row, flag_rows):
        self.env_row = env_row
        self.flag_rows = flag_rows

    async def fetchrow(self, *args, **kwargs):
        return self.env_row

    async def fetch(self, *args, **kwargs):
        return self.flag_rows


class FakePool:
    def __init__(self, env_row, flag_rows):
        self.conn = FakeConn(env_row, flag_rows)
        self.acquires = 0

    def acquire(self):
        self.acquires += 1
        pool_conn = self.conn

        class _Ctx:
            async def __aenter__(self):
                return pool_conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


async def test_config_store_caches_in_redis_and_falls_back_on_redis_failure():
    env_id = uuid4()
    pool = FakePool(
        env_row={"version": 3, "environment_key": "prod", "project_key": "shop"},
        flag_rows=[],
    )
    redis = FakeRedis()
    store = ConfigStore(pool=pool, redis=redis)

    # First read misses Redis and queries DB, then populates Redis.
    cfg1 = await store.get_environment_config(env_id)
    assert cfg1 is not None
    assert cfg1["version"] == 3
    assert pool.acquires == 1
    assert _redis_config_key(env_id) in redis.data

    # Second read hits Redis without touching DB.
    cfg2 = await store.get_environment_config(env_id)
    assert cfg2 == json.loads(redis.data[_redis_config_key(env_id)])
    assert pool.acquires == 1

    # If Redis fails, store degrades gracefully to Postgres.
    redis.fail = True
    cfg3 = await store.get_environment_config(env_id)
    assert cfg3["version"] == 3
    assert pool.acquires == 2


async def test_config_store_skips_redis_during_failure_cooldown():
    env_id = uuid4()
    pool = FakePool(
        env_row={"version": 3, "environment_key": "prod", "project_key": "shop"},
        flag_rows=[],
    )
    redis = FakeRedis(fail=True)
    calls = {"get": 0}
    original_get = redis.get

    async def counting_get(key):
        calls["get"] += 1
        return await original_get(key)

    redis.get = counting_get
    store = ConfigStore(pool=pool, redis=redis, redis_failure_cooldown_seconds=60)

    # First read hits Redis, fails, and falls back to Postgres.
    assert (await store.get_environment_config(env_id))["version"] == 3
    assert calls["get"] == 1

    # During the cooldown, reads go straight to Postgres without touching Redis.
    assert (await store.get_environment_config(env_id))["version"] == 3
    assert calls["get"] == 1
    assert pool.acquires == 2

    # Once Pub/Sub reconnects it marks Redis healthy and the cache is used again.
    redis.fail = False
    store.mark_redis_healthy()
    await store.get_environment_config(env_id)
    assert calls["get"] == 2
    assert _redis_config_key(env_id) in redis.data


async def test_stale_redis_entry_is_ignored_until_invalidated_on_resubscribe():
    env_id = uuid4()
    pool = FakePool(
        env_row={"version": 9, "environment_key": "prod", "project_key": "shop"},
        flag_rows=[],
    )
    redis = FakeRedis()
    # Simulate Redis restoring a pre-outage snapshot holding an old version.
    redis.data[_redis_config_key(env_id)] = json.dumps(
        {"project_key": "shop", "environment_key": "prod", "version": 2, "flags": []}
    )
    redis.data["unrelated"] = "keep"
    store = ConfigStore(pool=pool, redis=redis)

    # While Pub/Sub is disconnected the Redis read cache is bypassed.
    store.mark_redis_disconnected()
    assert (await store.get_environment_config(env_id))["version"] == 9
    assert json.loads(redis.data[_redis_config_key(env_id)])["version"] == 2

    # On resubscribe the stale entry is dropped before the cache is re-enabled.
    assert await store.invalidate_redis_cache() == 1
    assert redis.data == {"unrelated": "keep"}
    store.mark_redis_healthy()
    assert (await store.get_environment_config(env_id))["version"] == 9
    assert json.loads(redis.data[_redis_config_key(env_id)])["version"] == 9


def test_parse_client_version():
    assert _parse_client_version(4, None) == 4
    assert _parse_client_version(None, '"7"') == 7
    assert _parse_client_version(None, 'W/"12"') == 12
    assert _parse_client_version(None, "invalid") is None


def test_no_redis_single_instance_mode_uses_memory_cache():
    from app.pubsub import PubSubManager, StreamHub

    store = ConfigStore(pool=None, redis=None, cache_ttl_seconds=300)
    manager = PubSubManager(redis=None, store=store, hub=StreamHub())
    manager.start()
    assert store.memory_cache_enabled
    assert manager._task is None
