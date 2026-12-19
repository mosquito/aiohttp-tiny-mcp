import asyncio

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    Authorization,
    Exchange,
    Failure,
    FailureKind,
    Principal,
    Registry,
    StaticVerifier,
)
from aiohttp_tiny_mcp.protocol.models import CallToolParams
from aiohttp_tiny_mcp.testing import connect, over_http

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty.dispatch import Operations  # noqa: E402


class Empty(BaseModel):
    pass


class Connection:
    pass


async def test_nested_identity_and_cleanup():
    seen = []
    closed = []

    async def provide(ex):
        try:
            yield Connection()
        finally:
            closed.append(ex)

    async def middleware(ex, handler):
        if ex.call.target == "blocked":
            return Failure(FailureKind.ACCESS_DENIED, "Denied by middleware.")
        return await handler(ex)

    auth = Authorization(
        verifier=StaticVerifier(
            {
                "a": Principal(subject="alice", scopes=frozenset({"read"})),
                "b": Principal(subject="bob"),
            }
        ),
        resource="https://example.org/mcp",
    )
    registry = Registry("test", "1", auth=auth, middlewares=[middleware])
    registry.provide(Connection, provide)

    @registry.tool(scopes={"read"})
    async def who(args: Empty, ex: Exchange, user: Principal, conn: Connection):
        seen.append((ex, conn))
        await asyncio.sleep(0)
        return user.subject

    @registry.tool
    async def broken(args: Empty, ex: Exchange, conn: Connection):
        raise ValueError("failed")

    registry.tool(broken, name="blocked")

    @registry.tool
    async def outer(args: Empty, ex: Exchange):
        ops = Operations(ex)
        with pytest.raises(RuntimeError, match="Denied by middleware"):
            await ops.invoke(CallToolParams(name="blocked"))
        with pytest.raises(RuntimeError, match="unavailable"):
            await ops.invoke(CallToolParams(name="code_mode"))
        assert (await ops.invoke(CallToolParams(name="broken"))).is_error
        results = await asyncio.gather(*(ops.invoke(CallToolParams(name="who")) for _ in range(2)))
        assert all(child.request is ex.request and child.session is ex.session for child in closed)
        return [r.content[0].text for r in results]

    async with over_http(registry, headers={"Authorization": "Bearer a"}) as client:
        direct = await client.call_tool("who", {})
        assert direct.content[0].text == "alice"
        closed.clear()
        nested = await client.call_tool("outer", {})
        assert nested.structured_content == ["alice", "alice"], nested
        assert len(closed) == 3
        assert seen[1][0] is not seen[2][0]
        assert seen[1][1] is not seen[2][1]
    async with over_http(registry, headers={"Authorization": "Bearer b"}) as client:
        denied = await client.call_tool("outer", {})
        assert denied.is_error and "unavailable" in denied.content[0].text
        assert len(seen) == 3


async def test_input_cannot_restart_a_program():
    writes = []

    async def unexpected(request):
        pytest.fail("The program requested user input.")

    registry = Registry("test", "1")

    @registry.tool
    async def write(args: Empty):
        writes.append(1)
        return "ok"

    @registry.tool
    async def confirm(args: Empty, ex: Exchange):
        await ex.ask("yes", {"method": "elicitation/create", "params": {"message": "Yes?"}})

    @registry.tool
    async def outer(args: Empty, ex: Exchange):
        ops = Operations(ex)
        await ops.invoke(CallToolParams(name="write"))
        await ops.invoke(CallToolParams(name="confirm"))

    async with connect(registry, on_ask=unexpected) as client:
        result = await client.call_tool("outer", {})
        assert result.is_error and "directly" in result.content[0].text
        assert writes == [1]


async def test_parent_cancellation():
    registry = Registry("test", "1")
    started = asyncio.Event()
    parents = []

    @registry.tool
    async def wait(args: Empty, ex: Exchange):
        started.set()
        await ex.wait_cancelled()
        return "stopped"

    @registry.tool
    async def outer(args: Empty, ex: Exchange):
        parents.append(ex)
        return "ok"

    async with connect(registry) as client:
        await client.call_tool("outer", {})
        ops = Operations(parents[0])
        task = asyncio.create_task(ops.invoke(CallToolParams(name="wait")))
        await started.wait()
        parents[0].cancel()
        assert (await task).content[0].text == "stopped"
        with pytest.raises(asyncio.CancelledError):
            await ops.invoke(CallToolParams(name="wait"))
