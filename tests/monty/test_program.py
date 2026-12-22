import asyncio
import json
import logging
import re

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.testing import connect

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode, Limits  # noqa: E402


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


UNSUPPORTED_SYNTAX = {
    "del": "d = {}\ndel d['key']",
    "yield": "def f():\n    yield 1",
    "async for": "async def f(xs):\n    async for x in xs:\n        pass",
    "async with": "async def f(x):\n    async with x:\n        pass",
    "@property": "class C:\n    @property\n    def x(self): return 1",
    "@staticmethod": "class C:\n    @staticmethod\n    def x(): return 1",
    "@classmethod": "class C:\n    @classmethod\n    def x(cls): return 1",
    "except*": "try:\n    pass\nexcept* ValueError:\n    pass",
}

RUNTIME_ERRORS = {
    "super()": ("class C:\n    def __init__(self): super().__init__()\nC()", "NameError"),
    "Exception": ("class E(Exception): pass", "TypeError"),
    "str.lower": ("sorted(['B', 'a'], key=str.lower)", "AttributeError"),
    "re.sub": ("import re\nre.sub('a', lambda m: 'b', 'a')", "TypeError"),
    "dir": ("dir([])", "NameError"),
    "vars": ("vars()", "NameError"),
    "callable": ("callable(str)", "NameError"),
    "asyncio.wait_for": ("import asyncio\nasyncio.wait_for", "AttributeError"),
    "asyncio.Semaphore": ("import asyncio\nasyncio.Semaphore", "AttributeError"),
    "asyncio.TaskGroup": ("import asyncio\nasyncio.TaskGroup", "AttributeError"),
    "dataclasses.asdict": ("import dataclasses\ndataclasses.asdict", "AttributeError"),
    "collections.OrderedDict": ("from collections import OrderedDict", "ImportError"),
}


def test_python_subset_coverage():
    section = CodeMode.GUIDE.split("## Python subset\n", 1)[1].split("\n## ", 1)[0]
    examples = {"print", "d.pop(k, None)", "Base.__init__(self)", "key=lambda s: s.lower()"}
    assert (
        set(re.findall(r"`([^`]+)`", section))
        == UNSUPPORTED_SYNTAX.keys() | RUNTIME_ERRORS.keys() | examples
    )


@pytest.mark.parametrize(
    "code",
    [*UNSUPPORTED_SYNTAX.values(), "async def f(xs):\n    return [x async for x in xs]"],
)
async def test_unsupported_syntax_prevents_execution(run_code, code):
    registry = Registry("test", "1", extensions=[CodeMode()])
    error = await run_code(registry, "return 1\n" + code, error=True)
    assert error.startswith("NotImplementedError:"), error


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        *RUNTIME_ERRORS.values(),
        ("KeyError(1)", "zero or one string"),
        ("ValueError('a', 'b')", "zero or one string"),
    ],
)
async def test_unsupported_operations(run_code, code, expected):
    registry = Registry("test", "1", extensions=[CodeMode()])
    error = await run_code(registry, code + "\n1", error=True)
    assert expected in error, error


async def test_python_subset_alternatives(run_code):
    registry = Registry("test", "1", extensions=[CodeMode()])
    code = """
import re
class Base:
    def __init__(self):
        self.x = 1
class Child(Base):
    def __init__(self):
        Base.__init__(self)

ValueError()
KeyError("key")
d = {"k": 2}
[Child().x, d.pop("k", None), sorted(["B", "a"], key=lambda s: s.lower()), re.sub("a", "b", "a")]
"""
    assert await run_code(registry, code) == [1, 2, ["a", "B"], "b"]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("for i in range(5):\n    if i == 2:\n        return {'early': i}\n'late'", {"early": 2}),
        ("import sandbox\nsandbox.tools()\nreturn [1]\n'late'", [1]),
        ("try:\n    return 1\nfinally:\n    x = 2\n'late'", 1),
        ("return\n'late'", None),
    ],
)
async def test_early_return(run_code, code, expected):
    registry = Registry("test", "1", extensions=[CodeMode()])
    assert await run_code(registry, code) == expected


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
    assert budget["max_suspensions"] == 40_000


class Size(BaseModel):
    size: int = 1


async def test_default_call_limit(run_code):
    registry = Registry("test", "1", extensions=[CodeMode()])
    calls = 0

    @registry.tool
    async def count(args: Size):
        nonlocal calls
        calls += 1
        return calls

    program = "import tools\nfor i in range(1024):\n    result = await tools.count()\n"
    assert await run_code(registry, program + "result") == 1024
    calls = 0
    assert "call limit" in await run_code(registry, program + "await tools.count()", error=True)
    assert calls == 1024


async def test_default_result_limits(run_code):
    registry = Registry("test", "1", extensions=[CodeMode()])

    @registry.tool
    async def data(args: Size):
        return "a" * args.size

    # The JSON string includes two quotation marks.
    code = "import tools\nlen(await tools.data(size=1048574))"
    assert await run_code(registry, code) == 1048574
    error = await run_code(registry, code.replace("1048574", "1048575"), error=True)
    assert "Result exceeds 1048576 bytes" in error
    error = await run_code(registry, "'a' * 262143", error=True)
    assert "Output exceeds 262144 bytes" in error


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


@pytest.mark.parametrize(
    "code",
    [
        "while True:\n    pass\n",
        "try:\n    while True:\n        pass\nexcept BaseException:\n    'caught'\n",
    ],
)
async def test_turn_timeout_stops_a_loop(code):
    registry = Registry("test", "1", extensions=[CodeMode(timeout=30, turn_timeout=0.2)])
    async with connect(registry) as client:
        start = asyncio.get_running_loop().time()
        result = await client.call_tool("code_mode", {"code": code})
    assert result.is_error
    assert result.content[0].text.startswith("TimeoutError: turn time limit exceeded")
    assert asyncio.get_running_loop().time() - start < 10


@pytest.mark.parametrize(
    ("feed", "turn", "text"),
    [(30, 0.2, "turn time limit exceeded"), (0.2, 30, "feed time limit exceeded")],
)
async def test_time_limit_keeps_its_text(monkeypatch, feed, turn, text):
    interpreter = Limits.interpreter
    monkeypatch.setattr(
        Limits,
        "interpreter",
        lambda self: {
            **interpreter(self),
            "max_feed_duration_secs": feed,
            "max_turn_duration_secs": turn,
        },
    )
    registry = Registry("test", "1", extensions=[CodeMode(timeout=30, turn_timeout=30)])
    async with connect(registry) as client:
        result = await client.call_tool(
            "code_mode", {"code": "def f():\n    while True:\n        pass\nf()\n"}
        )
    assert result.is_error
    assert result.content[0].text.startswith(f"TimeoutError: {text}")


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("raise TimeoutError('slow sensor')", "TimeoutError: slow sensor"),
        ("def f():\n    raise TimeoutError\nf()", "TimeoutError"),
    ],
)
async def test_program_timeout_error_keeps_its_text(code, text):
    registry = Registry("test", "1", extensions=[CodeMode()])
    async with connect(registry) as client:
        result = await client.call_tool("code_mode", {"code": code})
    assert result.is_error
    assert result.content[0].text == text


async def test_failed_worker_is_logged(caplog):
    registry = Registry("test", "1", extensions=[CodeMode(timeout=3, turn_timeout=0.2)])
    code = "x = 3 ** 2000000\nfor i in range(1000):\n    y = x * x\n1\n"
    with caplog.at_level(logging.WARNING, logger="aiohttp_tiny_mcp.monty"):
        async with connect(registry) as client:
            result = await client.call_tool("code_mode", {"code": code})
    assert result.is_error
    assert result.content[0].text == "The Python worker could not complete the program."
    [record] = [r for r in caplog.records if r.name == "aiohttp_tiny_mcp.monty"]
    assert record.levelno == logging.WARNING
    assert "monty worker" in record.getMessage()


async def test_turn_timeout_excludes_host_calls():
    registry = Registry("test", "1", extensions=[CodeMode(turn_timeout=0.2)])

    class Empty(BaseModel):
        pass

    @registry.tool
    async def slow(args: Empty) -> int:
        await asyncio.sleep(0.1)
        return 1

    async with connect(registry) as client:
        result = await client.call_tool(
            "code_mode", {"code": "import tools\nsum([await tools.slow() for _ in range(5)])"}
        )
    assert result.structured_content == 5
