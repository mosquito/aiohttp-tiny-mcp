"""A tool gives its result at once or a task, and each client reads both answers."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Exchange, Registry, TaskHandle, TaskMaybe
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.protocol.models import CallToolResult, TaskStatus
from aiohttp_tiny_mcp.server.specs import TASK_CHOICE_HINT, Bound, ToolSpec
from aiohttp_tiny_mcp.testing import pick, serving

pytestmark = pytest.mark.timeout(15)

MODERN = "2026-07-28"
DECLARED = {TASKS_EXTENSION: {}}


class Args(BaseModel):
    pages: int = 1


class Report(BaseModel):
    pages: int


def drafts(**settings: Any) -> tuple[Registry, asyncio.Event]:
    """A registry with a tool that gives a short report at once and a long one as a task."""
    registry = Registry("drafts", "1")
    registry.extension(Tasks(**settings))
    release = asyncio.Event()

    async def write(pages: int) -> Report:
        await release.wait()
        return Report(pages=pages)

    @registry.tool
    async def draft(args: Args, ex: Exchange) -> TaskMaybe[Report]:
        """Write a report."""
        if args.pages <= 2 or not ex.can_create_task:
            return Report(pages=args.pages)
        return await ex.create_task(write(args.pages))

    return registry, release


async def opened(url: str, version: str, **settings: Any) -> Client:
    client = Client(url, pick(version), **settings)
    await client.__aenter__()
    if version != MODERN:
        await client.initialize()
    return client


# --- The annotation ---------------------------------------------------------


async def plain_union(args: Args) -> Report | TaskHandle[Report]: ...


async def alias(args: Args) -> TaskMaybe[Report]: ...


@pytest.mark.parametrize("fn", [plain_union, alias], ids=["union", "alias"])
def test_both_spellings_declare_a_result_or_a_task(fn):
    bound = Bound.of(fn)
    assert bound.can_return_task
    assert not bound.returns_task
    assert bound.task_result is Report
    assert bound.structured
    spec = ToolSpec.build(fn)
    assert spec.task_optional and not spec.task
    assert spec.output_schema is not None
    assert set(spec.output_schema["properties"]) == {"pages"}


async def optional_text(args: Args) -> str | None: ...


async def optional_report(args: Args) -> Report | None: ...


async def two_results(args: Args) -> Report | str: ...


async def only_handle(args: Args) -> TaskHandle[Report]: ...


@pytest.mark.parametrize("fn", [optional_text, optional_report, two_results, only_handle])
def test_other_annotations_are_not_a_choice(fn):
    assert not Bound.of(fn).can_return_task
    assert not ToolSpec.build(fn).task_optional


def test_a_choice_needs_the_tasks_extension():
    registry = Registry("drafts", "1")
    with pytest.raises(TypeError, match="Tasks"):
        registry.tool(alias)


# --- A client with native Tasks ---------------------------------------------


async def test_a_native_client_gets_the_result_or_a_task():
    registry, release = drafts()
    async with serving(registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            listed = {tool.name: tool for tool in await client.list_tools()}
            assert set(listed["draft"].output_schema["properties"]) == {"pages"}
            assert TASK_CHOICE_HINT not in listed["draft"].description

            now = await client.call_tool("draft", {"pages": 1})
            assert isinstance(now, CallToolResult)
            assert now.structured_content == {"pages": 1}

            created = await client.call_tool("draft", {"pages": 5})
            assert created["resultType"] == "task"
            release.set()
            for _ in range(200):
                state = await client.request_method("tasks/get", {"taskId": created["taskId"]})
                if state["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert state["result"]["structuredContent"] == {"pages": 5}
        finally:
            await client.__aexit__(None, None, None)


# --- A client that reads a task with the tools -------------------------------


@pytest.mark.parametrize("version", [MODERN, "2025-11-25"])
async def test_a_client_with_the_task_tools_gets_the_result_or_a_handle(version):
    registry, release = drafts()
    async with serving(registry) as url:
        client = await opened(url, version)
        try:
            listed = {tool.name: tool for tool in await client.list_tools()}
            assert {"mcp_task_get", "mcp_task_cancel"} <= set(listed)
            assert listed["draft"].description.endswith(TASK_CHOICE_HINT)
            schema = listed["draft"].output_schema
            if version == MODERN:
                assert len(schema["anyOf"]) == 2
            else:
                # An older revision cannot carry a union, thus it gets no schema.
                assert schema is None

            now = await client.call_tool("draft", {"pages": 2})
            assert now.structured_content == {"pages": 2}
            assert client.task(now) is None

            handle = await client.call_tool("draft", {"pages": 5})
            assert "mcp_task_get" in handle.content[0].text
            task_id = handle.structured_content["taskId"]
            release.set()
            done = await client.call_tool("mcp_task_get", {"task_id": task_id, "wait": 5})
            assert not done.is_error
            assert done.structured_content == {"pages": 5}
        finally:
            await client.__aexit__(None, None, None)


async def test_the_listing_of_the_tools_does_not_change_the_native_listing():
    registry, _ = drafts()
    async with serving(registry) as url:
        tools = await opened(url, MODERN)
        native = await opened(url, MODERN, extensions=DECLARED)
        try:
            first = {tool.name: tool for tool in await tools.list_tools()}["draft"]
            second = {tool.name: tool for tool in await native.list_tools()}["draft"]
        finally:
            await tools.__aexit__(None, None, None)
            await native.__aexit__(None, None, None)
    assert "anyOf" in first.output_schema
    assert "anyOf" not in second.output_schema
    assert registry.tools["draft"].description == "Write a report."


# --- A client that cannot read a task ----------------------------------------


async def test_a_client_that_cannot_read_a_task_gets_the_result():
    registry, _ = drafts(tools=False)
    async with serving(registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            listed = {tool.name: tool for tool in await client.list_tools()}
            assert "mcp_task_get" not in listed
            assert TASK_CHOICE_HINT not in listed["draft"].description
            assert set(listed["draft"].output_schema["properties"]) == {"pages"}
            result = await client.call_tool("draft", {"pages": 5})
            assert result.structured_content == {"pages": 5}
        finally:
            await client.__aexit__(None, None, None)


async def test_a_task_for_a_client_that_cannot_read_it_is_a_tool_error():
    registry = Registry("drafts", "1")
    registry.extension(Tasks(tools=False))

    @registry.tool
    async def careless(args: Args, ex: Exchange) -> TaskMaybe[Report]:
        """Create a task without a check."""
        return await ex.create_task_handle()

    async with serving(registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            result = await client.call_tool("careless", {})
        finally:
            await client.__aexit__(None, None, None)
    assert result.is_error
    assert "can_create_task" in result.content[0].text


async def test_a_result_at_once_cancels_a_task_that_the_call_created():
    registry = Registry("drafts", "1")
    registry.extension(Tasks())
    created: list[str] = []

    @registry.tool
    async def undecided(args: Args, ex: Exchange) -> TaskMaybe[Report]:
        """Create a task, then give the result at once."""
        created.append((await ex.create_task_handle()).task_id)
        return Report(pages=args.pages)

    async with serving(registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            result = await client.call_tool("undecided", {"pages": 3})
        finally:
            await client.__aexit__(None, None, None)
    assert result.structured_content == {"pages": 3}
    record = await registry.tasks.find(created[0])
    assert record is not None and record.status is TaskStatus.CANCELLED
