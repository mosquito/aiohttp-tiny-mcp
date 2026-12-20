import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import BaseModel

from aiohttp_tiny_mcp import Endpoint, Exchange, Registry, elicit, elicit_accept, elicit_cancel
from aiohttp_tiny_mcp.testing import over_http
from tests.server.test_legacy_elicitation import answer, frame, handshake

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


VERSION = "2025-11-25"


async def start(client, session, code, query=""):
    return await client.post(
        "/mcp" + query,
        headers={"Mcp-Session-Id": session, "MCP-Protocol-Version": VERSION},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "code_mode", "arguments": {"code": "import tools\n" + code}},
        },
    )


@pytest.mark.parametrize("query", ["", "?tools=code"])
async def test_reply_on_another_node(query):
    writes = []
    first = Registry("test", "1", extensions=[CodeMode(max_calls=2)])
    second = Registry(
        "test", "1", hub=first.hub, session_store=first.session_store, extensions=[CodeMode()]
    )

    @first.tool
    async def write(args: Empty):
        writes.append(1)
        return "ok"

    @first.tool
    async def confirm(args: Empty, ex: Exchange):
        a = await ex.ask("a", elicit("First?"))
        b = await ex.ask("b", elicit("Second?"))
        return [a.content, b.action]

    async with (
        TestClient(TestServer(Endpoint(first).app())) as caller,
        TestClient(TestServer(Endpoint(second).app())) as relay,
    ):
        session = await handshake(caller, {"elicitation": {}})
        response = await start(
            caller, session, "[await tools.write(), await tools.confirm()]", query
        )
        for message, reply in [("First?", elicit_accept({"x": 1})), ("Second?", elicit_cancel())]:
            question = await frame(response)
            assert question["params"]["message"] == message
            assert (await answer(relay, session, question["id"], reply)).status == 202
        result = await frame(response)
        assert json.loads(result["result"]["content"][0]["text"]) == ["ok", [{"x": 1}, "cancel"]]
        response.close()
    assert writes == [1]


@pytest.mark.parametrize("query", ["", "?tools=code"])
async def test_missing_capability(query):
    registry = Registry("test", "1", extensions=[CodeMode()])

    @registry.tool
    async def confirm(args: Empty, ex: Exchange):
        await ex.ask("a", elicit("Yes?"))

    @registry.tool
    async def defaulted(args: Empty, ex: Exchange):
        return (await ex.ask("a", elicit("Yes?"), default=elicit_cancel())).action

    async with TestClient(TestServer(Endpoint(registry).app())) as client:
        session = await handshake(client, {})
        for tool in ("confirm", "defaulted"):
            response = await start(client, session, f"await tools.{tool}()", query)
            result = (await frame(response))["result"]
            response.close()
            if tool == "confirm":
                assert result["isError"]
                assert ("directly" in result["content"][0]["text"]) == (not query)
            else:
                assert json.loads(result["content"][0]["text"]) == "cancel"


@pytest.mark.parametrize("slow", [False, True])
async def test_push_wait_keeps_the_remaining_time(slow):
    registry = Registry("test", "1", extensions=[CodeMode(timeout=0.6, max_calls=3)])

    @registry.tool
    async def pause(args: Empty):
        await asyncio.sleep(0.35)

    @registry.tool
    async def confirm(args: Empty, ex: Exchange):
        return (await ex.ask("a", elicit("Yes?"))).action

    async def delayed(request):
        await asyncio.sleep(0.7)
        return elicit_accept({})

    async with over_http(registry, adapter=VERSION, on_ask=delayed) as client:
        code = "import tools\nawait tools.pause()\nawait tools.confirm()"
        if slow:
            code += "\nawait tools.pause()"
        result = await client.call_tool("code_mode", {"code": code})
        if slow:
            assert result.is_error and "timed out" in result.content[0].text
        else:
            assert json.loads(result.content[0].text) == "accept"


@pytest.mark.timeout(5)
@pytest.mark.parametrize("disconnect", [True, False])
async def test_push_wait_ends(disconnect):
    stopped = asyncio.Event()
    writes = []

    async def observe(ex, handler):
        try:
            return await handler(ex)
        finally:
            if ex.call.target == "code_mode":
                stopped.set()

    registry = Registry(
        "test",
        "1",
        extensions=[CodeMode()],
        middlewares=[observe],
        ask_timeout_seconds=10 if disconnect else 0.1,
        hub_poll_seconds=0.02,
    )

    @registry.tool
    async def confirm(args: Empty, ex: Exchange):
        result = await ex.ask("a", elicit("Yes?"))
        writes.append(result.action)
        return result.action

    async with TestClient(TestServer(Endpoint(registry).app())) as client:
        session = await handshake(client, {"elicitation": {}})
        response = await start(client, session, "await tools.confirm()")
        assert (await frame(response))["method"] == "elicitation/create"
        if not disconnect:
            assert json.loads((await frame(response))["result"]["content"][0]["text"]) == "cancel"
        response.close()
        await asyncio.wait_for(stopped.wait(), 2)
        assert writes == ([] if disconnect else ["cancel"])
