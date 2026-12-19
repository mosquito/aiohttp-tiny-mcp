"""Run local operations without a second transport or a second identity."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    Exchange,
    Failure,
    FailureKind,
    NeedInput,
    NeedsInput,
    Operation,
    Outcome,
)
from aiohttp_tiny_mcp.protocol.core import Call, InputRequest, Rejected
from aiohttp_tiny_mcp.protocol.models import CallToolParams, GetPromptParams, ReadResourceParams
from aiohttp_tiny_mcp.server.dispatcher import Dispatcher, refusal
from aiohttp_tiny_mcp.server.extension_tools import extension_tools
from aiohttp_tiny_mcp.server.specs import ToolSpec
from aiohttp_tiny_mcp.server.task_tools import task_forms

DIRECT = "This operation needs input. Call it directly outside code_mode."


class ChildExchange(Exchange):
    def refuse_input_after_task(self) -> None:
        # A request for input can restart a handler that already changed data.
        raise NeedInput({})

    async def push(
        self, key: str, request: InputRequest, *, timeout: float | None = None
    ) -> Mapping[str, Any]:
        raise NeedInput({})


class Operations(Dispatcher):
    def __init__(self, parent: Exchange) -> None:
        self.parent = parent
        super().__init__(parent.registry)

    def tools(self) -> dict[str, ToolSpec]:
        ex = self.parent
        specs = self.registry.tools | extension_tools(self.registry, ex)
        forms = task_forms(self.registry, ex)
        return {
            name: spec
            for name, spec in specs.items()
            if name != "code_mode"
            and ex.adapter.describe_tool(spec) is not None
            and (not spec.task or forms.available)
            and refusal(spec, ex.principal) is None
        }

    async def serve(self, ex: Exchange) -> Outcome:
        # Use the normal handlers without the transport's input and resume steps.
        try:
            if ex.call.operation is Operation.CALL_TOOL:
                if ex.call.target not in self.tools():
                    return Failure(FailureKind.UNKNOWN_TARGET, "Tool unavailable.")
                return await self.call_tool(ex)
            if ex.call.operation is Operation.READ_RESOURCE:
                return await self.read_resource(ex)
            if ex.call.operation is Operation.GET_PROMPT:
                return await self.get_prompt(ex)
            return Failure(FailureKind.UNKNOWN_METHOD, "Operation unavailable.")
        except NeedInput:
            return Failure(FailureKind.INPUT_UNSUPPORTED, DIRECT)
        except Rejected as exc:
            return exc.failure

    async def invoke(
        self, params: CallToolParams | ReadResourceParams | GetPromptParams
    ) -> BaseModel:
        parent = self.parent
        if parent.cancelled.is_set():
            raise asyncio.CancelledError
        if isinstance(params, ReadResourceParams):
            operation = Operation.READ_RESOURCE
            target, arguments = params.uri, {}
        else:
            operation = (
                Operation.CALL_TOOL if isinstance(params, CallToolParams) else Operation.GET_PROMPT
            )
            target, arguments = params.name, params.arguments
        call = Call(
            operation=operation,
            id=parent.id,
            target=target,
            arguments=arguments,
            params=params,
            client=parent.call.client,
            progress_token=parent.call.progress_token,
            log_level=parent.log_level,
            raw=params.wire(),
        )
        child = ChildExchange(self.registry, parent.request, parent.adapter, call, parent.session)
        child.principal = parent.principal
        child.cancelled = parent.cancelled
        child.send = parent.send
        child.sse = parent.sse
        outcome = await self.run(child)
        if isinstance(outcome, NeedsInput):
            raise RuntimeError(DIRECT)
        if isinstance(outcome, Failure):
            raise RuntimeError(outcome.message)
        return outcome.result
