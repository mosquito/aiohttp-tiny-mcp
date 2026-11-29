"""Task records live in the shared store and keep their first final state."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest

from aiohttp_tiny_mcp import MemorySessionStore, Registry
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.protocol.models import CallToolResult, ImageContent, TaskStatus
from aiohttp_tiny_mcp.server.task_records import TaskNotFound, TaskRecords
from aiohttp_tiny_mcp.storage.namespaces import namespace

pytestmark = pytest.mark.timeout(10)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def records(**settings: Any) -> TaskRecords:
    return TaskRecords(MemorySessionStore(), **settings)


async def test_a_new_task_is_readable_at_once():
    tasks = records()
    opened = await tasks.open()
    read = await tasks.read(opened.id)
    assert read.status == "working"
    assert read.result is None
    assert read.status is TaskStatus.WORKING
    assert not read.status.is_final()


async def test_a_task_id_is_not_guessable():
    tasks = records()
    first, second = await tasks.open(), await tasks.open()
    assert first.id != second.id
    assert len(first.id) >= 32


async def test_the_handle_carries_the_wire_fields():
    clock = Clock()
    tasks = records(retention=60, poll_interval=2.5, clock=clock)
    handle = (await tasks.open()).handle()
    assert handle.wire() == {
        "taskId": handle.task_id,
        "status": "working",
        "createdAt": "1970-01-01T00:16:40.000Z",
        "lastUpdatedAt": "1970-01-01T00:16:40.000Z",
        "ttlMs": 60_000,
        "pollIntervalMs": 2_500,
    }


async def test_a_write_extends_the_reported_lifetime():
    clock = Clock()
    tasks = records(retention=60, clock=clock)
    opened = await tasks.open()
    clock.now += 30
    await tasks.set_status(opened.id, "half done")
    read = await tasks.read(opened.id)
    assert read.message == "half done"
    assert read.ttl_ms == 90_000
    assert read.handle().last_updated_at == "1970-01-01T00:17:10.000Z"


async def test_a_result_completes_the_task():
    tasks = records()
    opened = await tasks.open()
    assert await tasks.set_result(opened.id, "report text") is True
    read = await tasks.read(opened.id)
    assert read.status == "completed"
    assert read.result == {"content": [{"type": "text", "text": "report text"}], "isError": False}


async def test_a_tool_error_is_a_completed_task():
    tasks = records()
    opened = await tasks.open()
    await tasks.set_result(opened.id, CallToolResult.failure("no such report"))
    read = await tasks.read(opened.id)
    assert read.status == "completed"
    assert read.result is not None
    assert read.result["isError"] is True


async def test_an_image_result_is_stored_whole():
    tasks = records()
    opened = await tasks.open()
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")
    await tasks.set_result(opened.id, CallToolResult(content=[image]))
    read = await tasks.read(opened.id)
    assert read.result is not None
    assert read.result["content"] == [
        {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"}
    ]


async def test_an_error_fails_the_task():
    tasks = records()
    opened = await tasks.open()
    assert await tasks.set_error(opened.id, "worker lost", data={"node": "b"}) is True
    read = await tasks.read(opened.id)
    assert read.status == "failed"
    assert read.message == "worker lost"
    assert read.error == {"code": -32603, "message": "worker lost", "data": {"node": "b"}}


@pytest.mark.parametrize("first", ["result", "error", "cancel"])
async def test_the_first_final_state_is_permanent(first):
    tasks = records()
    opened = await tasks.open()
    finish = {
        "result": lambda: tasks.set_result(opened.id, "one"),
        "error": lambda: tasks.set_error(opened.id, "broken"),
        "cancel": lambda: tasks.set_cancelled(opened.id),
    }
    assert await finish[first]() is True
    before = await tasks.read(opened.id)
    for name, later in finish.items():
        assert await later() is False, name
    assert await tasks.set_status(opened.id, "late") is False
    assert await tasks.read(opened.id) == before


async def test_a_write_to_an_unknown_task_is_dropped():
    tasks = records()
    assert await tasks.set_result("missing", "one") is False
    assert await tasks.set_cancelled("missing") is False
    assert await tasks.find("missing") is None
    with pytest.raises(TaskNotFound):
        await tasks.read("missing")


async def test_only_the_owner_reads_an_owned_task():
    tasks = records()
    opened = await tasks.open("https://issuer#alice")
    assert (await tasks.read(opened.id, "https://issuer#alice")).id == opened.id
    for other in ("https://issuer#bob", None):
        with pytest.raises(TaskNotFound):
            await tasks.read(opened.id, other)


async def test_each_caller_reads_a_task_without_an_owner():
    tasks = records()
    opened = await tasks.open(None)
    assert (await tasks.read(opened.id, None)).id == opened.id
    assert (await tasks.read(opened.id, "https://issuer#alice")).id == opened.id


async def test_a_task_stays_in_its_namespace():
    tasks = records()
    token = namespace.set("tenant-a")
    try:
        opened = await tasks.open()
        assert (await tasks.read(opened.id)).namespace == "tenant-a"
    finally:
        namespace.reset(token)
    with pytest.raises(TaskNotFound):
        await tasks.read(opened.id)
    # Trusted code completes the task without the namespace of the caller.
    assert await tasks.set_result(opened.id, "done") is True


async def test_a_task_expires_after_its_retention():
    clock = Clock()
    store = MemorySessionStore(clock=clock)
    tasks = TaskRecords(store, retention=60, clock=clock)
    opened = await tasks.open()
    clock.now += 59
    await tasks.set_result(opened.id, "done")
    clock.now += 59
    assert (await tasks.read(opened.id)).status == "completed"
    clock.now += 2
    with pytest.raises(TaskNotFound):
        await tasks.read(opened.id)


async def test_a_wait_ends_when_the_result_arrives():
    tasks = records()
    opened = await tasks.open()

    async def finish() -> None:
        await asyncio.sleep(0.05)
        await tasks.set_result(opened.id, "done")

    worker = asyncio.create_task(finish())
    started = asyncio.get_running_loop().time()
    read = await tasks.wait(opened.id, seconds=5)
    await worker
    assert read.status == "completed"
    assert asyncio.get_running_loop().time() - started < 1


async def test_a_wait_sees_a_write_of_a_different_process():
    store = MemorySessionStore()
    here, there = TaskRecords(store), TaskRecords(store)
    opened = await here.open()

    async def finish() -> None:
        await asyncio.sleep(0.05)
        await there.set_result(opened.id, "done")

    worker = asyncio.create_task(finish())
    read = await here.wait(opened.id, seconds=5)
    await worker
    assert read.status == "completed"


async def test_a_wait_returns_the_current_state_at_its_limit():
    tasks = records(max_wait=0.05)
    opened = await tasks.open()
    started = asyncio.get_running_loop().time()
    read = await tasks.wait(opened.id, seconds=60)
    assert read.status == "working"
    assert asyncio.get_running_loop().time() - started < 1
    assert (await tasks.wait(opened.id)).status == "working"


class Contended(MemorySessionStore):
    """Refuse the first saves, as a store does when a different node wrote first."""

    def __init__(self, refusals: int) -> None:
        super().__init__()
        self.refusals = refusals

    async def save(
        self,
        session_id: str,
        data: Mapping[str, Any],
        *,
        expected_version: int,
        ttl_seconds: int,
    ) -> bool:
        if self.refusals > 0:
            self.refusals -= 1
            return False
        return await super().save(
            session_id, data, expected_version=expected_version, ttl_seconds=ttl_seconds
        )


async def test_a_write_that_loses_the_version_check_is_tried_again():
    tasks = TaskRecords(Contended(refusals=3))
    opened = await tasks.open()
    assert await tasks.set_result(opened.id, "done") is True
    assert (await tasks.read(opened.id)).status == "completed"


async def test_a_write_gives_up_on_a_store_that_always_refuses():
    tasks = TaskRecords(Contended(refusals=10_000))
    opened = await tasks.open()
    with pytest.raises(RuntimeError, match="changed too frequently"):
        await tasks.set_result(opened.id, "done")


@pytest.mark.parametrize("name", ["retention", "poll_interval", "max_wait"])
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_a_time_setting_must_be_positive_and_finite(name, value):
    with pytest.raises(ValueError, match=name):
        Tasks(**{name: value})


@pytest.mark.parametrize("value", ["60", None, True])
def test_a_time_setting_must_be_a_number(value):
    with pytest.raises(TypeError, match="retention"):
        Tasks(retention=value)


def test_a_registry_without_the_extension_has_no_tasks():
    registry = Registry("jobs", "1")
    with pytest.raises(RuntimeError, match="install the Tasks extension"):
        _ = registry.tasks


def test_the_extension_gives_the_registry_its_tasks():
    registry = Registry("jobs", "1")
    registry.extension(Tasks(retention=90.5, poll_interval=2, max_wait=30))
    assert TASKS_EXTENSION in registry.extensions
    assert registry.tasks.store is registry.session_store
    assert registry.tasks.retention == 90.5
    assert registry.tasks.poll_interval == 2
    assert registry.tasks.max_wait == 30


def test_the_extension_can_use_its_own_store():
    own = MemorySessionStore()
    registry = Registry("jobs", "1")
    registry.extension(Tasks(store=own, tools=False))
    assert registry.tasks.store is own


def test_two_registries_do_not_share_the_records():
    settings = Tasks()
    first, second = Registry("a", "1"), Registry("b", "1")
    first.extension(settings)
    second.extension(settings)
    assert first.tasks is not second.tasks


def test_the_extension_is_installed_one_time_only():
    registry = Registry("jobs", "1")
    registry.extension(Tasks())
    with pytest.raises(ValueError, match="duplicate extension"):
        registry.extension(Tasks())


@pytest.mark.parametrize(
    ("status", "final"),
    [
        (TaskStatus.WORKING, False),
        (TaskStatus.INPUT_REQUIRED, False),
        (TaskStatus.COMPLETED, True),
        (TaskStatus.CANCELLED, True),
        (TaskStatus.FAILED, True),
    ],
)
def test_only_three_states_are_final(status, final):
    assert status.is_final() is final
    assert f"{status}" == status.value
