import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    ClientError,
    Exchange,
    MemorySessionStore,
    NeedInput,
    Principal,
    Registry,
    elicit,
    elicit_accept,
    elicit_cancel,
    elicit_decline,
)
from aiohttp_tiny_mcp.testing import connect, over_http

monty = pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


class Item(BaseModel):
    name: str


PROGRAM = {
    "code": """
import tools
item = await tools.write()
answer = await tools.confirm(name=item)
[item, answer, await tools.finish()]
"""
}


def server(writes, *, owner="alice", scopes=frozenset(), **settings):
    async def identify(ex, handler):
        ex.principal = Principal(subject=owner, scopes=scopes)
        return await handler(ex)

    mode = CodeMode(max_calls=3, max_processes=1)
    registry = Registry("test", "1", middlewares=[identify], extensions=[mode], **settings)

    @registry.tool
    async def write(args: Empty):
        writes.append(1)
        return "item"

    @registry.tool
    async def confirm(args: Item, ex: Exchange):
        if not ex.answered("first"):
            raise NeedInput({"first": elicit("First?")}, state={"item": args.name})
        first = ex.action("first")
        if not ex.answered("second"):
            assert ex.state == {"item": args.name}
            raise NeedInput({"second": elicit("Second?")}, state=2)
        assert ex.state == 2
        return [first, ex.answers["first"], ex.action("second"), args.name]

    @registry.tool
    async def finish(args: Empty):
        return "done"

    return registry


def reply(asked, result):
    (key,) = asked["inputRequests"]
    return {"request_state": asked["requestState"], "input_responses": {key: result}}


async def test_two_rounds_across_nodes(tmp_path):
    sqlite = pytest.importorskip("aiohttp_tiny_mcp.storage.sqlite")
    writes = []

    async def node(**kwargs):
        storage = sqlite.SqliteStorage(tmp_path / "state.db")
        try:
            registry = server(writes, session_store=sqlite.SqliteSessionStore(storage))
            async with over_http(registry) as client:
                result = await client.call_tool("code_mode", PROGRAM, **kwargs)
                # The single worker is available while the user decides.
                other = await client.call_tool("code_mode", {"code": "42"})
                assert other.structured_content == 42
                return result
        finally:
            await storage.close()

    first = await node()
    assert "checkpoint" not in str(first)
    second = await node(**reply(first, elicit_accept({"x": 1})))
    assert first["requestState"] != second["requestState"]
    result = await node(**reply(second, elicit_cancel()))
    assert result.structured_content == ["item", ["accept", {"x": 1}, "cancel", "item"], "done"]
    assert writes == [1]


@pytest.mark.parametrize("adapter", ["2026-07-28", "2025-03-26"])
async def test_client_answers(adapter):
    writes = []
    async with connect(server(writes), adapter=adapter, answers={"First": None, "Second": {}}) as c:
        result = await c.call_tool("code_mode", PROGRAM)
        assert json.loads(result.content[0].text) == [
            "item",
            ["decline", {}, "accept", "item"],
            "done",
        ]
    assert writes == [1]


@pytest.mark.parametrize(
    "failure",
    [
        "expired",
        "arguments",
        "owner",
        "scopes",
        "snapshot",
        "limits",
        "version",
        "missing",
        "no_reply",
    ],
)
async def test_invalid_resume(failure):
    now = 0
    store = MemorySessionStore(clock=lambda: now)
    writes = []
    registry = server(writes, session_store=store)
    async with connect(registry) as client:
        asked = await client.call_tool("code_mode", PROGRAM)
    kwargs = reply(asked, elicit_decline())
    args = PROGRAM
    if failure == "expired":
        now += 1000
    elif failure == "arguments":
        args = {"code": PROGRAM["code"] + "\n"}
    elif failure == "owner":
        registry = server(writes, owner="bob", session_store=store)
    elif failure == "scopes":
        registry = server(writes, scopes=frozenset({"other"}), session_store=store)
    elif failure == "no_reply":
        kwargs.pop("input_responses")
    elif failure == "missing":
        kwargs.pop("request_state")
    else:
        key = registry.request_state.key(asked["requestState"])
        record = await store.get(key)
        state = record.data["payload"]
        if failure == "version":
            assert state["context"]["version"] == monty.__version__
            state["context"]["version"] = "0.0.0"
        elif failure == "snapshot":
            state["checkpoint"]["snapshot"] = "broken!"
        else:
            state["context"]["limits"]["max_calls"] = 100
        assert await store.save(key, record.data, expected_version=record.version, ttl_seconds=60)

    async with connect(registry) as client:
        if failure in ("expired", "arguments"):
            with pytest.raises(ClientError, match="requestState"):
                await client.call_tool("code_mode", args, **kwargs)
        else:
            result = await client.call_tool("code_mode", args, **kwargs)
            assert result.is_error
            if failure == "version":
                assert result.content[0].text == "sandbox killed"
                assert await store.get(key) is None
                with pytest.raises(ClientError, match="requestState"):
                    await client.call_tool("code_mode", args, **kwargs)
            else:
                assert "Invalid Code Mode" in result.content[0].text
    assert writes == [1]


@pytest.mark.parametrize(("ttl", "expires"), [(600, 60), (5, 5)])
async def test_snapshot_expiry(ttl, expires):
    now = 0
    store = MemorySessionStore(clock=lambda: now)
    registry = server([], session_store=store, request_state_ttl_seconds=ttl)
    async with connect(registry) as client:
        program = await client.call_tool("code_mode", PROGRAM)
        direct = await client.call_tool("confirm", {"name": "item"})
        key = registry.request_state.key(program["requestState"])
        now = expires - 1
        assert await store.get(key) is not None
        now = expires
        assert await store.get(key) is None
        other = await store.get(registry.request_state.key(direct["requestState"]))
        assert (other is not None) == (ttl > expires)
