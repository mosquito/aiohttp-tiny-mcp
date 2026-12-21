import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.testing import connect

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


async def echo(args: Empty) -> str:
    return "ok"


async def test_registration():
    registry = Registry("test", "1", extensions=[CodeMode()])
    registry.tool(echo)
    async with connect(registry) as client:
        tools = {item.name: item for item in await client.list_tools()}
        assert tools.keys() == {"code_mode", "echo"}
        tool = tools["code_mode"]
        assert tool.input_schema["required"] == ["code"]
        assert tool.annotations == {"destructiveHint": True, "readOnlyHint": False}
        assert not (await client.call_tool("echo", {})).is_error


def test_conflicts():
    first = Registry("test", "1")
    first.tool(echo, name="code_mode")
    with pytest.raises(ValueError, match="duplicate tool"):
        first.extension(CodeMode())
    second = Registry("test", "1", extensions=[CodeMode()])
    with pytest.raises(ValueError, match="duplicate tool"):
        second.tool(echo, name="code_mode")


def test_suspension_limits():
    limits = CodeMode().limits
    assert limits.max_processes == 32
    assert limits.timeout == limits.interpreter()["max_feed_duration_secs"] == 60
    assert limits.turn_timeout == limits.interpreter()["max_turn_duration_secs"] == 0.5
    assert limits.budget()["turn_timeout"] == 0.5
    assert CodeMode(timeout=0.2).limits.interpreter()["max_turn_duration_secs"] == 0.2
    assert limits.memory_limit == limits.interpreter()["max_memory"] == 64 * 1024 * 1024
    assert limits.max_calls == 1024
    assert limits.concurrency == 8
    assert limits.budget()["max_suspensions"] == 4096
    assert CodeMode(max_calls=1).limits.budget()["max_suspensions"] == 1024

    custom = CodeMode(max_calls=10_000, max_suspensions=4096).limits
    assert custom.interpreter()["max_suspensions"] == custom.budget()["max_suspensions"] == 4096
    with pytest.raises(ValueError):
        CodeMode(max_suspensions=0)


def test_independent_filters_and_limits():
    addresses = {"data://item/{name}"}
    mode = CodeMode(tools=set(), resources=addresses, max_calls=5)
    addresses.clear()
    assert mode.tool_names == frozenset()
    assert mode.resource_uris == {"data://item/{name}"}
    assert mode.prompt_names is None
    assert mode.limits.max_calls == 5
    assert mode.limits.max_code_bytes == 65536
    assert mode.limits.max_argument_bytes == 262144
    assert mode.limits.max_result_bytes == 1048576
    assert mode.limits.max_output_bytes == 262144
    with pytest.raises(ValueError):
        CodeMode(max_calls=0)
    with pytest.raises(ValueError):
        CodeMode(timeout=float("inf"))
    with pytest.raises(TypeError):
        CodeMode(tools="echo")
