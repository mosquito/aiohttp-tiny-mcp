"""A tool returns a task, and each client reads it in the form that it can use."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from typing import Any

import aiohttp
import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Exchange, Registry, StaticBasicAuth
from aiohttp_tiny_mcp.client.stdio import StdioClient
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.protocol.models import CallToolResult, TaskHandle, TaskStatus
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.testing import every_revision, pick, serving

pytestmark = pytest.mark.timeout(15)

MODERN = "2026-07-28"
ALL = [adapter.version for adapter in AdapterSet.default().adapters]
# The revisions that the HTTP client speaks over Streamable HTTP.
OVER_HTTP = [version for version in ALL if version != "2024-11-05"]
OLDER = [version for version in OVER_HTTP if version != MODERN]
# The revisions that carry structured content.
STRUCTURED = {"2026-07-28", "2025-11-25", "2025-06-18"}
DECLARED = {TASKS_EXTENSION: {}}


class Args(BaseModel):
    pages: int = 3


class Report(BaseModel):
    pages: int
    title: str


class Jobs:
    """A registry with one task tool whose work waits for the test."""

    def __init__(self, **settings: Any) -> None:
        self.registry = Registry("jobs", "1", auth=settings.pop("auth", None))
        self.registry.extension(Tasks(**settings))
        self.release = asyncio.Event()
        self.stopped = asyncio.Event()
        jobs = self

        async def work(pages: int) -> Report:
            try:
                await jobs.release.wait()
            except asyncio.CancelledError:
                jobs.stopped.set()
                raise
            return Report(pages=pages, title="Quarter")

        @self.registry.tool
        async def build_report(args: Args, ex: Exchange) -> TaskHandle[Report]:
            """Build the report as a task."""
            return await ex.create_task(work(args.pages))

        @self.registry.tool
        async def plain(args: Args) -> str:
            """Return at once."""
            return "done"

    async def status(self, task_id: str) -> TaskStatus:
        record = await self.registry.tasks.find(task_id)
        assert record is not None
        return record.status


async def opened(url: str, version: str, **settings: Any) -> Client:
    client = Client(url, pick(version), **settings)
    await client.__aenter__()
    if version != MODERN:
        await client.initialize()
    return client


def basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def task_id_of(result: CallToolResult) -> str:
    assert result.meta is not None
    return result.meta.wire()["dev.aiohttp-tiny-mcp/taskId"]


async def names(client: Client) -> set[str]:
    return {tool.name for tool in await client.list_tools()}


# --- The native form -------------------------------------------------------


async def test_a_declaring_client_gets_the_native_task():
    jobs = Jobs(retention=600, poll_interval=2)
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            created = await client.call_tool("build_report", {"pages": 7})
            assert isinstance(created, dict)
            assert created["resultType"] == "task"
            assert created["status"] == "working"
            assert created["ttlMs"] == 600_000
            assert created["pollIntervalMs"] == 2_000
            assert {"taskId", "createdAt", "lastUpdatedAt"} <= set(created)
            assert "content" not in created
            task_id = created["taskId"]

            working = await client.request_method("tasks/get", {"taskId": task_id})
            assert working["resultType"] == "complete"
            assert working["status"] == "working"
            assert "result" not in working

            jobs.release.set()
            for _ in range(100):
                done = await client.request_method("tasks/get", {"taskId": task_id})
                if done["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert done["status"] == "completed"
            assert done["resultType"] == "complete"
            assert done["result"]["structuredContent"] == {"pages": 7, "title": "Quarter"}
            assert done["result"]["isError"] is False
        finally:
            await client.__aexit__(None, None, None)


async def test_a_declaring_client_sees_the_schema_of_the_final_result():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            listed = await client.request_method("tools/list")
        finally:
            await client.__aexit__(None, None, None)
    tools = {tool["name"]: tool for tool in listed["tools"]}
    assert set(tools) == {"build_report", "plain"}
    assert set(tools["build_report"]["outputSchema"]["properties"]) == {"pages", "title"}
    assert (listed["ttlMs"], listed["cacheScope"]) == (0, "private")


async def test_a_task_method_needs_the_task_id_in_the_name_header():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            created = await client.call_tool("build_report", {})
            task_id = created["taskId"]
            params = {
                "taskId": task_id,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": MODERN,
                    "io.modelcontextprotocol/clientCapabilities": {"extensions": DECLARED},
                },
            }
            body = {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": params}
            headers = {
                "MCP-Protocol-Version": MODERN,
                "Mcp-Method": "tasks/get",
                "Accept": "application/json, text/event-stream",
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=body, headers=headers) as missing:
                    assert missing.status == 400
                wrong = {**headers, "Mcp-Name": "another-task"}
                async with session.post(url, json=body, headers=wrong) as mismatch:
                    assert mismatch.status == 400
                right = {**headers, "Mcp-Name": task_id}
                async with session.post(url, json=body, headers=right) as accepted:
                    assert accepted.status == 200
                    assert (await accepted.json())["result"]["taskId"] == task_id
        finally:
            await client.__aexit__(None, None, None)


async def test_a_task_method_refuses_a_client_that_did_not_declare_the_extension():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN)
        try:
            for method in ("tasks/get", "tasks/cancel"):
                with pytest.raises(ClientError) as refused:
                    await client.request_method(method, {"taskId": "some-task"})
                assert refused.value.code == -32021
                assert refused.value.data == {
                    "requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}
                }
        finally:
            await client.__aexit__(None, None, None)


async def test_an_unknown_task_is_an_invalid_params_error():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            for method in ("tasks/get", "tasks/cancel"):
                with pytest.raises(ClientError) as missing:
                    await client.request_method(method, {"taskId": "no-such-task"})
                assert missing.value.code == -32602
        finally:
            await client.__aexit__(None, None, None)


async def test_a_native_cancel_stops_the_work_and_gives_an_empty_reply():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            created = await client.call_tool("build_report", {})
            task_id = created["taskId"]
            reply = await client.request_method("tasks/cancel", {"taskId": task_id})
            assert set(reply) <= {"resultType", "_meta"}
            assert reply["resultType"] == "complete"
            await asyncio.wait_for(jobs.stopped.wait(), 2)
            state = await client.request_method("tasks/get", {"taskId": task_id})
            assert state["status"] == "cancelled"
            assert "result" not in state
            # A late result does not replace the cancellation.
            assert await jobs.registry.tasks.set_result(task_id, "late") is False
            assert await jobs.status(task_id) is TaskStatus.CANCELLED
        finally:
            await client.__aexit__(None, None, None)


async def test_the_server_declares_the_extension():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN)
        try:
            found = await client.request_method("server/discover")
        finally:
            await client.__aexit__(None, None, None)
    assert found["capabilities"]["extensions"] == {TASKS_EXTENSION: {}}


# --- The tool form ---------------------------------------------------------


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_a_client_without_native_tasks_reads_the_task_with_a_tool(version):
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, version)
        try:
            assert await names(client) == {
                "build_report",
                "plain",
                "mcp_task_get",
                "mcp_task_cancel",
                "mcp_task_update",
            }
            started = await client.call_tool("build_report", {"pages": 5})
            assert isinstance(started, CallToolResult)
            assert started.is_error is False
            task_id = task_id_of(started)
            assert f'task_id="{task_id}"' in started.content[0].text
            assert "wait=30" in started.content[0].text
            if version in STRUCTURED:
                assert started.structured_content["taskId"] == task_id
                assert started.structured_content["status"] == "working"
            else:
                assert started.structured_content is None

            early = await client.call_tool("mcp_task_get", {"task_id": task_id})
            assert early.is_error is True
            assert early.content[0].text == (
                f"Task {task_id} is still working. Call mcp_task_get again with wait=30."
            )

            await jobs.registry.tasks.set_status(task_id, "page 2 of 5")
            progress = await client.call_tool("mcp_task_get", {"task_id": task_id})
            assert "is still working: page 2 of 5." in progress.content[0].text

            asyncio.get_running_loop().call_later(0.05, jobs.release.set)
            done = await client.call_tool("mcp_task_get", {"task_id": task_id, "wait": 5})
            assert done.is_error is False
            assert '"pages": 5' in done.content[0].text.replace('":5', '": 5')
            if version in STRUCTURED:
                assert done.structured_content == {"pages": 5, "title": "Quarter"}
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", ["2026-07-28", "2025-11-25", "2025-06-18"])
async def test_a_client_without_native_tasks_sees_the_schema_of_the_handle(version):
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, version)
        try:
            tools = {tool.name: tool for tool in await client.list_tools()}
        finally:
            await client.__aexit__(None, None, None)
    schema = tools["build_report"].output_schema
    assert schema is not None
    assert schema["type"] == "object"
    assert "taskId" in schema["properties"]
    assert tools["plain"].output_schema is None


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_the_cancel_tool_stops_the_work(version):
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, version)
        try:
            task_id = task_id_of(await client.call_tool("build_report", {}))
            cancelled = await client.call_tool("mcp_task_cancel", {"task_id": task_id})
            assert cancelled.is_error is False
            assert cancelled.content[0].text == f"Task {task_id} is cancelled."
            await asyncio.wait_for(jobs.stopped.wait(), 2)
            read = await client.call_tool("mcp_task_get", {"task_id": task_id})
            assert read.is_error is True
            assert read.content[0].text == f"Task {task_id} was cancelled."
        finally:
            await client.__aexit__(None, None, None)


async def test_the_cancel_tool_keeps_a_complete_task():
    jobs = Jobs()
    jobs.release.set()
    async with serving(jobs.registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            task_id = task_id_of(await client.call_tool("build_report", {}))
            await client.call_tool("mcp_task_get", {"task_id": task_id, "wait": 5})
            kept = await client.call_tool("mcp_task_cancel", {"task_id": task_id})
            assert kept.content[0].text == (
                f"Task {task_id} is already completed. It was not cancelled."
            )
            read = await client.call_tool("mcp_task_get", {"task_id": task_id})
            assert read.is_error is False
        finally:
            await client.__aexit__(None, None, None)


async def test_the_tools_tell_the_model_about_a_task_that_has_no_result():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            unknown = await client.call_tool("mcp_task_get", {"task_id": "no-such-task"})
            assert unknown.is_error is True
            assert unknown.content[0].text == (
                "Task no-such-task was not found. It does not exist or it expired."
            )
            gone = await client.call_tool("mcp_task_cancel", {"task_id": "no-such-task"})
            assert gone.is_error is True
            assert gone.content[0].text.startswith("Task no-such-task was not found.")

            task_id = task_id_of(await client.call_tool("build_report", {}))
            await jobs.registry.tasks.set_error(task_id, "the queue is closed")
            failed = await client.call_tool("mcp_task_get", {"task_id": task_id})
            assert failed.is_error is True
            assert failed.content[0].text == f"Task {task_id} failed: the queue is closed"
        finally:
            await client.__aexit__(None, None, None)


async def test_a_wait_is_not_longer_than_the_limit_of_the_extension():
    jobs = Jobs(max_wait=0.1)
    async with serving(jobs.registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            task_id = task_id_of(await client.call_tool("build_report", {}))
            started = asyncio.get_running_loop().time()
            read = await client.call_tool("mcp_task_get", {"task_id": task_id, "wait": 600})
            assert asyncio.get_running_loop().time() - started < 2
            assert read.is_error is True
            assert read.content[0].text.endswith("Call mcp_task_get again with wait=1.")
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", ["2026-07-28", "2025-11-25"])
async def test_the_task_tools_have_icons_and_hints(version):
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, version)
        try:
            tools = {tool.name: tool for tool in await client.list_tools()}
        finally:
            await client.__aexit__(None, None, None)
    assert tools["mcp_task_get"].icons
    assert tools["mcp_task_update"].icons
    assert tools["mcp_task_cancel"].icons
    assert tools["mcp_task_get"].annotations == {"readOnlyHint": True}


# --- Which form a request gets ---------------------------------------------


@pytest.mark.parametrize(
    ("option", "declared", "tools", "native"),
    [
        ("", False, True, False),
        ("", True, False, True),
        ("?extensions=core", False, True, False),
        ("?extensions=core", True, True, False),
        ("?extensions=native", True, False, True),
    ],
)
async def test_the_option_and_the_declaration_select_the_form(option, declared, tools, native):
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        settings = {"extensions": DECLARED} if declared else {}
        client = await opened(url + option, MODERN, **settings)
        try:
            shown = await names(client)
            assert ("mcp_task_get" in shown) is tools
            assert ("mcp_task_cancel" in shown) is tools
            assert "build_report" in shown
            result = await client.call_tool("build_report", {})
            assert isinstance(result, dict) is native
        finally:
            await client.__aexit__(None, None, None)


async def test_a_client_with_no_form_does_not_see_the_task_tool():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url + "?extensions=native", MODERN)
        try:
            assert await names(client) == {"plain"}
            with pytest.raises(ClientError, match="unknown tool: build_report"):
                await client.call_tool("build_report", {})
            with pytest.raises(ClientError, match="unknown tool: mcp_task_get"):
                await client.call_tool("mcp_task_get", {"task_id": "x"})
            assert (await client.call_tool("plain", {})).content[0].text == "done"
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", OLDER)
@pytest.mark.parametrize("option", ["", "?extensions=native", "?extensions=core"])
async def test_an_older_revision_always_gets_the_tools(version, option):
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url + option, version, extensions=DECLARED)
        try:
            assert {"build_report", "mcp_task_get", "mcp_task_cancel"} <= await names(client)
            assert isinstance(await client.call_tool("build_report", {}), CallToolResult)
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_without_the_tools_only_a_declaring_client_gets_tasks(version):
    jobs = Jobs(tools=False)
    async with serving(jobs.registry) as url:
        client = await opened(url, version)
        try:
            assert await names(client) == {"plain"}
            with pytest.raises(ClientError, match="unknown tool"):
                await client.call_tool("build_report", {})
        finally:
            await client.__aexit__(None, None, None)
        if version == MODERN:
            native = await opened(url, version, extensions=DECLARED)
            try:
                assert await names(native) == {"build_report", "plain"}
                assert (await native.call_tool("build_report", {}))["resultType"] == "task"
            finally:
                await native.__aexit__(None, None, None)


async def test_the_extension_adds_no_resources():
    jobs = Jobs()
    assert jobs.registry.resources_fixed == {}
    assert jobs.registry.resources_templated == []
    async with serving(jobs.registry) as url:
        client = await opened(url + "?extensions=core", MODERN)
        try:
            assert (await client.request_method("resources/list"))["resources"] == []
        finally:
            await client.__aexit__(None, None, None)


# --- The rules of a handler ------------------------------------------------


async def test_an_external_worker_completes_the_task():
    registry = Registry("jobs", "1")
    registry.extension(Tasks())
    queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()

    @registry.tool
    async def build_report(args: Args, ex: Exchange) -> TaskHandle[Report]:
        handle = await ex.create_task_handle()
        await queue.put((handle.task_id, args.pages))
        return handle

    async with serving(registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            task_id = task_id_of(await client.call_tool("build_report", {"pages": 2}))
            queued, pages = await queue.get()
            assert queued == task_id
            assert await registry.tasks.set_result(queued, Report(pages=pages, title="Done"))
            done = await client.call_tool("mcp_task_get", {"task_id": task_id})
            assert done.structured_content == {"pages": 2, "title": "Done"}
        finally:
            await client.__aexit__(None, None, None)


async def test_a_fault_of_the_work_is_a_tool_error_of_a_complete_task():
    registry = Registry("jobs", "1")
    registry.extension(Tasks())

    async def work() -> Report:
        raise ValueError("no data for the report")

    @registry.tool
    async def build_report(args: Args, ex: Exchange) -> TaskHandle[Report]:
        return await ex.create_task(work())

    async with serving(registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            created = await client.call_tool("build_report", {})
            for _ in range(100):
                state = await client.request_method("tasks/get", {"taskId": created["taskId"]})
                if state["status"] != "working":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "completed"
            assert state["result"]["isError"] is True
            assert state["result"]["content"][0]["text"] == "ValueError: no data for the report"
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_a_question_after_a_task_fails_and_cancels_the_task(version):
    registry = Registry("jobs", "1")
    registry.extension(Tasks())
    created: list[str] = []
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def work() -> str:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return "done"

    @registry.tool
    async def build_report(args: Args, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task(work())
        created.append(handle.task_id)
        await ex.ask("go", {"method": "elicitation/create", "params": {"message": "Go?"}})
        return handle

    async with serving(registry) as url:
        client = await opened(url, version)
        try:
            result = await client.call_tool("build_report", {})
            assert isinstance(result, CallToolResult)
            assert result.is_error is True
            assert result.content[0].text == (
                "RuntimeError: a handler must ask for input before it creates a task, not after"
            )
        finally:
            await client.__aexit__(None, None, None)
    assert len(created) == 1
    record = await registry.tasks.find(created[0])
    assert record is not None
    assert record.status is TaskStatus.CANCELLED
    # The work stops, or it never starts when the handler did not yield first.
    await asyncio.sleep(0)
    assert registry.tasks.jobs == {}
    assert not started.is_set() or stopped.is_set()


async def test_a_handler_that_fails_after_a_task_cancels_the_task():
    registry = Registry("jobs", "1")
    registry.extension(Tasks())
    created: list[str] = []

    @registry.tool
    async def build_report(args: Args, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        created.append(handle.task_id)
        raise RuntimeError("the queue refused the job")

    async with serving(registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            result = await client.call_tool("build_report", {})
            assert result.is_error is True
            assert result.content[0].text == "RuntimeError: the queue refused the job"
        finally:
            await client.__aexit__(None, None, None)
    record = await registry.tasks.find(created[0])
    assert record is not None
    assert record.status is TaskStatus.CANCELLED
    assert record.message == "The call did not return this task."


async def test_a_task_tool_must_return_its_handle():
    registry = Registry("jobs", "1")
    registry.extension(Tasks())
    created: list[str] = []

    @registry.tool
    async def forgets(args: Args, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        created.append(handle.task_id)
        return "done"  # ty: ignore[invalid-return-type]

    @registry.tool
    async def two(args: Args, ex: Exchange) -> TaskHandle[str]:
        spare = await ex.create_task_handle()
        created.append(spare.task_id)
        return await ex.create_task_handle()

    async with serving(registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            result = await client.call_tool("forgets", {})
            assert result.is_error is True
            assert result.content[0].text == (
                "forgets must return the handle of a task that this call created"
            )
            kept = task_id_of(await client.call_tool("two", {}))
        finally:
            await client.__aexit__(None, None, None)
    for task_id in created:
        record = await registry.tasks.find(task_id)
        assert record is not None
        assert record.status is TaskStatus.CANCELLED
    record = await registry.tasks.find(kept)
    assert record is not None
    assert record.status is TaskStatus.WORKING


async def test_a_tool_without_the_annotation_cannot_create_a_task():
    registry = Registry("jobs", "1")
    registry.extension(Tasks())
    closed: list[bool] = []

    async def work() -> str:
        return "done"

    @registry.tool
    async def plain(args: Args, ex: Exchange) -> str:
        job = work()
        try:
            await ex.create_task(job)
        finally:
            closed.append(job.cr_frame is None)
        return "never"

    async with serving(registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            result = await client.call_tool("plain", {})
        finally:
            await client.__aexit__(None, None, None)
    assert result.is_error is True
    assert "must declare TaskHandle[...] as its return annotation" in result.content[0].text
    assert closed == [True]


def test_a_task_tool_needs_the_extension():
    registry = Registry("jobs", "1")
    with pytest.raises(TypeError, match=r"call registry.extension\(Tasks\(\)\) first"):

        @registry.tool
        async def build_report(args: Args, ex: Exchange) -> TaskHandle[Report]:
            return await ex.create_task_handle()


@pytest.mark.parametrize("name", ["mcp_task_get", "mcp_task_cancel", "mcp_task_update"])
def test_the_names_of_the_task_tools_are_reserved(name):
    async def handler(args: Args) -> str:
        return "mine"

    first = Registry("jobs", "1")
    first.extension(Tasks())
    with pytest.raises(ValueError, match=f"duplicate tool: {name}"):
        first.tool(handler, name=name)

    second = Registry("jobs", "1")
    second.tool(handler, name=name)
    with pytest.raises(ValueError, match=f"duplicate tool: {name}"):
        second.extension(Tasks())
    assert TASKS_EXTENSION not in second.extensions
    assert second.task_records is None

    free = Registry("jobs", "1")
    free.extension(Tasks(tools=False))
    free.tool(handler, name=name)


async def test_the_registry_cancels_its_work_when_it_stops():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, "2025-11-25")
        try:
            task_id = task_id_of(await client.call_tool("build_report", {}))
        finally:
            await client.__aexit__(None, None, None)
        assert await jobs.status(task_id) is TaskStatus.WORKING
    # The endpoint stops the registry when the application stops.
    assert jobs.stopped.is_set()
    assert await jobs.status(task_id) is TaskStatus.CANCELLED
    assert jobs.registry.tasks.jobs == {}


# --- Who can read a task ---------------------------------------------------


async def test_a_task_belongs_to_the_caller_that_created_it():
    auth = StaticBasicAuth(("alice", "alice-password"), ("bob", "bob-password"))
    jobs = Jobs(auth=auth)
    async with serving(jobs.registry) as url:
        alice = await opened(
            url,
            MODERN,
            extensions=DECLARED,
            headers=basic("alice", "alice-password"),
        )
        bob = await opened(
            url,
            MODERN,
            extensions=DECLARED,
            headers=basic("bob", "bob-password"),
        )
        try:
            created = await alice.call_tool("build_report", {})
            task_id = created["taskId"]
            mine = await alice.request_method("tasks/get", {"taskId": task_id})
            assert mine["status"] == "working"
            for method in ("tasks/get", "tasks/update", "tasks/cancel"):
                with pytest.raises(ClientError) as refused:
                    params = {"inputResponses": {}} if method == "tasks/update" else {}
                    await bob.request_method(method, {"taskId": task_id, **params})
                assert refused.value.code == -32602
            assert await jobs.status(task_id) is TaskStatus.WORKING
        finally:
            await alice.__aexit__(None, None, None)
            await bob.__aexit__(None, None, None)


async def test_the_tools_keep_a_task_from_a_different_caller():
    auth = StaticBasicAuth(("alice", "alice-password"), ("bob", "bob-password"))
    jobs = Jobs(auth=auth)
    async with serving(jobs.registry) as url:
        alice = await opened(url, "2025-11-25", headers=basic("alice", "alice-password"))
        bob = await opened(url, "2025-11-25", headers=basic("bob", "bob-password"))
        try:
            task_id = task_id_of(await alice.call_tool("build_report", {}))
            for tool in ("mcp_task_get", "mcp_task_update", "mcp_task_cancel"):
                params = {"input_responses": {}} if tool == "mcp_task_update" else {}
                refused = await bob.call_tool(tool, {"task_id": task_id, **params})
                assert refused.is_error is True
                assert refused.content[0].text.startswith(f"Task {task_id} was not found.")
            assert await jobs.status(task_id) is TaskStatus.WORKING
        finally:
            await alice.__aexit__(None, None, None)
            await bob.__aexit__(None, None, None)


# --- Other transports ------------------------------------------------------


async def test_each_revision_reads_a_task_through_the_tools():
    jobs = Jobs()
    jobs.release.set()

    async def call(client: Any) -> Any:
        task_id = task_id_of(await client.call_tool("build_report", {"pages": 4}))
        return await client.call_tool("mcp_task_get", {"task_id": task_id, "wait": 5})

    seen = await every_revision(jobs.registry, call)
    assert set(seen) == set(ALL)
    for version, result in seen.items():
        assert result.is_error is False, version
        assert '"title"' in result.content[0].text, version
        assert (result.structured_content is not None) is (version in STRUCTURED), version


async def test_a_spawned_stdio_server_serves_a_native_task(tmp_path):
    script = tmp_path / "stdio_tasks.py"
    script.write_text(
        """import asyncio
from pydantic import BaseModel
from aiohttp_tiny_mcp import Exchange, Registry, run_stdio
from aiohttp_tiny_mcp.extensions.tasks import Tasks
from aiohttp_tiny_mcp.protocol.models import TaskHandle

class Empty(BaseModel):
    pass

registry = Registry("jobs", "1")
registry.extension(Tasks())

async def work() -> str:
    await asyncio.sleep(0.05)
    return "report text"

@registry.tool
async def build_report(args: Empty, ex: Exchange) -> TaskHandle[str]:
    return await ex.create_task(work())

asyncio.run(run_stdio(registry))
"""
    )
    async with StdioClient.spawn(
        sys.executable, str(script), adapter=pick(MODERN), extensions=DECLARED
    ) as client:
        created = await client.call_tool("build_report", {})
        assert created["resultType"] == "task"
        for _ in range(200):
            state = await client.request_method("tasks/get", {"taskId": created["taskId"]})
            if state["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        assert state["result"]["content"] == [{"type": "text", "text": "report text"}]


async def test_task_update_ignores_unknown_keys():
    jobs = Jobs()
    async with serving(jobs.registry) as url:
        client = await opened(url, MODERN, extensions=DECLARED)
        try:
            created = await client.call_tool("build_report", {})
            reply = await client.request_method(
                "tasks/update",
                {"taskId": created["taskId"], "inputResponses": {"unknown": {"action": "decline"}}},
            )
            assert reply["resultType"] == "complete"
            assert await jobs.status(created["taskId"]) is TaskStatus.WORKING
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_tool_handle_preserves_dispatch_metadata(version):
    registry = Registry("jobs", "1", extensions=[Tasks()])

    @registry.tool
    async def start(args: Args, ex: Exchange) -> TaskHandle[Report]:
        handle = await ex.create_task_handle()
        return TaskHandle.model_validate({**handle.wire(), "_meta": {"pages": args.pages}})

    async with serving(registry) as url:
        async with Client(url, pick(version)) as client:
            await client.initialize()
            result = await client.call_tool("start", {"pages": 5})
            wire = (
                result.structured_content
                if version in STRUCTURED
                else json.loads(result.content[1].text)
            )
            assert wire["taskId"] == task_id_of(result)
            assert wire["_meta"] == {"pages": 5}
