import pytest

from aiohttp_tiny_mcp.testing import connect


@pytest.fixture
def run_code():
    async def run(registry, code, *, error=False):
        async with connect(registry) as client:
            response = await client.call_tool("code_mode", {"code": code})
            assert response.is_error == error, response
            return response.content[0].text if error else response.structured_content

    return run


@pytest.fixture(params=["sqlite", "postgres", "redis", "redis-text"])
def new_store(request, tmp_path):
    if request.param == "sqlite":
        sqlite = pytest.importorskip("aiohttp_tiny_mcp.storage.sqlite")
        return lambda: sqlite.SqliteSessionStore(sqlite.SqliteStorage(tmp_path / "state.db"))
    if request.param == "postgres":
        pg = pytest.importorskip("aiohttp_tiny_mcp.storage.postgres")
        url = request.getfixturevalue("postgres_url")
        return lambda: pg.PostgresSessionStore(pg.PostgresStorage.from_url(url))
    redis = pytest.importorskip("aiohttp_tiny_mcp.storage.redis")
    url = request.getfixturevalue("redis_url")

    def create():
        client = redis.Redis.from_url(url, decode_responses=request.param == "redis-text")
        return redis.RedisSessionStore(redis.RedisStorage(client, owned=True))

    return create
