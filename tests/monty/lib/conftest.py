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


@pytest.fixture(scope="module")
def host_modules():
    """Return fake host modules, such as `_tools` and `_jobs`, by module name.

    Each module maps a function name to an async function on the host. A test
    module overrides this fixture to test sandbox code that calls the host.
    A fake `_jobs` module also makes the `tasks` module available.
    """
    return {}


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def monty_env(host_modules):
    """Start one Code Mode server and one client for the tests of a module.

    A test that uses it must run in the event loop of the module. Mark the
    module with `pytest.mark.asyncio(loop_scope="module")`.
    """
    pytest.importorskip("pydantic_monty")
    from aiohttp_tiny_mcp.monty import CodeMode
    from aiohttp_tiny_mcp.monty.bindings import Bindings
    from aiohttp_tiny_mcp.monty.runtime import monty

    modules = Bindings.modules
    start = Bindings.__init__

    def fake_modules(self):
        fakes = {
            name: monty.ExternalModule(dict(functions)) for name, functions in host_modules.items()
        }
        return {**modules(self), **fakes}

    def fake_start(self, *args, **kwargs):
        start(self, *args, **kwargs)
        self.has_jobs = self.has_jobs or "_jobs" in host_modules

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Bindings, "modules", fake_modules)
        patch.setattr(Bindings, "__init__", fake_start)
        async with connect(Registry("test", "1", extensions=[CodeMode()])) as client:
            yield client


@pytest.fixture
def monty(monty_env):
    """Run a program in the sandbox. Return its result as a decoded JSON value.

    The program is source text, or a function whose body is the program. Use
    `async def` for a body that awaits. The body runs alone: it cannot use a
    name from the test module. A program that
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
