import asyncio
import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.testing import connect, over_http

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


async def test_no_host_access(tmp_path, monkeypatch, run_code):
    file = tmp_path / "data"
    file.write_text("test data")
    monkeypatch.setenv("SANDBOX_CHECK", "test data")
    registry = Registry("test", "1", extensions=[CodeMode()])
    for code in (
        f"open({str(file)!r}).read()",
        "import os\nos.getenv('SANDBOX_CHECK')",
        "import socket",
        "import subprocess",
        "import tools\nawait tools.call('code_mode',code='1')",
    ):
        error = await run_code(registry, code, error=True)
        assert "test data" not in error
    assert await run_code(registry, "6*7") == 42


@pytest.mark.timeout(8)
@pytest.mark.parametrize("disconnect", [True, False])
async def test_cancel_callbacks(disconnect):
    registry = Registry("test", "1", extensions=[CodeMode(timeout=1, max_processes=1)])
    started = asyncio.Event()
    finished = asyncio.Event()
    writes = []

    @registry.tool
    async def write(args: Empty):
        writes.append(1)
        return True

    @registry.tool
    async def wait(args: Empty):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async with over_http(registry) as client:
        code = "import tools\nawait tools.write()\nawait tools.wait()"
        task = asyncio.create_task(client.call_tool("code_mode", {"code": code}))
        await asyncio.wait_for(started.wait(), 2)
        if disconnect:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.is_error and "Changes may persist" in result.content[0].text
        await asyncio.wait_for(finished.wait(), 0.6)
        assert writes == [1]
        assert (await client.call_tool("code_mode", {"code": "6*7"})).structured_content == 42


async def test_cancel_queue():
    registry = Registry("test", "1", extensions=[CodeMode(max_processes=1, timeout=2)])
    runtime = registry.code_mode
    async with connect(registry) as client:
        async with runtime.session():

            async def waiting():
                async with runtime.session():
                    pytest.fail("A cancelled checkout ran.")

            pending = asyncio.create_task(waiting())
            await asyncio.sleep(0)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert (await client.call_tool("code_mode", {"code": "1"})).structured_content == 1


@pytest.mark.parametrize("adapter", ["2024-11-05", "2025-11-25"])
async def test_stdio_can_process_another_request(adapter):
    registry = Registry("test", "1", extensions=[CodeMode(timeout=3)])
    started, release = asyncio.Event(), asyncio.Event()

    @registry.tool
    async def hold(args: Empty):
        started.set()
        await release.wait()
        return "ok"

    async with connect(registry, adapter=adapter) as client:

        def send(key, code):
            client.write_line(
                {
                    "jsonrpc": "2.0",
                    "id": key,
                    "method": "tools/call",
                    "params": {"name": "code_mode", "arguments": {"code": code}},
                }
            )

        send("slow", "import tools\nawait tools.hold()")
        try:
            await asyncio.wait_for(started.wait(), 2)
            send("fast", "6*7")
            fast = json.loads(await asyncio.wait_for(client.reader.readline(), 1))
            assert fast["id"] == "fast" and fast["result"]["content"][0]["text"] == "42"
        finally:
            release.set()
        assert json.loads(await asyncio.wait_for(client.reader.readline(), 1))["id"] == "slow"


async def test_large_data_and_recovery():
    registry = Registry("test", "1", extensions=[CodeMode(memory_limit=4 * 1024 * 1024)])

    @registry.tool
    async def rejected(args: Empty):
        pytest.fail("The callback received oversized input.")

    async with connect(registry) as client:
        for code in (
            "'x' * (8 * 1024 * 1024)",
            "import tools\nawait tools.rejected(data='x' * 1100000)",
            "['x' * 1024] * 512",
        ):
            result = await client.call_tool("code_mode", {"code": code})
            assert result.is_error
        assert (await client.call_tool("code_mode", {"code": "1"})).structured_content == 1
