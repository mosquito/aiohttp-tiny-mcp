"""Newline-delimited JSON-RPC over stdin/stdout. Send logs to stderr.

Modern requests select revisions per message; legacy clients retain their negotiated adapter.
In-flight tasks support subscriptions and cancellation. HTTP header checks belong to Endpoint.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable, Mapping, Sequence, Set
from contextlib import suppress
from dataclasses import replace
from typing import Any, Literal

from aiohttp_tiny_mcp.protocol.adapter import Adapter
from aiohttp_tiny_mcp.protocol.core import (
    VERSION_QUERY_PARAM,
    Call,
    DecodeFailure,
    Failure,
    FailureKind,
    Operation,
    Preamble,
    Rejected,
)
from aiohttp_tiny_mcp.protocol.models import serialized
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

from .batch import check_batch_concurrency, run_batch
from .dispatcher import Dispatcher
from .exchange import Exchange, is_reply, relay_reply
from .registry import Registry
from .resource_tools import (
    check_options,
    select_extensions,
    select_prompts,
    select_resources,
    select_tools,
)
from .tasks import stop

log = logging.getLogger("aiohttp_tiny_mcp")

Reply = Mapping[str, Any]
Payload = Reply | list[Reply]
Writer = Callable[[Payload], Any]
ToolMode = Literal["native", "code"]
ResourceMode = Literal["native", "tool", "code"]
PromptMode = Literal["native", "resource", "tool", "code"]
ExtensionMode = Literal["native", "core"]


class StdioRequest:
    """Connection settings and app state for dependency injection."""

    def __init__(
        self,
        app_state: dict[Any, Any] | None = None,
        *,
        tools: ToolMode | Set[ToolMode] | None = None,
        resources: ResourceMode | Set[ResourceMode] | None = None,
        prompts: PromptMode | Set[PromptMode] | None = None,
        extensions: ExtensionMode | Set[ExtensionMode] | None = None,
    ) -> None:
        self.app: dict[Any, Any] = app_state if app_state is not None else {}
        self.tool_modes = select_tools(tools)
        self.resource_modes = select_resources(resources)
        self.prompt_modes = select_prompts(prompts)
        self.extensions = select_extensions(extensions)


async def serve_stdio(
    registry: Registry,
    reader: asyncio.StreamReader,
    write: Writer,
    *,
    adapters: AdapterSet | None = None,
    mcp: str | None = None,
    batch_concurrency: int = 4,
    app_state: dict[Any, Any] | None = None,
    tools: ToolMode | Set[ToolMode] | None = None,
    resources: ResourceMode | Set[ResourceMode] | None = None,
    prompts: PromptMode | Set[PromptMode] | None = None,
    extensions: ExtensionMode | Set[ExtensionMode] | None = None,
) -> None:
    """Serve an injectable reader/writer pair, without requiring process stdin/stdout."""
    check_batch_concurrency(batch_concurrency)
    adapters = adapters or AdapterSet.default()
    if mcp is not None and mcp not in adapters.by_version:
        raise ValueError(f"Unsupported mcp revision {mcp!r}. Choose from {adapters.versions}")
    query = {VERSION_QUERY_PARAM: mcp} if mcp is not None else None
    request = StdioRequest(
        app_state, tools=tools, resources=resources, prompts=prompts, extensions=extensions
    )
    if tools and "code" in request.tool_modes and registry.code_mode is None:
        raise ValueError("The code interface requires CodeMode")
    if not registry.resource_tools and (
        "code" in request.resource_modes or "code" in request.prompt_modes
    ):
        raise ValueError("The code interface for resources and prompts requires resource_tools")
    check_options(registry, request)
    dispatcher = Dispatcher(registry)
    adapter: Adapter | None = None
    active: dict[str | int, tuple[Exchange, asyncio.Task[Reply | None] | None]] = {}
    batches: set[asyncio.Task[None]] = set()
    closing = False
    declared: dict[str, Any] = {}
    level: list[str | None] = [None]

    def send(version: str, payload: Payload) -> None:
        if log.isEnabledFor(logging.DEBUG):
            log.debug("-> [%s] %s", version, serialized(payload).decode())
        write(payload)

    def keep_log_level(value: str) -> None:
        level[0] = value

    def attach(ex: Exchange) -> None:
        """Attach the notification channel before either execution path dispatches."""

        async def emit(payload: Mapping[str, Any]) -> None:
            send(ex.adapter.version, payload)

        ex.send = emit

    async def batch(selected: Adapter, calls: Sequence[Call | DecodeFailure]) -> None:
        def prepare(item: Call | DecodeFailure) -> Exchange | DecodeFailure:
            if isinstance(item, DecodeFailure):
                return item
            if item.id in active:
                failure = Failure(FailureKind.MALFORMED, "request id is already in flight")
                return DecodeFailure(item.id, failure)
            ex = Exchange(registry, request, selected, item)
            ex.keep_log_level = keep_log_level
            if item.id is not None:
                active[item.id] = (ex, None)
            return ex

        async def dispatch(item: Exchange | DecodeFailure) -> Reply | None:
            if isinstance(item, DecodeFailure):
                return selected.encode_failure(item.id, item.failure) if item.must_respond else None
            if item.call.is_notification:
                return await execute(item, collect=True)
            if item.cancelled.is_set():
                return None
            task = asyncio.create_task(execute(item, collect=True))
            active[item.id] = (item, task)
            try:
                return await task
            except asyncio.CancelledError:
                if closing or not item.cancelled.is_set():
                    raise
                return None

        # Reserve all ids so the client can cancel a queued request.
        items = [prepare(call) for call in calls]
        try:
            results = await run_batch(items, dispatch, batch_concurrency)
        finally:
            for item in items:
                if isinstance(item, Exchange) and not item.call.is_notification:
                    active.pop(item.id, None)
        replies = [reply for reply in results if reply is not None]
        if replies:
            send(selected.version, replies)

    async def execute(ex: Exchange, *, collect: bool = False) -> Reply | None:
        attach(ex)
        try:
            outcome = await dispatcher.run(ex)
            if not ex.call.is_notification and not ex.cancelled.is_set():
                reply = ex.adapter.encode(ex.call, registry, outcome)
                if collect:
                    return reply
                await ex.emit(reply)
        except asyncio.CancelledError:
            ex.cancel()
            raise
        except Exception:
            log.exception("stdio request failed")
        finally:
            if not collect and ex.call.id is not None:
                active.pop(ex.call.id, None)
        return None

    try:
        while True:
            raw = await reader.readline()
            if not raw:
                return
            raw = raw.strip()
            if not raw:
                continue

            if log.isEnabledFor(logging.DEBUG):
                log.debug("<- %s", raw.decode("utf-8", "replace"))
            pre = Preamble.of(raw, {}, query)
            if is_reply(pre.body):
                await relay_reply(registry.hub, pre.body)
                continue
            body = pre.body
            if (
                isinstance(body, dict)
                and body.get("jsonrpc") == "2.0"
                and pre.method == "notifications/cancelled"
                and "id" not in body
            ):
                params = body.get("params")
                request_id = params.get("requestId") if isinstance(params, dict) else None
                if type(request_id) in (str, int) and request_id in active:
                    exchange, task = active[request_id]
                    exchange.cancel()
                    if task is not None:
                        task.cancel()
                await asyncio.sleep(0)
                continue

            try:
                selected = (
                    adapters.select(pre)
                    if adapter is None or mcp is not None or pre.method == "initialize"
                    else adapter
                )
                calls = selected.decode(pre, registry)
            except Rejected as e:
                fallback = adapters.fallback()
                send(fallback.version, fallback.encode_failure(None, e.failure))
                continue
            if selected.has_handshake:
                for item in calls:
                    if isinstance(item, DecodeFailure):
                        continue
                    adapter = selected
                    declared.update(item.client.capabilities)
                    item.client = replace(item.client, capabilities=dict(declared))
                    if item.log_level is None:
                        item.log_level = level[0]
            if pre.is_batch:
                # Read cancellations and replies while the batch runs.
                pending = asyncio.create_task(batch(selected, calls))
                batches.add(pending)
                pending.add_done_callback(batches.discard)
                await asyncio.sleep(0)
                continue
            for item in calls:
                if isinstance(item, DecodeFailure):
                    if item.must_respond:
                        send(selected.version, selected.encode_failure(item.id, item.failure))
                    continue
                ex = Exchange(registry, request, selected, item)
                ex.keep_log_level = keep_log_level
                # Run it inline only where nothing can come back from the client. A
                # handler that waits for an answer needs this loop to keep reading, and
                # a client that offers its model can still be asked for a completion.
                # The reader must also accept cancellation while a program waits.
                program = (
                    registry.code_mode is not None
                    and item.operation is Operation.CALL_TOOL
                    and item.target == "code_mode"
                )
                if (item.is_notification and item.operation is Operation.EXTENSION) or not (
                    selected.can_ask or ex.can_ask or ex.can_push_request or program
                ):
                    attach(ex)
                    outcome = await dispatcher.run(ex)
                    if not item.is_notification:
                        send(selected.version, selected.encode(item, registry, outcome))
                elif item.is_notification:
                    continue
                elif item.id in active:
                    failure = Failure(FailureKind.MALFORMED, "request id is already in flight")
                    send(selected.version, selected.encode_failure(item.id, failure))
                else:
                    assert item.id is not None
                    active[item.id] = (ex, asyncio.create_task(execute(ex)))
                    await asyncio.sleep(0)
    finally:
        closing = True
        tasks = []
        for exchange, task in list(active.values()):
            exchange.cancel()
            if task is not None:
                tasks.append(task)
        with suppress(Exception):
            await stop(*tasks, *batches)
        with suppress(Exception):
            await registry.aclose()


async def stdin_reader() -> asyncio.StreamReader:
    """Attach stdin to the loop this coroutine runs on.

    Ask for the running loop, which is what this coroutine needs and the one
    lookup that cannot pick a different loop. `get_event_loop` returns the
    same loop while a loop runs, but it falls back to a thread-default loop,
    or fails, if this function ever runs outside one.
    """
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)
    return reader


def write_stdout(payload: Payload) -> None:
    sys.stdout.buffer.write(serialized(payload) + b"\n")
    sys.stdout.buffer.flush()


async def run_stdio(
    registry: Registry,
    *,
    adapters: AdapterSet | None = None,
    mcp: str | None = None,
    batch_concurrency: int = 4,
    app_state: dict[Any, Any] | None = None,
    tools: ToolMode | Set[ToolMode] | None = None,
    resources: ResourceMode | Set[ResourceMode] | None = None,
    prompts: PromptMode | Set[PromptMode] | None = None,
    extensions: ExtensionMode | Set[ExtensionMode] | None = None,
) -> None:
    """Serve `registry` over real stdin/stdout until stdin closes."""
    reader = await stdin_reader()
    await serve_stdio(
        registry,
        reader,
        write_stdout,
        adapters=adapters,
        mcp=mcp,
        batch_concurrency=batch_concurrency,
        app_state=app_state,
        tools=tools,
        resources=resources,
        prompts=prompts,
        extensions=extensions,
    )


__all__ = ["StdioRequest", "run_stdio", "serve_stdio"]
