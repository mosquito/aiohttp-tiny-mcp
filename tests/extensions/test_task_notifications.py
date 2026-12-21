"""A client listens for the state of its tasks with `subscriptions/listen`."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Exchange, Registry, StaticBasicAuth, elicit
from aiohttp_tiny_mcp.extensions.tasks import TASK_NOTIFICATION, TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.protocol.models import TaskHandle
from aiohttp_tiny_mcp.server.subscriptions import SUBSCRIPTION_ID, wanted
from aiohttp_tiny_mcp.storage.hub import NOTIFICATIONS, topic
from aiohttp_tiny_mcp.storage.namespaces import namespace
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore, SqliteStorage
from aiohttp_tiny_mcp.testing import pick, serving

pytestmark = pytest.mark.timeout(15)

MODERN = "2026-07-28"
DECLARED = {TASKS_EXTENSION: {}}


class Args(BaseModel):
    pages: int = 3


class Report(BaseModel):
    pages: int


def jobs(registry: Registry) -> asyncio.Event:
    """Install Tasks and a task tool whose work waits for the returned event."""
    registry.extension(Tasks())
    release = asyncio.Event()

    async def work(pages: int) -> Report:
        await release.wait()
        return Report(pages=pages)

    @registry.tool
    async def build_report(args: Args, ex: Exchange) -> TaskHandle[Report]:
        """Build the report as a task."""
        return await ex.create_task(work(args.pages))

    return release


def basic(user: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{user}-password".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def client_of(url: str, **settings: Any) -> Client:
    settings.setdefault("extensions", DECLARED)
    return Client(url, pick(MODERN), **settings)


async def refusal(url: str, task_ids: Any, extensions: dict[str, Any]) -> str:
    """Send `subscriptions/listen` for these tasks and give the text of the refusal."""
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {"extensions": extensions},
    }
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "subscriptions/listen",
        "params": {"notifications": {"taskIds": task_ids}, "_meta": meta},
    }
    headers = {
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": "subscriptions/listen",
        "Accept": "application/json, text/event-stream",
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(url, json=body, headers=headers) as response:
            text = await response.text()
    assert '"error"' in text, text
    return text


async def acknowledged(client: Client, stream: AsyncIterator[dict]) -> asyncio.Future[dict]:
    """Start to read the stream and wait for the acknowledgement of the server."""
    client.accepted = None  # ty: ignore[invalid-assignment]
    reading = asyncio.ensure_future(stream.__anext__())
    while client.accepted is None and not reading.done():
        await asyncio.sleep(0.01)
    return reading


async def test_a_listener_gets_each_state_of_its_task():
    registry = Registry("jobs", "1")
    release = jobs(registry)
    async with serving(registry) as url:
        async with client_of(url) as client, client_of(url) as listener:
            task_id = (await client.call_tool("build_report", {"pages": 7}))["taskId"]
            stream = listener.listen(extra={"taskIds": [task_id]})
            reading = await acknowledged(listener, stream)
            assert listener.accepted == {"taskIds": [task_id]}

            await registry.tasks.set_status(task_id, "Page 1 of 7")
            working = await asyncio.wait_for(reading, 5)
            assert working["method"] == TASK_NOTIFICATION
            assert working["params"]["taskId"] == task_id
            assert working["params"]["status"] == "working"
            assert working["params"]["statusMessage"] == "Page 1 of 7"
            assert SUBSCRIPTION_ID in working["params"]["_meta"]

            release.set()
            done = await asyncio.wait_for(stream.__anext__(), 5)
            polled = await client.request_method("tasks/get", {"taskId": task_id})
            await stream.aclose()
    sent = {key: value for key, value in done["params"].items() if key != "_meta"}
    assert sent["status"] == "completed"
    assert sent["result"]["structuredContent"] == {"pages": 7}
    assert sent == {key: polled[key] for key in sent}


async def test_a_listener_receives_the_pending_questions():
    registry = Registry("jobs", "1", extensions=[Tasks()])
    task = await registry.tasks.open()
    async with serving(registry) as url, client_of(url) as client:
        stream = client.listen(extra={"taskIds": [task.id]})
        reading = await acknowledged(client, stream)
        question = elicit("Continue?")
        await registry.tasks.change(task.id, question=("confirm", question))
        frame = await asyncio.wait_for(reading, 5)
        await stream.aclose()
        assert frame["params"]["status"] == "input_required"
        assert frame["params"]["inputRequests"] == {"confirm": question}


async def test_a_listener_gets_only_the_tasks_that_it_named():
    registry = Registry("jobs", "1")
    release = jobs(registry)
    async with serving(registry) as url:
        async with client_of(url) as client:
            named = (await client.call_tool("build_report", {"pages": 1}))["taskId"]
            other = (await client.call_tool("build_report", {"pages": 2}))["taskId"]
            stream = client.listen(extra={"taskIds": [named]})
            reading = await acknowledged(client, stream)
            await registry.tasks.set_status(other, "not for the listener")
            await registry.tasks.set_status(named, "for the listener")
            frame = await asyncio.wait_for(reading, 5)
            await stream.aclose()
            release.set()
    assert frame["params"]["taskId"] == named


async def test_the_acknowledgement_keeps_only_the_tasks_of_the_caller():
    auth = StaticBasicAuth(("alice", "alice-password"), ("bob", "bob-password"))
    registry = Registry("jobs", "1", auth=auth)
    release = jobs(registry)
    async with serving(registry) as url:
        alice = client_of(url, headers=basic("alice"))
        bob = client_of(url, headers=basic("bob"))
        async with alice, bob:
            hers = (await alice.call_tool("build_report", {}))["taskId"]
            his = (await bob.call_tool("build_report", {}))["taskId"]
            stream = bob.listen(extra={"taskIds": [hers, "no-such-task", his, his]})
            reading = await acknowledged(bob, stream)
            assert bob.accepted == {"taskIds": [his]}
            await registry.tasks.set_status(hers, "private")
            await registry.tasks.set_status(his, "public")
            frame = await asyncio.wait_for(reading, 5)
            await stream.aclose()
            release.set()
    assert frame["params"]["taskId"] == his


async def test_a_listener_that_owns_no_named_task_gets_an_empty_acknowledgement():
    registry = Registry("jobs", "1")
    jobs(registry)
    async with serving(registry) as url:
        async with client_of(url) as client:
            stream = client.listen(extra={"taskIds": ["no-such-task"]})
            reading = await acknowledged(client, stream)
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(reading, 5)
            assert client.accepted == {}


async def test_the_method_name_does_not_open_the_task_notifications():
    registry = Registry("jobs", "1")
    release = jobs(registry)
    async with serving(registry) as url:
        async with client_of(url) as client:
            task_id = (await client.call_tool("build_report", {}))["taskId"]
            filtered = {"method": TASK_NOTIFICATION, "topics": [task_id]}
            stream = client.listen(tools_changed=True, methods=[TASK_NOTIFICATION, filtered])
            reading = await acknowledged(client, stream)
            assert client.accepted == {"toolsListChanged": True}
            await registry.tasks.set_status(task_id, "private")
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(reading), 0.3)
            reading.cancel()
            release.set()


async def test_a_listener_that_did_not_declare_the_extension_is_refused():
    registry = Registry("jobs", "1")
    jobs(registry)
    async with serving(registry) as url:
        text = await refusal(url, ["some-task"], {})
    assert "-32021" in text
    assert TASKS_EXTENSION in text


async def test_task_ids_must_be_a_list_of_strings():
    registry = Registry("jobs", "1")
    jobs(registry)
    async with serving(registry) as url:
        text = await refusal(url, "some-task", DECLARED)
    assert "-32602" in text


def test_a_legacy_stream_does_not_carry_the_task_notifications():
    registry = Registry("jobs", "1")
    jobs(registry)
    assert TASK_NOTIFICATION in registry.broadcasts
    assert wanted({}, None, registry.open_broadcasts) == {}


def test_the_capabilities_do_not_list_the_task_notification():
    registry = Registry("jobs", "1")
    jobs(registry)
    assert pick(MODERN).capabilities(registry)["extensions"][TASKS_EXTENSION] == {}


async def test_a_write_outside_the_request_reaches_the_namespace_of_the_task():
    registry = Registry("jobs", "1")
    jobs(registry)
    token = namespace.set("tenant")
    try:
        record = await registry.tasks.open()
        events = await registry.hub.subscribe(topic(NOTIFICATIONS), wait=1)
    finally:
        namespace.reset(token)
    assert await registry.tasks.set_result(record.id, "done")
    (event,) = await events.poll()
    assert event.message["method"] == TASK_NOTIFICATION
    assert event.message["params"]["taskId"] == record.id
    assert event.message["params"]["status"] == "completed"


async def test_a_write_on_one_node_reaches_a_listener_on_another(tmp_path):
    storage = SqliteStorage(str(tmp_path / "shared.sqlite"))

    def node(name: str) -> Registry:
        registry = Registry(
            name,
            "1",
            hub=SqliteHub(storage, look_again=0.02),
            session_store=SqliteSessionStore(storage),
            hub_poll_seconds=0.2,
        )
        jobs(registry)
        return registry

    listening_node, writing_node = node("a"), node("b")
    try:
        async with serving(listening_node) as url:
            async with client_of(url) as client:
                record = await writing_node.tasks.open()
                stream = client.listen(extra={"taskIds": [record.id]})
                reading = await acknowledged(client, stream)
                assert client.accepted == {"taskIds": [record.id]}
                await writing_node.tasks.set_result(record.id, "done on b")
                frame = await asyncio.wait_for(reading, 5)
                await stream.aclose()
    finally:
        await storage.close()
    assert frame["params"]["taskId"] == record.id
    assert frame["params"]["status"] == "completed"
    assert frame["params"]["result"]["content"][0]["text"] == "done on b"
