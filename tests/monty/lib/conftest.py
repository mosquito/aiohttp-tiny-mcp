"""The `monty` fixture runs a program in the Code Mode sandbox and returns its result."""

import ast
import inspect
import json
import textwrap

import pytest
import pytest_asyncio

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.testing import connect


def body(function):
    """Return the source of the body of `function`, without indentation."""
    source = textwrap.dedent(inspect.getsource(function))
    node = ast.parse(source).body[0]
    lines = source.splitlines()[node.body[0].lineno - 1 : node.end_lineno]
    return textwrap.dedent("\n".join(lines))


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def monty_env():
    """Start one Code Mode server and one client for the tests of a module.

    A test that uses it must run in the event loop of the module. Mark the
    module with `pytest.mark.asyncio(loop_scope="module")`.
    """
    pytest.importorskip("pydantic_monty")
    from aiohttp_tiny_mcp.monty import CodeMode

    async with connect(Registry("test", "1", extensions=[CodeMode()])) as client:
        yield client


@pytest.fixture
def monty(monty_env):
    """Run a program in the sandbox. Return its result as a decoded JSON value.

    The program is source text, or a function whose body is the program. The
    body runs alone: it cannot use a name from the test module. A program that
    fails raises AssertionError with the error text.
    """

    async def run(program):
        code = program if isinstance(program, str) else body(program)
        result = await monty_env.call_tool("code_mode", {"code": code})
        text = result.content[0].text
        if result.is_error:
            raise AssertionError(text)
        return json.loads(text)

    return run
