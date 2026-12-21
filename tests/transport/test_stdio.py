"""Exercise serve_stdio with in-memory reader/writer fixtures."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import warnings
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import ClientError, Exchange, Registry, StdioClient
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.server import stdio
from aiohttp_tiny_mcp.server.stdio import StdioRequest, serve_stdio, stdin_reader
from aiohttp_tiny_mcp.testing import connect

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(10)]


def feed(*messages: dict[str, Any] | list) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    for msg in messages:
        reader.feed_data((json.dumps(msg) + "\n").encode())
    reader.feed_eof()
    return reader


class Nothing(BaseModel):
    pass


@pytest.mark.parametrize(
    ("resources", "prompts", "enabled"),
    [
        (None, None, True),
        ("tool", None, True),
        ("native", "resource", True),
        ("tool", "resource", True),
        ("native", "tool", True),
        ("tool", "tool", False),
    ],
)
async def test_run_stdio_selects_resource_and_prompt_modes(tmp_path, resources, prompts, enabled):
    script = tmp_path / "stdio_modes.py"
    script.write_text(
        f"""import asyncio
from pydantic import BaseModel
from aiohttp_tiny_mcp import Registry, run_stdio

class Empty(BaseModel):
    pass

registry = Registry("test", "1", resource_tools={enabled!r})

@registry.resource("file://example")
async def example(args: Empty) -> str:
    return "ordinary resource"

@registry.prompt
async def guide(args: Empty) -> str:
    return "prompt message"

asyncio.run(run_stdio(registry, resources={resources!r}, prompts={prompts!r}))
"""
    )
    adapter = AdapterSet.default().by_version["2026-07-28"]
    resources = (resources or "native") if enabled else "native"
    prompts = (prompts or "native") if enabled else "native"
    async with StdioClient.spawn(sys.executable, str(script), adapter=adapter) as client:
        capabilities = (await client.initialize())["capabilities"]
        assert ("prompts" in capabilities) is (prompts == "native")
        assert ("resources" in capabilities) is (resources == "native")
        tools = {tool.name for tool in await client.list_tools()}
        assert ({"mcp_resources_list", "mcp_resources_read"} <= tools) is (resources == "tool")
        assert ({"mcp_prompts_list", "mcp_prompts_get"} <= tools) is (prompts == "tool")
        if prompts == "native":
            prompt = await client.get_prompt("guide", {})
            assert prompt.messages[0].content.text == "prompt message"
        else:
            with pytest.raises(ClientError, match="native prompts are disabled"):
                await client.get_prompt("guide", {})
        if prompts == "tool":
            got = await client.call_tool("mcp_prompts_get", {"name": "guide"})
            assert "prompt message" in got.content[0].text
        if prompts == "resource" and resources == "native":
            assert "prompt://guide" in {item.uri for item in await client.list_resources()}
            read = await client.read_resource("prompt://guide")
            assert "prompt message" in read.contents[0].text
        if prompts == "resource" and resources == "tool":
            data = await client.call_tool("mcp_resources_list", {})
            listed = {
                item.get("uriTemplate", item.get("uri"))
                for item in data.structured_content["items"]
            }
            assert listed == {"file://example", "prompt://guide"}
            read = await client.call_tool("mcp_resources_read", {"uri": "prompt://guide"})
            assert "prompt message" in read.content[0].text


async def test_run_stdio_matches_http_options(registry, client, monkeypatch):
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/templates/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "prompts/list"},
    ]
    url = "/mcp?mcp=2025-11-25&resources=native&resources=tool&prompts=resource&prompts=native"
    expected = []
    for message in messages:
        response = await client.post(url, json=message)
        expected.append((await response.json())["result"])

    async def reader():
        return feed(*messages)

    replies = []
    monkeypatch.setattr(stdio, "stdin_reader", reader)
    monkeypatch.setattr(stdio, "write_stdout", replies.append)
    await stdio.run_stdio(
        registry,
        mcp="2025-11-25",
        resources={"native", "tool"},
        prompts={"native", "resource"},
    )
    assert [reply["result"] for reply in replies] == expected
    assert expected[0]["protocolVersion"] == "2025-11-25"
    assert "mcp_resources_read" in {tool["name"] for tool in expected[1]["tools"]}
    assert any(
        item["uriTemplate"].startswith("prompt://greet")
        for item in expected[2]["resourceTemplates"]
    )


@pytest.mark.parametrize("option", ["tools", "resources", "prompts", "extensions"])
@pytest.mark.parametrize("value", ["unknown", {"native", "unknown"}])
async def test_serve_stdio_rejects_an_unknown_mode(option, value):
    with pytest.raises(ValueError, match=option):
        await serve_stdio(Registry("test", "1"), feed(), lambda reply: None, **{option: value})


@pytest.mark.parametrize("mcp", ["", "1999-01-01", "2025-11-25"])
async def test_stdio_pin_must_be_in_the_adapter_set(mcp):
    adapters = AdapterSet([AdapterSet.default().by_version["2025-03-26"]])
    with pytest.raises(ValueError, match="mcp"):
        await serve_stdio(
            Registry("test", "1"), feed(), lambda reply: None, adapters=adapters, mcp=mcp
        )


async def test_stdio_pin_still_checks_version_metadata():
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    meta = {"io.modelcontextprotocol/protocolVersion": 1}
    replies = []
    reader = feed(ping, {**ping, "id": 2, "params": {"_meta": meta}})
    await serve_stdio(Registry("test", "1"), reader, replies.append, mcp="2025-11-25")
    assert replies[0]["result"] == {}
    assert "protocol version" in replies[1]["error"]["message"]


async def test_stdio_extension_modes():
    assert StdioRequest().extensions is None
    assert StdioRequest(extensions="native").extensions == "native"
    assert StdioRequest(extensions={"native", "core"}).extensions == "core"


@pytest.mark.parametrize("version", AdapterSet.default().versions)
async def test_a_handler_uses_the_revision_the_client_requested(version):
    registry = Registry("revision", "1.0")

    @registry.tool
    async def revision(args: Nothing, ex: Exchange) -> str:
        """Report the adapter that serves this call."""
        return ex.adapter.version

    async with connect(registry, adapter=version) as client:
        answered = await client.call_tool("revision", {})
    assert answered.content[0].text == version


async def test_a_malformed_revision_gets_a_protocol_error():
    outputs = []
    reader = feed(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": ["2025-11-25"]},
        }
    )
    await serve_stdio(Registry("revision", "1.0"), reader, outputs.append)
    assert outputs[0]["error"]["code"] == -32602


async def test_initialize_and_call_tool(registry):
    outputs: list[Mapping[str, Any]] = []
    reader = feed(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "add", "arguments": {"a": 2, "b": 3}},
        },
    )
    await serve_stdio(registry, reader, outputs.append)

    assert outputs[0]["result"]["protocolVersion"] == "2025-11-25"
    assert outputs[1]["result"]["structuredContent"] == {"result": 5}


async def test_notification_gets_no_reply(registry):
    outputs: list[Mapping[str, Any]] = []
    reader = feed(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    )
    await serve_stdio(registry, reader, outputs.append)

    assert len(outputs) == 1  # only the initialize reply -- the notification gets none


class CountingAdapterSet(AdapterSet):
    """Record adapter selections to verify legacy connection pinning."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seen: list[Any] = []

    def select(self, pre: Any) -> Any:
        self.seen.append(pre)
        return super().select(pre)


@asynccontextmanager
async def batch_server(registry, **options):
    reader = asyncio.StreamReader()
    output = asyncio.Queue()
    server = asyncio.create_task(serve_stdio(registry, reader, output.put_nowait, **options))

    def send(message):
        reader.feed_data((json.dumps(message) + "\n").encode())

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        assert (await output.get())["id"] == 1
        yield send, output
    finally:
        reader.feed_eof()
        await server


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "2", None])
async def test_invalid_batch_concurrency(registry, value):
    with pytest.raises(ValueError, match="batch_concurrency"):
        await serve_stdio(registry, feed(), lambda reply: None, batch_concurrency=value)


@pytest.mark.parametrize(("options", "expected"), [({}, 4), ({"batch_concurrency": 1}, 1)])
async def test_batch_concurrency(options, expected):
    registry = Registry("test", "1")
    active = peak = 0

    @registry.tool
    async def work(args: Nothing):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return "done"

    async with batch_server(registry, **options) as (send, output):
        send(
            [
                {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "work"}}
                for i in range(2, 8)
            ]
        )
        assert [reply["id"] for reply in await output.get()] == list(range(2, 8))
        assert peak == expected


async def test_batch_line_has_one_response_array(registry):
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    async with batch_server(registry) as (send, output):
        send([ready])
        send([ping, ready, {**ping, "id": 3, "method": "unknown"}])
        replies = await output.get()
        assert [reply["id"] for reply in replies] == [2, 3]
        assert replies[0]["result"] == {}
        assert replies[1]["error"]["code"] == -32601
        send([ping])
        assert await output.get() == [replies[0]]
    assert output.empty()


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("tools/call", {"name": "slow"}),
        ("resources/read", {"uri": "file://slow"}),
    ],
)
async def test_cancelling_a_batch_item_keeps_sibling_replies(method, params):
    registry = Registry("test", "1")
    started = asyncio.Event()

    @registry.resource("file://slow")
    @registry.tool
    async def slow(args: Nothing):
        started.set()
        await asyncio.Event().wait()

    async with batch_server(registry) as (send, output):
        send(
            [
                {"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
                {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            ]
        )
        await started.wait()
        send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}})
        assert [reply["id"] for reply in await output.get()] == [3]


async def test_cancel_a_queued_batch_request():
    registry = Registry("test", "1")
    started = asyncio.Event()
    calls = []

    @registry.tool
    async def work(args: Nothing, ex: Exchange):
        calls.append(ex.id)
        started.set()
        if ex.id == 2:
            await asyncio.Event().wait()
        return "done"

    async with batch_server(registry, batch_concurrency=1) as (send, output):
        send(
            [
                {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "work"}}
                for i in (2, 3, 4)
            ]
        )
        await started.wait()
        for request_id in (3, 2):
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": request_id},
                }
            )
        assert [reply["id"] for reply in await output.get()] == [4]
        assert calls == [2, 4]


async def test_adapter_is_selected_once_per_session(registry):
    """Legacy stdio keeps the initially selected adapter."""
    adapters = CountingAdapterSet.default()

    outputs: list[Mapping[str, Any]] = []
    reader = feed(
        {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}},
    )
    await serve_stdio(registry, reader, outputs.append, adapters=adapters)

    assert len(adapters.seen) == 1
    assert len(outputs) == 3


async def test_malformed_first_message_falls_back_cleanly(registry):
    """Report PARSE using the fallback codec, without HTTP header checks."""
    outputs: list[Mapping[str, Any]] = []
    reader = asyncio.StreamReader()
    reader.feed_data(b"not json at all\n")
    reader.feed_eof()

    await serve_stdio(registry, reader, outputs.append)

    assert len(outputs) == 1
    assert outputs[0]["error"]["code"] == -32700


async def test_call_tool_bad_arguments_is_a_result_not_an_error(registry):
    outputs: list[Mapping[str, Any]] = []
    reader = feed(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "add", "arguments": {"a": "not-a-number"}},
        },
    )
    await serve_stdio(registry, reader, outputs.append)

    assert "error" not in outputs[1]
    assert outputs[1]["result"]["isError"] is True


async def test_empty_input_produces_no_output(registry):
    outputs: list[Mapping[str, Any]] = []
    reader = asyncio.StreamReader()
    reader.feed_eof()
    await serve_stdio(registry, reader, outputs.append)
    assert outputs == []


@pytest.mark.parametrize(
    ("version", "params_meta"),
    [
        ("2025-11-25", None),
        (
            "2026-07-28",
            {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        ),
    ],
)
async def test_streaming_tool_reports_progress_on_every_revision(registry, version, params_meta):
    """Both sequential and concurrent execution paths must attach a notification channel."""
    outputs: list[Mapping[str, Any]] = []
    call_params: dict[str, Any] = {"name": "counter", "arguments": {"a": 0, "b": 3}}
    if params_meta is not None:
        call_params["_meta"] = params_meta
    messages: list[dict[str, Any]] = []
    if params_meta is None:
        messages.append(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": version},
            }
        )
    messages.append({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call_params})

    await serve_stdio(registry, feed(*messages), outputs.append, adapters=AdapterSet.default())

    progress = [m for m in outputs if m.get("method") == "notifications/progress"]
    assert len(progress) == 3
    assert [m["params"]["progress"] for m in progress] == [0, 1, 2]
    assert outputs[-1]["id"] == 2


async def test_a_listing_pages_over_stdio_too(registry):
    """Paging is the dispatcher's, so a transport without HTTP has it too."""
    registry.page_size = 1
    outputs: list[Mapping[str, Any]] = []
    reader = feed(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    await serve_stdio(registry, reader, outputs.append)

    first = outputs[1]["result"]
    assert len(first["tools"]) == 1
    cursor = first["nextCursor"]
    assert cursor

    outputs.clear()
    reader = feed(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"cursor": cursor}},
    )
    await serve_stdio(registry, reader, outputs.append)

    second = outputs[1]["result"]
    assert len(second["tools"]) == 1
    assert second["tools"][0]["name"] > first["tools"][0]["name"], "the page after, in order"


async def test_stdin_reader_reads_the_process_stdin(monkeypatch):
    """Read one line through `stdin_reader`, from a thread of its own.

    The thread runs `asyncio.run`, so it has no thread-default loop. That is
    the condition under which a loop lookup can pick the wrong loop, and the
    run must stay free of deprecation warnings.
    """
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"hello\n")
    os.close(write_fd)
    seen: list[bytes] = []

    def in_its_own_thread() -> None:
        async def attach() -> bytes:
            with warnings.catch_warnings():
                warnings.simplefilter("error", DeprecationWarning)
                reader = await stdin_reader()
            return await reader.readline()

        seen.append(asyncio.run(attach()))

    with open(read_fd, "rb", buffering=0) as pipe:
        monkeypatch.setattr(sys, "stdin", pipe)
        await asyncio.to_thread(in_its_own_thread)

    assert seen == [b"hello\n"]
