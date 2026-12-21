import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    AdapterSet,
    CallToolResult,
    Client,
    ClientError,
    Exchange,
    MemorySessionStore,
    Registry,
    TaskHandle,
    elicit,
    elicit_accept,
    elicit_decline,
)
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.server.task_records import TaskNotFound
from aiohttp_tiny_mcp.testing import connect, pick, serving


class Empty(BaseModel):
    pass


def service(store=None):
    registry = Registry("questions", "1", extensions=[Tasks(store=store)])

    @registry.tool
    async def review(args: Empty, ex: Exchange) -> TaskHandle[str]:
        async def work(job):
            answer = await job.ask("ok", elicit("Publish?"))
            return "yes" if answer.accepted else "no"

        return await ex.create_task(work)

    return registry


async def test_native_task_input_across_nodes():
    store = MemorySessionStore()
    first, second = service(store), service(store)
    async with (
        serving(first) as url,
        serving(second) as other,
        Client(url, pick("2026-07-28"), extensions={TASKS_EXTENSION: {}}) as creator,
        Client(other, pick("2026-07-28"), extensions={TASKS_EXTENSION: {}}) as responder,
    ):
        task = await creator.call_tool("review", {})
        params = {"taskId": task["taskId"]}
        await first.tasks.wait(task["taskId"], seconds=3)
        question = await responder.request_method("tasks/get", params)
        assert question["status"] == "input_required"
        (key,) = question["inputRequests"]
        reply = {**params, "inputResponses": {key: elicit_accept({})}}
        await responder.request_method("tasks/update", reply)
        repeated = await responder.request_method("tasks/update", reply)
        assert repeated["resultType"] == "complete"
        record = await first.tasks.wait(task["taskId"], seconds=3)
        assert record.result["content"][0]["text"] == "yes"
        assert not record.requests and not record.responses


async def test_task_input_via_tools():
    async with connect(service(), adapter="2025-11-25") as client:
        created = await client.call_tool("review", {})
        params = {"task_id": created.structured_content["taskId"]}
        question = await client.call_tool("mcp_task_get", {**params, "wait": 3})
        (key,) = question.structured_content["inputRequests"]
        reply = await client.call_tool(
            "mcp_task_update", {**params, "input_responses": {key: elicit_decline()}}
        )
        assert not reply.is_error
        done = await client.call_tool("mcp_task_get", {**params, "wait": 3})
        assert done.content[0].text == "no"


@pytest.mark.parametrize("version", AdapterSet.default().by_version)
@pytest.mark.parametrize("extensions", [{}, {TASKS_EXTENSION: {}}])
async def test_client_task_input(version, extensions):
    registry = service()
    async with connect(registry, adapter=version, extensions=extensions) as client:
        task = client.task(await client.call_tool("review", {}))
        assert task is not None
        await registry.tasks.wait(task.id, seconds=3)
        question = await task.get()
        assert question.status == "input_required"
        (key,) = question.input_requests
        with pytest.raises(ClientError):
            await task.update({key: {"action": "unknown"}})
        await task.update({key: elicit_accept({})})
        await registry.tasks.wait(task.id, seconds=3)
        done = await task.get()
        assert done.status == "completed"
        assert done.result.content[0].text == "yes"

        second = client.task(await client.call_tool("review", {}))
        assert second is not None
        await second.cancel()
        assert (await second.get()).status == "cancelled"
        immediate = CallToolResult.model_validate(
            {
                "content": [],
                "structuredContent": {"taskId": task.id, "resultType": "task"},
                "_meta": {"task_id": task.id},
            }
        )
        assert client.task(immediate) is None


async def test_partial_answers_and_access():
    tasks = service().tasks
    task = await tasks.open("alice")
    for key in ("first", "second"):
        await tasks.change(task.id, question=(key, elicit("Continue?")))
    reply = {"first": elicit_decline()}
    with pytest.raises(TaskNotFound):
        await tasks.update(task.id, "bob", reply)
    with pytest.raises(ValueError):
        await tasks.update(task.id, "alice", {"first": {"action": "unknown"}})
    await tasks.update(task.id, "alice", {**reply, "unknown": elicit_accept({})})
    pending = await tasks.read(task.id, "alice")
    assert pending.status == "input_required" and list(pending.requests) == ["second"]
    assert "decline" not in json.dumps(pending.state())
    await tasks.update(task.id, "alice", {"first": elicit_accept({})})
    assert (await tasks.read(task.id, "alice")).responses == reply
    await tasks.cancel(task.id, "alice")
    await tasks.update(task.id, "alice", {"second": elicit_accept({})})
    assert (await tasks.read(task.id, "alice")).status == "cancelled"
