import asyncio
import json
import re
import sys
import typing
from dataclasses import replace

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    AdapterSet,
    CallToolResult,
    Client,
    ClientTask,
    Exchange,
    Failure,
    FailureKind,
    MemorySessionStore,
    NeedInput,
    Principal,
    Registry,
    TaskHandle,
    TaskMaybe,
    TaskStatus,
    TextContent,
    TextResourceContents,
    elicit,
    elicit_accept,
)
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.storage.namespaces import namespace
from aiohttp_tiny_mcp.testing import connect, over_http, pick, serving

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Item(BaseModel):
    name: str = "item"


def reports(registry, started):
    async def report(name):
        started.append(name)
        return Item(name=name)

    @registry.tool
    async def build(args: Item, ex: Exchange) -> TaskHandle[Item]:
        return await ex.create_task(report(args.name))

    @registry.tool
    async def draft(args: Item, ex: Exchange) -> TaskMaybe[Item]:
        if args.name == "now" or not ex.can_create_task:
            return args
        return await ex.create_task(report(args.name))

    @registry.tool
    async def plain(args: Item):
        return {"taskId": args.name, "resultType": "task"}


@pytest.mark.parametrize("native", [False, True])
async def test_job_and_immediate_results(native):
    registry = Registry("test", "1", extensions=[Tasks(tools=not native), CodeMode()])
    started = []
    reports(registry, started)
    code = """
import tools
from tasks import Job
unused = tools.build(name="unused")
job = await tools.build(name="first")
other = await tools.call("draft", name="second")
now = await tools.draft(name="now")
[isinstance(job, Job), isinstance(other, Job), now, await tools.plain(),
 await job.wait(), await job.wait(), await other.wait()]
"""
    extensions = {TASKS_EXTENSION: {}} if native else {}
    async with (
        serving(registry) as url,
        Client(url + "?tools=code", pick("2026-07-28"), extensions=extensions) as client,
    ):
        result = await client.call_tool("code_mode", {"code": code})
        assert isinstance(result, CallToolResult)
        assert result.structured_content == [
            True,
            True,
            {"name": "now"},
            {"taskId": "item", "resultType": "task"},
            {"name": "first"},
            {"name": "first"},
            {"name": "second"},
        ]
    assert started == ["first", "second"]


@pytest.mark.parametrize("helpers", [True, False])
async def test_job_catalogue_is_independent_of_task_helpers(helpers):
    registry = Registry("test", "1", extensions=[Tasks(tools=helpers), CodeMode()])
    reports(registry, [])

    @registry.tool
    async def text(args: Item) -> TaskMaybe[str]:
        return "now"

    code = """
import sandbox, tools
from tasks import Job
job = await tools.draft()
assert isinstance(job, Job)
value = await job.wait()
if "mcp_task_get" in sandbox.tools():
    direct = await tools.mcp_task_get(task_id=job.id)
    assert direct == value
[sandbox.describe("tools." + name) for name in sandbox.tools()], value, sandbox.modules()
"""
    async with serving(registry) as url:
        for native in (True, False, True):
            extensions = {TASKS_EXTENSION: {}} if native else {}
            async with Client(url, pick("2026-07-28"), extensions=extensions) as client:
                listing = await client.read_resource("code-mode://tools")
                reply = await client.call_tool("code_mode", {"code": code})
                assert isinstance(reply, CallToolResult)
                entries, value, modules = reply.structured_content
                assert value == {"name": "item"}
                assert isinstance(listing.contents[0], TextResourceContents)
                assert entries == json.loads(listing.contents[0].text)
                tools = {item["name"]: item for item in entries}
                assert "tasks" in modules
                for name in ("mcp_task_get", "mcp_task_update", "mcp_task_cancel"):
                    assert (name in tools) is helpers
                assert tools["build"]["returns"] == "Job"
                assert tools["build"]["job_result"] == "{name: str}"
                assert tools["draft"]["returns"] == "{name: str} | Job"
                assert tools["text"]["returns"] == "str | Job"


async def test_guide_jobs(run_code):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])
    reports(registry, [])
    code = re.findall(r"```python\n(.*?)```", CodeMode.GUIDE, re.DOTALL)[-1]
    assert await run_code(registry, code) == {
        "summary": {"name": "summary"},
        "rows": [{"name": "north"}, {"name": "south"}],
    }


async def test_job_in_output(run_code):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])
    started = []
    reports(registry, started)
    code = """
import tools
job = await tools.build(name="first")
{"job": job, "nested": [(job, 1)], "text": [repr(job), str(job), f"{job}"], "id": job.id}
"""
    result = await run_code(registry, code)
    text = f"Job(id={result['id']!r})"
    assert result == {"job": text, "nested": [[text, 1]], "text": [text] * 3, "id": result["id"]}


def queue(registry, ids):
    @registry.tool
    async def start(args: Item, ex: Exchange) -> TaskHandle[str]:
        if args.name == "owner":
            ex.principal = Principal(subject="other")
        if args.name == "namespace":
            namespace.set("other")
        handle = await ex.create_task_handle()
        ids.append(handle.task_id)
        return handle


async def test_cancel_one_job_while_waiting():
    registry = Registry("test", "1", extensions=[Tasks(tools=False), CodeMode(concurrency=1)])
    ids = []
    queue(registry, ids)
    code = """
import asyncio, tools
first = await tools.start()
second = await tools.start()
async def wait():
    try:
        await first.wait()
    except ToolError as exc:
        return str(exc)
message, cancelled = await asyncio.gather(wait(), first.cancel())
[message, cancelled, await first.cancel()]
"""
    async with (
        serving(registry) as url,
        Client(url, pick("2026-07-28"), extensions={TASKS_EXTENSION: {}}) as client,
    ):
        reply = await client.call_tool("code_mode", {"code": code})
        assert isinstance(reply, CallToolResult)
        message, first, again = reply.structured_content
        assert "was cancelled" in message and first == again
        states = [await client.request_method("tasks/get", {"taskId": key}) for key in ids]
        assert [state["status"] for state in states] == ["cancelled", "working"]


@pytest.mark.parametrize("case", ["middleware", "owner", "namespace", "altered", "fake", "raw"])
async def test_unauthorized_cancellation(run_code, case):
    async def guard(ex, handler):
        if case == "middleware" and ex.call.target == "tasks/cancel":
            return Failure(FailureKind.ACCESS_DENIED, "Not permitted.")
        return await handler(ex)

    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()], middlewares=[guard])
    ids = []
    queue(registry, ids)
    other = await registry.tasks.open()
    code = f"""
import tools
from tasks import Job
job = await tools.start(name={case!r})
if {case!r} == "altered":
    job.id = {other.id!r}
if {case!r} == "fake":
    job = Job(id={other.id!r})
try:
    if {case!r} == "raw":
        import _jobs
        await _jobs.cancel({other.id!r})
    else:
        await job.cancel()
except ToolError as exc:
    message = str(exc)
message
"""
    message = await run_code(registry, code)
    assert message == ("Not permitted." if case == "middleware" else "Job unavailable.")
    for key in [other.id, *ids]:
        record = await registry.tasks.find(key)
        assert record is not None and record.status == TaskStatus.WORKING


async def test_cancel_on_another_node_after_input():
    ids = []
    store = MemorySessionStore()

    def node():
        registry = Registry("test", "1", session_store=store, extensions=[Tasks(), CodeMode()])
        queue(registry, ids)

        @registry.tool
        async def confirm(args: Item, ex: Exchange):
            if not ex.answered("ok"):
                raise NeedInput({"ok": elicit("Cancel?")})
            return ex.answers["ok"]["yes"]

        return registry

    code = """
import tools
first = await tools.start()
second = await tools.start()
if await tools.confirm():
    await first.cancel()
    await second.cancel()
await second.wait()
"""
    original = node()
    async with over_http(original) as client:
        question = await client.call_tool("code_mode", {"code": code})
    assert isinstance(question, dict)
    (key,) = question["inputRequests"]
    assert await original.tasks.set_result(ids[1], "complete")
    async with over_http(node()) as client:
        result = await client.call_tool(
            "code_mode",
            {"code": code},
            request_state=question["requestState"],
            input_responses={key: elicit_accept({"yes": True})},
        )
    assert isinstance(result, CallToolResult) and result.structured_content == "complete"
    assert len(ids) == 2
    assert not await original.tasks.set_result(ids[0], "late")
    assert (await original.tasks.read(ids[0])).status == TaskStatus.CANCELLED


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_job_filter_only_needs_the_original_tools(version):
    mode = CodeMode(tools={"draft", "build", "start"})
    registry = Registry("test", "1", extensions=[Tasks(), mode])
    reports(registry, [])
    ids = []
    queue(registry, ids)
    code = """
import tools, sandbox
job = await tools.start()
await job.cancel()
report = await tools.build()
draft = await tools.draft()
[sandbox.tools(), await report.wait(), await draft.wait()]
"""
    async with (
        serving(registry) as url,
        Client(url, pick(version), extensions={TASKS_EXTENSION: {}}) as client,
    ):
        await client.initialize()
        result = await client.call_tool("code_mode", {"code": code})
        assert json.loads(result.content[0].text) == [
            ["build", "draft", "start"],
            {"name": "item"},
            {"name": "item"},
        ]
        assert (await registry.tasks.read(ids[0])).status == TaskStatus.CANCELLED


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("error", "Bad report"),
        ("failed", "No data"),
        ("cancelled", "was cancelled"),
        ("expired", "Job unavailable."),
        ("owner", "Job unavailable."),
        ("namespace", "Job unavailable."),
        ("large", "Result exceeds"),
    ],
)
async def test_repeated_wait_errors(run_code, case, message):
    now = 0
    store = MemorySessionStore(clock=lambda: now)
    registry = Registry(
        "test", "1", extensions=[Tasks(store=store), CodeMode(max_result_bytes=256)]
    )

    @registry.tool
    async def build(args: Item, ex: Exchange) -> TaskHandle[str]:
        nonlocal now
        if case == "owner":
            ex.principal = Principal(subject="other")
        if case == "namespace":
            namespace.set("other")
        handle = await ex.create_task_handle()
        tasks = registry.tasks
        if case == "error":
            await tasks.set_result(handle.task_id, CallToolResult.failure("Bad report"))
        elif case == "failed":
            await tasks.set_error(handle.task_id, "No data")
        elif case == "cancelled":
            await tasks.set_cancelled(handle.task_id)
        elif case == "expired":
            now += tasks.ttl_seconds + 1
        else:
            await tasks.set_result(handle.task_id, "x" * 257)
        return handle

    code = """
import tools
job = await tools.build()
errors = []
for i in range(2):
    try:
        await job.wait()
    except ToolError as exc:
        errors.append(str(exc))
errors
"""
    first, second = await run_code(registry, code)
    assert first == second and message in first


@pytest.mark.parametrize("action", ["wait", "cancel"])
async def test_task_without_an_issuing_tool_is_unavailable(run_code, action):
    work = ExternalWork()
    registry = Registry("test", "1", extensions=[Tasks(observer=work), CodeMode()])
    reports(registry, [])
    other = await registry.tasks.open()
    await registry.tasks.set_result(other.id, "unrelated")
    code = f"""
from tasks import Job
await Job(id={other.id!r}).{action}()
"""
    assert "Job unavailable." in await run_code(registry, code, error=True)
    assert not work.reads and not work.cancellations


async def test_completed_job_reads_the_store_once(run_code, monkeypatch):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])
    reports(registry, [])
    tasks = registry.tasks
    record = await tasks.open(tool="build")
    await tasks.set_result(record.id, "done")
    reads = []
    get = tasks.store.get

    async def count(key):
        reads.append(key)
        return await get(key)

    monkeypatch.setattr(tasks.store, "get", count)
    code = f"from tasks import Job\nawait Job(id={record.id!r}).wait()"
    assert await run_code(registry, code) == "done"
    assert reads.count(tasks.key(record.id)) == 1


@pytest.mark.parametrize("native", [True, False])
async def test_restore_jobs_in_a_new_program_on_another_node(native):
    store = MemorySessionStore()
    ids = []

    def node():
        registry = Registry(
            "test", "1", extensions=[Tasks(store=store, tools=not native), CodeMode(max_calls=2)]
        )
        queue(registry, ids)
        return registry

    extensions = {TASKS_EXTENSION: {}} if native else {}
    first = node()
    async with (
        serving(first) as url,
        Client(url, pick("2026-07-28"), extensions=extensions) as client,
    ):
        code = """
import tools
first = await tools.start()
second = await tools.start()
[first.id, second.id]
"""
        reply = await client.call_tool("code_mode", {"code": code})
        assert reply.structured_content == ids
        ready, pending = reply.structured_content
        assert await first.tasks.set_result(ready, "done")

    second = node()
    code = f"""
from tasks import Job
job = Job(id={ready!r})
await Job(id={pending!r}).cancel()
[await job.wait(), await Job(id=job.id).wait()]
"""
    async with (
        serving(second) as url,
        Client(url, pick("2026-07-28"), extensions=extensions) as client,
    ):
        result = await client.call_tool("code_mode", {"code": code})
        assert result.structured_content == ["done", "done"]
        assert (await second.tasks.read(pending)).status == TaskStatus.CANCELLED
        assert ids == [ready, pending]


async def test_restore_respects_current_tool_filter(run_code):
    store = MemorySessionStore()
    ids = []
    first = Registry("test", "1", extensions=[Tasks(store=store), CodeMode()])
    queue(first, ids)
    task_id = await run_code(first, "import tools\njob = await tools.start()\njob.id")
    mode = CodeMode(tools={"build"})
    second = Registry("test", "1", extensions=[Tasks(store=store), mode])
    queue(second, ids)
    reports(second, [])
    for action in ("cancel", "wait"):
        code = f"from tasks import Job\nawait Job(id={task_id!r}).{action}()"
        assert "Job unavailable." in await run_code(second, code, error=True)
    assert (await second.tasks.read(task_id)).status == TaskStatus.WORKING


async def test_wait_across_store_reads(run_code):
    store = MemorySessionStore()
    registry = Registry(
        "test", "1", extensions=[Tasks(store=store, max_wait=0.01), CodeMode(max_calls=2)]
    )
    writer = Registry("writer", "1", extensions=[Tasks(store=store)])
    ready = asyncio.Future()

    @registry.tool
    async def start(args: Item, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        ready.set_result(handle.task_id)
        return handle

    async def finish():
        task_id = await ready
        await asyncio.sleep(0.05)
        assert await writer.tasks.set_result(task_id, "done")

    code = "import tools\njob = await tools.start()\nawait job.wait()"
    result, _ = await asyncio.gather(run_code(registry, code), finish())
    assert result == "done"


@pytest.mark.parametrize("transport", [connect, over_http])
@pytest.mark.parametrize("timeout", [False, True])
async def test_exit_leaves_the_task_running(timeout, transport):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode(timeout=1)])
    ids = []
    queue(registry, ids)

    code = "import tools\njob = await tools.start()\n" + ("await job.wait()" if timeout else "42")
    async with transport(registry) as client:
        reply = await client.call_tool("code_mode", {"code": code})
        assert isinstance(reply, CallToolResult)
        if timeout:
            assert isinstance(reply.content[0], TextContent)
            assert reply.is_error and "Changes may persist" in reply.content[0].text
        else:
            assert reply.structured_content == 42
        assert (await registry.tasks.read(ids[0])).status == TaskStatus.WORKING
        assert await registry.tasks.set_result(ids[0], "late")


async def test_gather_waits_in_argument_order(run_code):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode(concurrency=2)])
    ids = []

    @registry.tool
    async def start(args: Item, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        ids.append(handle.task_id)
        if len(ids) == 3:
            for index in (2, 1, 0):
                await registry.tasks.set_result(ids[index], str(index))
        return handle

    @registry.tool
    async def plain(args: Item):
        return "value"

    code = """
import asyncio, tools
jobs = [await tools.start() for i in range(3)]
ordered = await asyncio.gather(*(job.wait() for job in jobs), jobs[1].wait(), tools.plain())
list(ordered)
"""
    assert await run_code(registry, code) == ["0", "1", "2", "1", "value"]
    assert len(ids) == 3


async def test_gather_reports_the_failed_job(run_code):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])

    @registry.tool
    async def build(args: Item, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        if args.name == "bad":
            await registry.tasks.set_error(handle.task_id, "No data")
        else:
            await registry.tasks.set_result(handle.task_id, "done")
        return handle

    code = """
import asyncio, tools
good, bad = await asyncio.gather(tools.build(), tools.build(name="bad"))
try:
    await asyncio.gather(good.wait(), bad.wait())
except ToolError as exc:
    message = str(exc)
[message, await good.wait()]
"""
    message, value = await run_code(registry, code)
    assert "No data" in message and value == "done"


@pytest.mark.parametrize("adapter", AdapterSet.default().by_version)
@pytest.mark.parametrize("restore", [False, True])
async def test_question_from_inside_a_job(adapter, restore):
    mode = CodeMode(tools={"confirm"}, max_calls=2)
    registry = Registry("test", "1", extensions=[Tasks(), mode])
    starts = []

    @registry.tool
    async def confirm(args: Item, ex: Exchange) -> TaskHandle[str]:
        async def work(job):
            starts.append(1)
            answer = await job.ask("name", elicit("Your name?"))
            return answer["name"]

        return await ex.create_task(work)

    code = "import tools\njob = await tools.confirm()\nawait job.wait()"
    async with connect(
        registry,
        adapter=adapter,
        answers={"Your name": {"name": "Maya"}},
        extensions={TASKS_EXTENSION: {}},
    ) as client:
        if restore:
            task = client.task(await client.call_tool("confirm", {}))
            assert task is not None
            code = f"from tasks import Job\nawait Job(id={task.id!r}).wait()"
        result = await client.call_tool("code_mode", {"code": code})
        assert isinstance(result, CallToolResult) and not result.is_error
        assert json.loads(result.content[0].text) == "Maya"
        assert starts == [1]


async def test_resume_jobs_on_another_node(new_store):
    started = []
    code = """
import asyncio, tools
first = await tools.build(name="first")
second = await tools.build(name="second")
result, answer = await asyncio.gather(first.wait(), tools.ask())
again = await first.wait()
last = await second.wait()
try:
    await tools.plain()
except ToolError as exc:
    message = str(exc)
[result, answer, again, last, message]
"""

    async def node(**kwargs):
        store = new_store()
        registry = Registry(
            "test", "1", session_store=store, extensions=[Tasks(), CodeMode(max_calls=5)]
        )
        reports(registry, started)

        @registry.tool
        async def ask(args: Item, ex: Exchange):
            if not ex.answered("ok"):
                raise NeedInput({"ok": elicit("Continue?")})
            return ex.answers["ok"]["answer"]

        try:
            async with over_http(registry) as client:
                return await client.call_tool("code_mode", {"code": code}, **kwargs)
        finally:
            await store.storage.close()

    question = await node()
    assert isinstance(question, dict)
    (key,) = question["inputRequests"]
    reply = await node(
        request_state=question["requestState"],
        input_responses={key: elicit_accept({"answer": "yes"})},
    )
    assert isinstance(reply, CallToolResult)
    assert reply.structured_content == [
        {"name": "first"},
        "yes",
        {"name": "first"},
        {"name": "second"},
        "The program reached its call limit.",
    ]
    assert started == ["first", "second"]


class ExternalWork:
    def __init__(self):
        self.reads = []
        self.cancellations = []

    async def observe(self, ex, record):
        key = ex.request.headers["X-Key"]
        self.reads.append(key)
        if key == "pending":
            return record
        tasks = ex.registry.tasks
        if not record.status.is_final():
            await tasks.set_result(record.id, "reference")
            record = await tasks.read(record.id, record.owner)
        return replace(record, result=CallToolResult.of(key).wire())

    async def cancel(self, ex, record):
        self.cancellations.append(ex.request.headers["X-Key"])
        tasks = ex.registry.tasks
        await tasks.set_result(record.id, "reference")
        return await tasks.cancel(record.id, record.owner)


@pytest.mark.parametrize("native", [True, False])
async def test_request_observer(native):
    work = ExternalWork()
    registry = Registry("test", "1", extensions=[Tasks(observer=work, max_wait=0.02), CodeMode()])
    ids = []
    queue(registry, ids)
    adapter = pick("2026-07-28")
    extensions = {TASKS_EXTENSION: {}} if native else {}
    async with serving(registry) as url:
        async with Client(url, adapter, headers={"X-Key": "first"}) as client:
            reply = await client.call_tool(
                "code_mode",
                {
                    "code": """
import tools
job = await tools.start()
other = await tools.start()
denied = await tools.start(name="owner")
try:
    await denied.wait()
except ToolError as exc:
    error = str(exc)
[await job.wait(), error]
"""
                },
            )
            assert reply.structured_content == ["first", "Job unavailable."]
            assert work.reads == ["first"]
            assert (await registry.tasks.read(ids[0])).result == CallToolResult.of(
                "reference"
            ).wire()
        async with Client(url, adapter, headers={"X-Key": "pending"}) as client:
            reply = await asyncio.wait_for(
                client.call_tool("mcp_task_get", {"task_id": ids[1], "state": True, "wait": 10}), 1
            )
            assert reply.structured_content["status"] == "working"
            assert work.reads == ["first", "pending", "pending"]
        async with Client(url, adapter, extensions=extensions, headers={"X-Key": "next"}) as client:
            state = await ClientTask(ids[0], client, native).get()
            assert state.result == CallToolResult.of("next")
            await ClientTask(ids[1], client, native).cancel()
            assert work.cancellations == ["next"]
            assert (await registry.tasks.read(ids[1])).status == TaskStatus.COMPLETED
            reply = await client.call_tool(
                "code_mode",
                {
                    "code": """
import tools
job = await tools.start()
await job.cancel()
await job.wait()
"""
                },
            )
            assert reply.structured_content == "next"
            assert work.cancellations == ["next", "next"]


async def test_job_handle_metadata():
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])

    @registry.tool
    async def submit(args: Item, ex: Exchange) -> TaskMaybe[Item]:
        if args.name == "now":
            return args
        handle = await ex.create_task_handle()
        if args.name == "pending":
            return handle
        await registry.tasks.set_result(handle.task_id, args)
        return handle.model_copy(update={"_meta": {"ref": args.name}})

    code = """
import asyncio, tools
from tasks import Job
one, two = await asyncio.gather(tools.submit(name="one"), tools.submit(name="two"))
values = await asyncio.gather(one.wait(), two.wait())
saved = Job(id=one.id)
pending = await tools.submit(name="pending")
pending.meta["id"] = one.id
await pending.cancel()
try:
    await pending.wait()
except ToolError as exc:
    error = str(exc)
[one.meta, two.meta, values, saved.meta, await saved.wait(),
 await tools.submit(name="now"), "cancel" in error.lower()]
"""
    async with (
        serving(registry) as url,
        Client(url, pick("2026-07-28"), extensions={TASKS_EXTENSION: {}}) as client,
    ):
        reply = await client.call_tool("code_mode", {"code": code})
        assert reply.structured_content == [
            {"ref": "one"},
            {"ref": "two"},
            [{"name": "one"}, {"name": "two"}],
            {},
            {"name": "one"},
            {"name": "now"},
            True,
        ]
        native = await client.call_tool("submit", {"name": "native"})
        assert native["_meta"]["ref"] == "native"


@pytest.mark.parametrize("native", [True, False])
async def test_conditional_job_discovery(native):
    class Launch(BaseModel):
        wait: bool = False
        limit: int = 0

    class Poll(BaseModel):
        wait: float = 2.5

    class Metadata(BaseModel):
        ref: str
        spid: int

    registry = Registry("test", "1", extensions=[Tasks(tools=False), CodeMode()])

    @registry.tool(job_meta=Metadata)
    async def start(args: Launch) -> Item | TaskHandle[dict[str, int]]:
        """May return a task with wait=false."""
        return Item()

    @registry.tool
    async def poll(args: Poll) -> dict:
        return {}

    @registry.tool
    async def choose(args: Launch) -> TaskMaybe[Item | str]:
        return Item()

    @registry.tool
    async def unknown(args: Launch) -> TaskHandle:
        raise NotImplementedError

    extensions = {TASKS_EXTENSION: {}} if native else {}
    async with (
        serving(registry) as url,
        Client(url, pick("2026-07-28"), extensions=extensions) as client,
    ):
        direct = {tool.name: tool for tool in await client.list_tools()}
        props = direct["start"].input_schema["properties"]
        assert props["wait"]["default"] is False
        assert props["limit"]["default"] == 0
        assert ("unknown" in direct) is native
        assert "wait=false" in direct["start"].description
        assert ("{ref: str, spid: int}" in direct["start"].description) is native
        reply = await client.call_tool(
            "code_mode",
            {
                "code": """
import sandbox
[sandbox.describe("tools." + name) for name in ["start", "poll", "choose", "unknown"]]
"""
            },
        )
        start, poll, choose, unknown = reply.structured_content
        assert "wait: bool = False, limit: int = 0" in start["signature"]
        assert "wait=false" in start["description"]
        assert start["job_meta"] == "{ref: str, spid: int}"
        assert start["immediate_result"] == "{name: str}"
        assert start["job_result"] == "dict[str, int]"
        assert "wait: float = 2.5" in poll["signature"]
        assert poll["returns"] == "dict"
        assert "job_meta" not in poll
        assert choose["immediate_result"] == choose["job_result"] == "{name: str} | str"
        assert unknown["job_result"] == "Any"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 requires Python 3.12")
async def test_named_union_preserves_immediate_and_final_results(run_code):
    class Handle(BaseModel):
        spid: int

    SubmissionResult = typing.TypeAliasType("SubmissionResult", Handle | Item)
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])

    @registry.tool
    async def same(args: Item) -> TaskMaybe[SubmissionResult]:
        return args

    @registry.tool
    async def distinct(args: Item) -> TaskHandle[Item] | SubmissionResult:
        return args

    same_entry, distinct_entry = await run_code(
        registry,
        """
import sandbox
[sandbox.describe("tools.same"), sandbox.describe("tools.distinct")]
""",
    )
    for entry in (same_entry, distinct_entry):
        assert entry["immediate_result"] == "{spid: int} | {name: str}"
        assert entry["returns"] == "{spid: int} | {name: str} | Job"
    assert same_entry["job_result"] == same_entry["immediate_result"]
    assert distinct_entry["job_result"] == "{name: str}"
