import asyncio

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import NeedInput, Registry, elicit
from aiohttp_tiny_mcp.testing import connect

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402
from aiohttp_tiny_mcp.monty.bindings import Bindings  # noqa: E402
from aiohttp_tiny_mcp.monty.execution import Checkpoint, execute  # noqa: E402


class Empty(BaseModel):
    pass


async def test_transfer_between_workers():
    parents = []
    writes = []

    async def capture(ex, handler):
        parents.append(ex)
        return await handler(ex)

    mode = CodeMode(max_calls=4, max_processes=1)
    registry = Registry("test", "1", extensions=[mode], middlewares=[capture])
    runtime = registry.code_mode
    assert runtime is not None
    program_id = "a" * 32
    code = """
import tools
x = await tools.write()
y = await tools.confirm()
try:
    await tools.confirm()
except ToolError as exc:
    error = str(exc)
[x, y, error, await tools.read()]
"""

    @registry.tool
    async def write(args: Empty):
        writes.append(1)
        return 12

    @registry.tool
    async def read(args: Empty):
        return 34

    async def resume(key, pending):
        assert pending.state == {"id": 1}
        if checkpoint.remaining == 1:
            raise RuntimeError("Declined")
        return True

    async with connect(registry) as client:
        await client.call_tool("code_mode", {"code": "1"})

        def bindings():
            host = Bindings(mode, parents[0])

            async def confirm():
                host.count_call()
                raise NeedInput({"yes": elicit("Continue?")}, {"id": 1})

            host.tool_functions["confirm"] = confirm
            return host

        # Each worker has a new process and new host functions.
        host = bindings()
        checkpoint = await execute(runtime, host, code, program_id=program_id)
        assert isinstance(checkpoint, Checkpoint)
        assert checkpoint.remaining == 2
        await runtime.aclose()
        restored = Checkpoint.model_validate_json(checkpoint.model_dump_json())
        host = bindings()
        checkpoint = await execute(runtime, host, code, restored, resume, program_id=program_id)
        assert checkpoint.seconds < restored.seconds
        assert checkpoint.remaining == 1
        await runtime.aclose()
        result = await execute(runtime, bindings(), code, checkpoint, resume, program_id=program_id)
        assert result == [
            12,
            True,
            "Declined",
            34,
        ]
        assert writes == [1]

        async def hold(key, pending):
            await asyncio.Event().wait()

        checkpoint.seconds = 0.1
        with pytest.raises(TimeoutError):
            await execute(runtime, bindings(), code, checkpoint, hold, program_id=program_id)
