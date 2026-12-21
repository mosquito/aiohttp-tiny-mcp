import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import AdapterSet, ClientError, Exchange, Page, Registry, elicit
from aiohttp_tiny_mcp.protocol.models import CallToolResult
from aiohttp_tiny_mcp.testing import connect, over_http


class Query(BaseModel):
    group: str
    cursor: str | None = None


@pytest.mark.parametrize("version", AdapterSet.default().by_version)
@pytest.mark.parametrize("transport", [connect, over_http])
async def test_iter_tool(transport, version):
    registry = Registry("demo", "1")
    calls = []

    @registry.tool
    async def rows(args: Query, ex: Exchange) -> Page[int]:
        if args.cursor == "end":
            await ex.ask("confirm", elicit("Read more?"))
        calls.append((args.group, args.cursor))
        if args.cursor == "start":
            return Page(items=[1, 2], next_cursor="a+/=")
        if args.cursor == "a+/=":
            return Page(items=[], next_cursor="end")
        return Page(items=[3])

    args = {"group": "test", "cursor": "start"}
    async with transport(registry, adapter=version, answers={"Read more": {}}) as client:
        stream = client.iter_tool("rows", args)
        assert not calls
        assert await anext(stream) == 1
        assert calls == [("test", "start")]
        assert [item async for item in stream] == [2, 3]
        assert calls == [("test", "start"), ("test", "a+/="), ("test", "end")]
        assert args == {"group": "test", "cursor": "start"}
        calls.clear()
        async for item in client.iter_tool("rows", args):
            assert item == 1
            break
        assert calls == [("test", "start")]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ({"resultType": "task", "taskId": "id"}, "task"),
        ({"inputRequests": {}}, "input"),
        (CallToolResult(content=[]), "page"),
        (CallToolResult(content=[], structured_content={"items": 1}), "invalid page"),
        (CallToolResult(content=[{"type": "text", "text": "bad"}]), "invalid page"),
        (CallToolResult(content=[{"type": "text", "text": "failed"}], is_error=True), "failed"),
        (
            CallToolResult(content=[], structured_content={"items": [1], "nextCursor": ""}),
            "repeated",
        ),
    ],
)
async def test_iter_tool_errors(monkeypatch, reply, error):
    async with connect(Registry("demo", "1")) as client:
        call = AsyncMock(return_value=reply)
        monkeypatch.setattr(client, "call_tool", call)
        with pytest.raises(ClientError, match=error):
            await anext(client.iter_tool("rows", {"cursor": ""}))
        call.assert_awaited_once()


async def test_iter_tool_cancellation(monkeypatch):
    async with connect(Registry("demo", "1")) as client:
        call = AsyncMock(side_effect=asyncio.CancelledError)
        monkeypatch.setattr(client, "call_tool", call)
        with pytest.raises(asyncio.CancelledError):
            await anext(client.iter_tool("rows", {}))
        call.assert_awaited_once()
