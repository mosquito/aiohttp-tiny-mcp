"""Run each test function of this directory in the Code Mode sandbox, not on the host."""

import ast
import asyncio

import pytest

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.testing import connect


class SandboxFailure(Exception):
    pass


class SandboxTest(pytest.Item):
    def __init__(self, *, line, **kwargs):
        super().__init__(**kwargs)
        self.line = line

    def runtest(self):
        asyncio.run(self.run())

    async def run(self):
        from aiohttp_tiny_mcp.monty import CodeMode

        code = f"{self.path.read_text(encoding='utf-8')}\n{self.name}()\nTrue"
        async with connect(Registry("test", "1", extensions=[CodeMode()])) as client:
            result = await client.call_tool("code_mode", {"code": code})
        if result.is_error:
            raise SandboxFailure(result.content[0].text)

    def repr_failure(self, excinfo, style=None):
        if isinstance(excinfo.value, SandboxFailure):
            return str(excinfo.value)
        return super().repr_failure(excinfo, style)

    def reportinfo(self):
        return self.path, self.line, self.name


class SandboxModule(pytest.Module):
    def collect(self):
        pytest.importorskip("pydantic_monty")
        # The host cannot import the file: it imports sandbox modules by their file names.
        for node in ast.parse(self.path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                yield SandboxTest.from_parent(self, name=node.name, line=node.lineno - 1)


def pytest_pycollect_makemodule(module_path, parent):
    if module_path.name.startswith("test_"):
        return SandboxModule.from_parent(parent, path=module_path)
    return None
