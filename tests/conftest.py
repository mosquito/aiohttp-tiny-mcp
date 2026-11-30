from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack
from typing import Any

import psycopg
import pytest
import redis
from aiohttp.log import access_logger
from aiohttp.test_utils import TestClient, TestServer
from pydantic import BaseModel, Field
from redis.backoff import NoBackoff
from redis.retry import Retry

from aiohttp_tiny_mcp import (  # noqa: E402
    Endpoint,
    Exchange,
    MemoryHub,
    MemorySessionStore,
    NeedInput,
    Registry,
    elicit,
    elicit_decline,
)
from aiohttp_tiny_mcp.access_log import TokenQueryFilter
from aiohttp_tiny_mcp.protocol.models import CompleteParams
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.testing import serving
from tests.helpers import docker, wait_for_service


class Add(BaseModel):
    a: int
    b: int


class Sum(BaseModel):
    result: int


class Nothing(BaseModel):
    pass


class ItemRef(BaseModel):
    id: str


class Confirm(BaseModel):
    service: str


class Greet(BaseModel):
    language: str


VALUE_SCHEMA = {"type": "object", "properties": {"value": {"type": "string"}}}


class Routed(BaseModel):
    region: str = Field(json_schema_extra={"x-mcp-header": "Region"})


BACKENDS = ["memory", "sqlite", "redis", "postgres"]


@pytest.fixture(params=BACKENDS)
async def store_and_hub(request, tmp_path) -> AsyncIterator[tuple]:
    """A store and a hub of the kind this parameter names.

    Sessions have unguessable ids and topics carry the namespace, so runs on a
    shared server do not need to be told apart. Redis takes a prefix anyway,
    which costs nothing; PostgreSQL keeps its tables, because making a pair
    per test would cost a great deal.
    """
    kind = request.param
    if kind == "memory":
        yield MemorySessionStore(), MemoryHub()
        return
    if kind == "sqlite":
        from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore, SqliteStorage

        storage = SqliteStorage(str(tmp_path / "state.sqlite"))
        try:
            yield SqliteSessionStore(storage), SqliteHub(storage, look_again=0.01)
        finally:
            await storage.close()
        return
    if kind == "redis":
        from aiohttp_tiny_mcp.storage.redis import RedisHub, RedisSessionStore, RedisStorage

        url = request.getfixturevalue("redis_url")
        pool = RedisStorage.from_url(url, prefix=f"mcptest:{uuid.uuid4().hex[:12]}")
        try:
            yield RedisSessionStore(pool), RedisHub(pool)
        finally:
            await pool.close()
        return
    from aiohttp_tiny_mcp.storage.postgres import PostgresHub, PostgresSessionStore, PostgresStorage

    pool = PostgresStorage.from_url(request.getfixturevalue("postgres_url"))
    try:
        yield PostgresSessionStore(pool), PostgresHub(pool)
    finally:
        await pool.close()


@pytest.fixture
def registry(store_and_hub) -> Registry:
    store, hub = store_and_hub
    reg = Registry(
        "demo",
        "0.1.0",
        hub=hub,
        session_store=store,
        instructions="Test server.",
    )

    @reg.tool
    async def add(args: Add) -> Sum:
        """Add two integers."""
        return Sum(result=args.a + args.b)

    @reg.tool
    async def boom(args: Nothing) -> str:
        """Always raises."""
        raise RuntimeError("kaboom")

    @reg.tool
    async def sampled(args: Nothing, ex: Exchange) -> str:
        """Have the client's model answer, and report what it said."""
        answered = await ex.completion(
            messages=[{"role": "user", "content": {"type": "text", "text": "say something"}}],
            max_tokens=32,
        )
        return f"{answered.model}: {answered.text}"

    @reg.tool
    async def confirm(args: Confirm, ex: Exchange) -> str:
        """MRTR round trip."""
        if (answer := ex.answers.get("confirm")) is not None:
            if answer.get("ok"):
                return f"deployed {ex.state['service']}"
            return "cancelled"
        if not ex.can_ask:
            return "cannot ask"
        raise NeedInput(
            {
                "confirm": elicit(
                    f"Deploy {args.service}?",
                    {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                )
            },
            state={"service": args.service},
        )

    @reg.tool
    async def blind_ask(args: Nothing, ex: Exchange) -> str:
        """Exercise Dispatcher fallback without checking ex.can_ask."""
        if (answer := ex.answers.get("confirm")) is not None:
            return "ok" if answer.get("ok") else "declined"
        raise NeedInput(
            {
                "confirm": elicit(
                    "ok?", {"type": "object", "properties": {"ok": {"type": "boolean"}}}
                )
            }
        )

    @reg.tool
    async def gate(args: Nothing, ex: Exchange) -> str:
        """Confirmation without form fields."""
        if ex.answered("confirm"):
            return "accepted" if ex.accepted("confirm") else f"refused:{ex.action('confirm')}"
        if not ex.can_ask:
            return "cannot ask"
        raise NeedInput({"confirm": elicit("ok?", {"type": "object", "properties": {}})})

    @reg.tool
    async def gated(args: Nothing, ex: Exchange) -> str:
        """Single confirmation through `ask`."""
        confirm = await ex.ask("confirm", elicit("go ahead?"))
        if not confirm.accepted:
            return f"stopped at {confirm.action}"
        return "went ahead"

    @reg.tool
    async def twice(args: Nothing, ex: Exchange) -> str:
        """Two questions, one round trip each."""
        one = await ex.ask("one", elicit("first?", VALUE_SCHEMA))
        two = await ex.ask("two", elicit("second?", VALUE_SCHEMA))
        return f"{one['value']}+{two['value']}"

    @reg.tool
    async def defaulted(args: Nothing, ex: Exchange) -> str:
        """Answers for a client that cannot be asked."""
        confirm = await ex.ask("confirm", elicit("go ahead?"), default=elicit_decline())
        return "went ahead" if confirm.accepted else f"defaulted to {confirm.action}"

    @reg.tool
    async def listy(args: Nothing) -> list[int]:
        """Non-object structuredContent for revision compatibility checks."""
        return [1, 2, 3]

    @reg.tool(streaming=True)
    async def counter(args: Add, ex: Exchange) -> str:
        """Reports progress before the result."""
        for i in range(args.a, args.b):
            await ex.progress(i - args.a, args.b - args.a)
        return f"counted {args.b - args.a}"

    @reg.tool(streaming=True)
    async def noisy(args: Nothing, ex: Exchange) -> str:
        """Report at three severities to exercise client filtering."""
        await ex.log("debug", "looking")
        await ex.log("warning", "odd", logger="noisy")
        await ex.log("error", "bad")
        return "done"

    @reg.tool
    async def routed(args: Routed) -> str:
        """Echo a parameter mirrored through Mcp-Param-Region."""
        return args.region

    @reg.resource("config://app", mime_type="application/json")
    async def config(args: Nothing) -> dict:
        """Fixed resource."""
        return {"debug": False}

    @reg.resource("res://items/{id}", name="item")
    async def item(args: ItemRef) -> str:
        """Templated resource."""
        return f"item-{args.id}"

    @reg.resource("res://public", cache_ttl=60, cache_scope="public")
    async def public_doc(args: Nothing) -> str:
        """Explicitly opted into public client-side caching."""
        return "public content"

    @reg.prompt
    async def greet(args: Greet) -> str:
        """Ask for a greeting."""
        return f"Hello, {args.language} speaker."

    @reg.completions
    async def complete(args: CompleteParams) -> list[str]:
        if args.argument.name == "language":
            return [x for x in ("python", "rust", "go") if x.startswith(args.argument.value)]
        return []

    return reg


@pytest.fixture
def endpoint(registry: Registry) -> Endpoint:
    return Endpoint(registry, adapters=AdapterSet.default())


@pytest.fixture
async def client(endpoint: Endpoint) -> AsyncIterator[TestClient]:
    app = endpoint.app("/mcp")
    server = TestServer(app)
    async with TestClient(server) as client:
        yield client


@pytest.fixture
async def real_endpoint() -> AsyncIterator[Any]:
    """Serve a test-provided registry on a real TCP socket.

    `testing.serving`, held open until the test ends, so a test may start
    more than one and forget about all of them.
    """
    async with AsyncExitStack() as running:

        async def start(registry: Registry, path: str = "/mcp") -> str:
            return await running.enter_async_context(serving(registry, path=path))

        yield start


@pytest.fixture
async def real_server_url(registry: Registry) -> AsyncIterator[str]:
    """Serve the shared fixture registry on a real TCP socket for SDK clients."""
    async with serving(registry) as url:
        yield url


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    if "REDIS_URL" in os.environ:
        yield os.environ["REDIS_URL"]
        return
    with docker(image="redis:7-alpine", publish=6379) as port:
        url = f"redis://127.0.0.1:{port}"
        with redis.Redis.from_url(
            url, socket_connect_timeout=1, socket_timeout=1, retry=Retry(NoBackoff(), 0)
        ) as client:
            wait_for_service(client.ping, redis.RedisError, "Redis")
        yield url


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    if "POSTGRES_URL" in os.environ:
        yield os.environ["POSTGRES_URL"]
        return
    with docker(
        image="postgres:17-alpine", publish=5432, env=("POSTGRES_USER=mcp", "POSTGRES_PASSWORD=mcp")
    ) as port:
        url = f"postgresql://mcp:mcp@127.0.0.1:{port}/mcp"
        wait_for_service(
            lambda: psycopg.connect(url, connect_timeout=2).close(), psycopg.Error, "PostgreSQL"
        )
        yield url


@pytest.fixture
def restore_access_filters() -> Iterator[None]:
    """Run with no token filter installed, and put the logger back afterwards.

    The filter is installed on the aiohttp access logger, which is process-wide, so a
    test that installs one must not leak it into the next.
    """
    filters = list(access_logger.filters)
    for installed in filters:
        if isinstance(installed, TokenQueryFilter):
            access_logger.removeFilter(installed)
    try:
        yield
    finally:
        access_logger.filters[:] = filters
