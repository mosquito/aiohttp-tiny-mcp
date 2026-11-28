"""Middlewares run around each call that the dispatcher serves."""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    CallToolResult,
    ClientError,
    Exchange,
    Failure,
    FailureKind,
    Handler,
    NeedsInput,
    Operation,
    Outcome,
    Registry,
    SseEndpoint,
    TextContent,
    Value,
    elicit,
)
from aiohttp_tiny_mcp.protocol.core import Rejected
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.server.dispatcher import Dispatcher
from aiohttp_tiny_mcp.testing import connect, every_revision, over_http
from tests.helpers import OldClient

pytestmark = pytest.mark.timeout(10)

VERSIONS = [adapter.version for adapter in AdapterSet.default().adapters]


class Nothing(BaseModel):
    pass


def declare(registry: Registry, events: list[Any] | None = None) -> None:
    @registry.tool
    async def work(args: Nothing) -> str:
        if events is not None:
            events.append("handler")
        return "done"

    @registry.tool
    async def boom(args: Nothing) -> str:
        raise RuntimeError("kaboom")

    @registry.resource("config://app")
    async def config(args: Nothing) -> str:
        return "debug"


def test_the_registry_keeps_its_middlewares_as_a_tuple():
    async def middleware(ex: Exchange, handler: Handler) -> Outcome:
        return await handler(ex)

    assert Registry("plain", "1").middlewares == ()
    assert Registry("wrapped", "1", middlewares=[middleware]).middlewares == (middleware,)


def test_a_registry_without_middlewares_adds_no_wrapper():
    dispatcher = Dispatcher(Registry("plain", "1"))
    assert dispatcher.handler == dispatcher.serve


async def test_the_first_middleware_is_the_outermost_one():
    events: list[Any] = []

    def named(name: str):
        async def middleware(ex: Exchange, handler: Handler) -> Outcome:
            if ex.call.operation is not Operation.CALL_TOOL:
                return await handler(ex)
            events.append(f"{name} before")
            outcome = await handler(ex)
            events.append(f"{name} after")
            return outcome

        return middleware

    registry = Registry("order", "1", middlewares=[named("outer"), named("inner")])
    declare(registry, events)

    async with connect(registry) as client:
        result = await client.call_tool("work", {})

    assert result.content[0].text == "done"
    assert events == ["outer before", "inner before", "handler", "inner after", "outer after"]


async def test_a_middleware_runs_one_time_for_each_call_on_every_revision():
    seen: list[tuple[str, Operation, str | None]] = []

    async def middleware(ex: Exchange, handler: Handler) -> Outcome:
        seen.append((ex.adapter.version, ex.call.operation, ex.call.target))
        return await handler(ex)

    registry = Registry("every", "1", middlewares=[middleware])
    declare(registry)

    async def calls(client) -> None:
        await client.list_tools()
        await client.call_tool("work", {})
        await client.read_resource("config://app")

    await every_revision(registry, calls)

    for version in VERSIONS:
        mine = [(operation, target) for found, operation, target in seen if found == version]
        assert mine.count((Operation.LIST_TOOLS, None)) == 1
        assert mine.count((Operation.CALL_TOOL, "work")) == 1
        assert mine.count((Operation.READ_RESOURCE, "config://app")) == 1


async def test_a_middleware_receives_the_outcome_of_the_call():
    outcomes: dict[str | None, Outcome] = {}

    async def middleware(ex: Exchange, handler: Handler) -> Outcome:
        outcome = await handler(ex)
        if ex.call.operation is Operation.CALL_TOOL:
            outcomes[ex.call.target] = outcome
        return outcome

    registry = Registry("outcomes", "1", middlewares=[middleware])
    declare(registry)

    async with connect(registry) as client:
        await client.call_tool("work", {})
        failed = await client.call_tool("boom", {})
        with pytest.raises(ClientError):
            await client.call_tool("missing", {})

    assert failed.is_error is True
    done = outcomes["work"]
    assert isinstance(done, Value) and done.result.is_error is False
    # A handler that raises gives a tool result, not a failure.
    raised = outcomes["boom"]
    assert isinstance(raised, Value) and raised.result.is_error is True
    missing = outcomes["missing"]
    assert isinstance(missing, Failure) and missing.kind is FailureKind.UNKNOWN_TARGET


async def test_a_middleware_can_refuse_a_call():
    events: list[Any] = []

    async def refuse(ex: Exchange, handler: Handler) -> Outcome:
        if ex.call.operation is Operation.CALL_TOOL:
            return Failure(FailureKind.ACCESS_DENIED, "rate limit exceeded")
        return await handler(ex)

    registry = Registry("refusal", "1", middlewares=[refuse])
    declare(registry, events)

    async with connect(registry) as client:
        with pytest.raises(ClientError, match="rate limit exceeded"):
            await client.call_tool("work", {})

    assert events == []


async def test_a_middleware_can_replace_the_outcome():
    async def replace(ex: Exchange, handler: Handler) -> Outcome:
        outcome = await handler(ex)
        if ex.call.operation is Operation.CALL_TOOL:
            return Value(result=CallToolResult(content=[TextContent(text="replaced")]))
        return outcome

    registry = Registry("replace", "1", middlewares=[replace])
    declare(registry)

    async with connect(registry) as client:
        result = await client.call_tool("work", {})

    assert result.content[0].text == "replaced"


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (Rejected(Failure(FailureKind.ACCESS_DENIED, "not today")), "not today"),
        (RuntimeError("broken middleware"), "RuntimeError: broken middleware"),
    ],
)
async def test_an_error_in_a_middleware_fails_one_call(error: Exception, message: str):
    fail = True

    async def middleware(ex: Exchange, handler: Handler) -> Outcome:
        if fail and ex.call.operation is Operation.CALL_TOOL:
            raise error
        return await handler(ex)

    registry = Registry("errors", "1", middlewares=[middleware])
    declare(registry)

    async with connect(registry) as client:
        with pytest.raises(ClientError, match=message):
            await client.call_tool("work", {})
        fail = False
        # The connection continues to serve calls.
        result = await client.call_tool("work", {})

    assert result.content[0].text == "done"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        # The question goes to the client on the stream of the call.
        ("2025-11-25", [Value]),
        ("2025-06-18", [Value]),
        # The result carries the question, and the client calls again.
        ("2026-07-28", [NeedsInput, Value]),
    ],
)
async def test_a_question_decides_how_many_times_a_middleware_runs(
    version: str, expected: list[type]
):
    outcomes: list[type] = []

    async def middleware(ex: Exchange, handler: Handler) -> Outcome:
        outcome = await handler(ex)
        if ex.call.operation is Operation.CALL_TOOL:
            outcomes.append(type(outcome))
        return outcome

    registry = Registry("questions", "1", middlewares=[middleware])

    @registry.tool
    async def confirm(args: Nothing, ex: Exchange) -> str:
        answer = await ex.ask("confirm", elicit("Continue?"))
        return answer.action

    async with connect(registry, adapter=version, answers={"Continue": {}}) as client:
        result = await client.call_tool("confirm", {})

    assert result.content[0].text == "accept"
    assert outcomes == expected


async def test_a_middleware_runs_over_streamable_http():
    seen: list[tuple[Operation, Any]] = []

    async def middleware(ex: Exchange, handler: Handler) -> Outcome:
        seen.append((ex.call.operation, type(ex.request)))
        return await handler(ex)

    registry = Registry("http", "1", middlewares=[middleware])
    declare(registry)

    async with over_http(registry, adapter="2025-06-18") as client:
        await client.call_tool("work", {})

    assert (Operation.CALL_TOOL, web.Request) in seen


async def test_a_middleware_runs_over_http_sse():
    seen: list[tuple[Operation, str | None]] = []

    async def middleware(ex: Exchange, handler: Handler) -> Outcome:
        seen.append((ex.call.operation, ex.call.target))
        return await handler(ex)

    registry = Registry("sse", "1", middlewares=[middleware])
    declare(registry)

    async with TestServer(SseEndpoint(registry).setup(web.Application())) as server:
        client = OldClient(str(server.make_url("")))
        try:
            await client.open()
            await client.call(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "clientInfo": {"name": "middleware-test", "version": "1"},
                    "capabilities": {},
                },
                request_id=1,
            )
            reply = await client.call("tools/call", {"name": "work", "arguments": {}}, 2)
        finally:
            await client.close()

    assert reply["result"]["content"][0]["text"] == "done"
    assert (Operation.CALL_TOOL, "work") in seen
