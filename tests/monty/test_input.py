import gzip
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


def server(writes, *, owner="alice", scopes=frozenset(), mode=None, **settings):
    async def identify(ex, handler):
        ex.principal = Principal(subject=owner, scopes=scopes)
        return await handler(ex)

    if mode is None:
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


@pytest.mark.parametrize("push", [False, True])
async def test_program_files_after_input(push):
    store = MemorySessionStore()
    files = {}
    pauses = []
    runs = []
    writes = []

    class FileMode(CodeMode):
        async def run(self, ex, program_id, execute):
            assert ex.principal.subject == "alice"
            runs.append(program_id)
            if program_id not in files:
                files[program_id] = monty.OSAccess([monty.MemoryFile("/tmp/source", "data")])
            try:
                return await execute(os=files[program_id], cwd="/tmp")
            except NeedInput:
                pauses.append(program_id)
                raise

    def node():
        return server(writes, mode=FileMode(), session_store=store)

    program = {
        "code": """
from pathlib import Path
import tools
path = Path("item")
path.write_text(await tools.write())
await tools.confirm(name=path.read_text())
[path.read_text(), await tools.finish()]
"""
    }
    if push:
        async with connect(
            node(), adapter="2025-11-25", answers={"First": None, "Second": {}}
        ) as client:
            result = await client.call_tool("code_mode", program)
    else:

        async def call(**kwargs):
            async with over_http(node()) as client:
                return await client.call_tool("code_mode", program, **kwargs)

        first = await call()
        second = await call(**reply(first, elicit_decline()))
        result = await call(**reply(second, elicit_accept({})))
    assert json.loads(result.content[0].text) == ["item", "done"]
    assert writes == [1]
    assert runs == [runs[0]] * 3
    assert pauses == runs[:2]
    async with connect(node()) as client:
        other = await client.call_tool(
            "code_mode", {"code": "from pathlib import Path\nPath('item').exists()"}
        )
        assert other.structured_content is False
    assert runs[-1] != runs[0]


@pytest.mark.parametrize("size", [0, 1024 * 1024])
async def test_two_rounds_across_nodes(new_store, size):
    writes = []
    code = f"buffer = 'x' * {size}\n" + PROGRAM["code"].replace("[item,", "[len(buffer), item,")

    async def node(**kwargs):
        store = new_store()
        try:
            registry = server(writes, session_store=store)
            async with over_http(registry) as client:
                result = await client.call_tool("code_mode", {"code": code}, **kwargs)
                if "request_state" in kwargs:
                    previous = registry.request_state.key(kwargs["request_state"])
                    assert await store.get_snapshot(previous) is None
                if isinstance(result, dict):
                    key = registry.request_state.key(result["requestState"])
                    assert await store.get(key) is None
                    record = await store.get_snapshot(key)
                    assert record.engine == "monty"
                    assert record.engine_version == monty.__version__
                    assert record.encoding == "gzip"
                    assert len(gzip.decompress(record.snapshot)) > size
                    assert "snapshot" not in record.metadata["checkpoint"]
                    if hasattr(store, "snapshot_key"):
                        assert 0 < await store.storage.client.ttl(store.snapshot_key(key)) <= 60
                # The single worker is available while the user decides.
                other = await client.call_tool("code_mode", {"code": "42"})
                assert other.structured_content == 42
                return result
        finally:
            await store.storage.close()

    first = await node()
    assert "checkpoint" not in str(first)
    second = await node(**reply(first, elicit_accept({"x": 1})))
    assert first["requestState"] != second["requestState"]
    result = await node(**reply(second, elicit_cancel()))
    assert result.structured_content == [
        size,
        "item",
        ["accept", {"x": 1}, "cancel", "item"],
        "done",
    ]
    assert writes == [1]


@pytest.mark.parametrize("adapter", ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"])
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
        "engine",
        "encoding",
        "gzip",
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
            assert state["engine_version"] == monty.__version__
            state["engine_version"] = "0.0.0"
        elif failure in ("engine", "encoding", "snapshot"):
            state[failure] = "broken!"
        elif failure == "gzip":
            state["snapshot"] = "YWJj"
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
            if failure in ("engine", "version"):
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


async def test_expired_snapshot_cleanup(new_store):
    from uuid import uuid4

    from aiohttp_tiny_mcp.storage.snapshots import Snapshot

    key = uuid4().hex
    record = Snapshot("monty", monty.__version__, "gzip", {}, gzip.compress(b"test"))
    store = new_store()
    try:
        assert await store.create_snapshot(key, record, 0)
        assert await store.get_snapshot(key) is None
        if hasattr(store.storage, "sweep"):
            assert not await store.create_snapshot(key, record, 60)
            await store.storage.sweep()
        assert await store.create_snapshot(key, record, 60)
        assert await store.get_snapshot(key) == record
        assert not await store.create_snapshot(key, record, 60)
    finally:
        await store.delete_snapshot(key)
        await store.storage.close()


def test_decompression_limit():
    from aiohttp_tiny_mcp.monty.snapshots import unpack

    compressed = gzip.compress(b"abc")
    assert unpack(compressed, 3) == b"abc"
    with pytest.raises(ValueError, match="limit"):
        unpack(compressed, 2)
