import json

import pytest

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.testing import connect

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


async def test_program():
    registry = Registry("test", "1", extensions=[CodeMode(max_calls=9)])
    async with connect(registry) as client:
        for value in (7, "hello", True, None, [1, 2], {"a": 5}):
            code = f"print('ignored')\n{value!r}"
            result = await client.call_tool("code_mode", {"code": code})
            assert not result.is_error, result
            assert json.loads(result.content[0].text) == value
            assert result.structured_content == value

        code = "import sandbox\nbefore=sandbox.budget()\nsum(range(4))\n[before, sandbox.budget()]"
        result = await client.call_tool("code_mode", {"code": code})
        before, after = result.structured_content
        assert before == after
        assert before["max_calls"] == 9
        assert before["max_total_sleep_secs"] == 0
        assert "usage" not in before


async def test_large_call_budget(run_code):
    registry = Registry("test", "1", extensions=[CodeMode(max_calls=10_000)])
    budget = await run_code(
        registry,
        """
import sandbox
limits = sandbox.budget()
for _ in range(limits["max_calls"] - 1):
    sandbox.tools()
limits
""",
    )
    assert budget["max_calls"] == 10_000
    assert budget["max_suspensions"] == 30_000


@pytest.mark.parametrize("code", ["{1: 'a', '1': 'b'}", "[{None: 1}]", "{'x': {2.5: 1}}"])
async def test_json_keys_must_be_strings(run_code, code):
    registry = Registry("test", "1", extensions=[CodeMode()])
    error = await run_code(registry, code, error=True)
    assert "JSON object keys must be strings" in error


async def test_small_output_limit(run_code):
    registry = Registry("test", "1", extensions=[CodeMode(max_output_bytes=12)])
    assert await run_code(registry, "'é'*7", error=True) == "Output exceeds 12 bytes."


async def test_errors_and_recovery():
    mode = CodeMode(max_processes=1, timeout=0.5, max_code_bytes=64, max_output_bytes=1024)
    registry = Registry("test", "1", extensions=[mode])
    async with connect(registry) as client:
        for source, message in (
            ("x =", "expression"),
            ("1/0", "ZeroDivisionError"),
            ("b'bad'", "JSON"),
            ("float('nan')", "JSON"),
            ("raise ValueError('é' * 513)", "Error message exceeds 1024 bytes"),
            ("raise ValueError('a' * 600 + ' final detail')", "final detail"),
            ("#" + "é" * 32, "64 bytes"),
            ("import sandbox\nsandbox.usage()", "AttributeError"),
            ("import time\ntime.sleep(1)", "Positive sleep durations are disabled"),
            ("import asyncio\nawait asyncio.sleep(1)", "Positive sleep durations are disabled"),
            ("while True: pass", "before you retry"),
        ):
            result = await client.call_tool("code_mode", {"code": source})
            assert result.is_error, result
            error = result.content[0].text
            assert message in error, error
            assert "Traceback" not in error
        result = await client.call_tool("code_mode", {"code": "6*7"})
        assert result.structured_content == 42
