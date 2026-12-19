import asyncio

import pytest

from aiohttp_tiny_mcp import Client, Registry
from aiohttp_tiny_mcp.testing import connect, serving

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402

PROGRAM = """
import sandbox
await sandbox.log("info", "quiet")
await sandbox.log("warning", {"item": 3})
await sandbox.progress(1, 2, "working")
42
"""


async def test_progress_and_logs():
    registry = Registry("test", "1", extensions=[CodeMode()])
    async with serving(registry) as url:

        async def run(token):
            notices = []
            async with Client(url, log_level="warning", on_notification=notices.append) as client:
                await client.initialize()
                result = await client.request_method(
                    "tools/call",
                    {
                        "name": "code_mode",
                        "arguments": {"code": PROGRAM},
                        "_meta": {"progressToken": token},
                    },
                    name="code_mode",
                )
                assert result["structuredContent"] == 42
            logs = [n["params"] for n in notices if n["method"] == "notifications/message"]
            assert logs == [{"level": "warning", "data": {"item": 3}}]
            progress = [n["params"] for n in notices if n["method"] == "notifications/progress"]
            assert len(progress) == 1
            assert progress[0]["progressToken"] == token
            assert progress[0]["progress"] == 1

        await asyncio.gather(run("alpha"), run(0))


async def test_missing_token_and_no_channel():
    parents = []

    async def capture(ex, handler):
        if ex.call.target == "code_mode":
            parents.append(ex)
        return await handler(ex)

    mode = CodeMode()
    registry = Registry("test", "1", extensions=[mode], middlewares=[capture])
    async with connect(registry) as client:
        notices = []
        client.on_notification = notices.append
        result = await client.call_tool("code_mode", {"code": PROGRAM})
        assert result.structured_content == 42
        assert notices[0]["params"]["progressToken"] == parents[0].id
        result = await client.call_tool(
            "code_mode", {"code": "import sandbox\nawait sandbox.progress(1,token='other')"}
        )
        assert result.is_error and len(notices) == 1
        ex = parents[0]
        from aiohttp_tiny_mcp.monty.bindings import Bindings

        bindings = Bindings(mode, ex)
        ex.cancel()
        await bindings.progress(2)
        assert len(notices) == 1
        ex.send = None
        await bindings.progress(3)
        await bindings.log("warning", "ignored")
        assert len(notices) == 1
