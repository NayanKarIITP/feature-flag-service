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

    async def delete(self, key: str):
        if self.fail:
            raise RedisConnectionError("redis down")
        self.data.pop(key, None)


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


def test_parse_client_version():
    assert _parse_client_version(4, None) == 4
    assert _parse_client_version(None, '"7"') == 7
    assert _parse_client_version(None, 'W/"12"') == 12
    assert _parse_client_version(None, "invalid") is None
