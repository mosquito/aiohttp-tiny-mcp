"""Run local operations without a second transport or a second identity."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from aiohttp_tiny_mcp import (
    CallToolResult,
    Exchange,
    Failure,
    FailureKind,
    NeedInput,
    NeedsInput,
    Operation,
    Outcome,
    Value,
)
from aiohttp_tiny_mcp.protocol.core import AnswerAction, Call, InputRequest, Rejected, failure_text
from aiohttp_tiny_mcp.protocol.models import (
    CallToolParams,
    GetPromptParams,
    Params,
    ReadResourceParams,
)
from aiohttp_tiny_mcp.server.dispatcher import Dispatcher, refusal
from aiohttp_tiny_mcp.server.extension_tools import extension_tools
from aiohttp_tiny_mcp.server.resource_tools import prompt_modes, resource_modes, tool_modes
from aiohttp_tiny_mcp.server.specs import ToolSpec
from aiohttp_tiny_mcp.server.task_records import TaskNotFound
from aiohttp_tiny_mcp.server.task_tools import (
    TASKS_EXTENSION,
    TaskCancel,
    TaskCancelled,
    TaskFailed,
    TaskGet,
    TaskNotReady,
    TaskUpdate,
    mcp_task_cancel,
    mcp_task_update,
    owner_of,
    task_result,
)

DIRECT = "This operation needs input. Call it directly outside code_mode."


class PendingCall(BaseModel):
    operation: Operation
    params: dict[str, Any]
    state: Any
    answers: dict[str, Any]
    actions: dict[str, AnswerAction]

    def parameters(self) -> CallToolParams | ReadResourceParams | GetPromptParams:
        if self.operation is Operation.CALL_TOOL:
            return CallToolParams.model_validate(self.params)
        if self.operation is Operation.READ_RESOURCE:
            return ReadResourceParams.model_validate(self.params)
        if self.operation is Operation.GET_PROMPT:
            return GetPromptParams.model_validate(self.params)
        raise ValueError("Invalid pending operation.")


class PendingConfirm(BaseModel):
    """A question from `sandbox.confirm` that waits for the answer of the user."""

    model_config = ConfigDict(extra="forbid")
    confirm: str


def pending(state: Any) -> PendingCall | PendingConfirm:
    """Read the saved state of a host call that waits for input."""
    if isinstance(state, dict) and state.keys() == {"confirm"}:
        return PendingConfirm.model_validate(state)
    return PendingCall.model_validate(state)


class ChildExchange(Exchange):
    job: TaskGet | TaskCancel | TaskUpdate | None = None

    async def push(
        self, key: str, request: InputRequest, *, timeout: float | None = None
    ) -> Mapping[str, Any]:
        raise NeedInput({key: request})


class Operations(Dispatcher):
    def __init__(self, parent: Exchange, allowed: frozenset[str] | None = None) -> None:
        self.parent = parent
        super().__init__(parent.registry)
        jobs = self.registry.task_records is not None

        ex = self.parent
        specs = self.registry.tools | extension_tools(self.registry, ex)
        if jobs:
            specs.update(self.registry.extensions[TASKS_EXTENSION].tools)
        self.tools: dict[str, ToolSpec] = {
            name: spec
            for name, spec in specs.items()
            if name != "code_mode"
            and (allowed is None or name in allowed)
            and ex.adapter.describe_tool(spec) is not None
            and (not spec.task or jobs)
            and refusal(spec, ex.principal) is None
        }
        self.job_tools = {
            name for name, tool in self.tools.items() if jobs and (tool.task or tool.task_optional)
        }

    async def serve(self, ex: Exchange) -> Outcome:
        # Use the normal handlers without the transport's input and resume steps.
        try:
            if isinstance(ex, ChildExchange) and ex.job is not None:
                # The sandbox can supply any id. Only the store identifies the issuing tool.
                tasks = self.registry.tasks
                owner = owner_of(ex)
                record = await tasks.read(ex.job.task_id, owner)
                if record.tool not in self.job_tools:
                    raise TaskNotFound(record.id)
                if isinstance(ex.job, TaskCancel):
                    return Value(result=CallToolResult.of(await mcp_task_cancel(ex.job, ex)))
                if isinstance(ex.job, TaskUpdate):
                    return Value(result=CallToolResult.of(await mcp_task_update(ex.job, ex)))
                if not record.requests and not record.status.is_final():
                    record = await tasks.wait(record.id, owner, ex.job.wait)
                if record.requests:
                    return NeedsInput(record.requests)
                return Value(result=task_result(record, ex))
            if ex.call.operation is Operation.CALL_TOOL:
                spec = self.tools.get(ex.call.target or "")
                if spec is None:
                    return Failure(FailureKind.UNKNOWN_TARGET, "Tool unavailable.")
                return await self.run_tool(ex, spec, task_readable=spec.name in self.job_tools)
            if ex.call.operation is Operation.READ_RESOURCE:
                return await self.read_resource(ex)
            if ex.call.operation is Operation.GET_PROMPT:
                return await self.get_prompt(ex)
            return Failure(FailureKind.UNKNOWN_METHOD, "Operation unavailable.")
        except NeedInput as exc:
            return NeedsInput(exc.requests, exc.state)
        except Rejected as exc:
            return exc.failure
        except TaskNotReady as exc:
            return Value(result=exc.record.handle())
        except TaskNotFound:
            return Failure(FailureKind.UNKNOWN_TARGET, "Job unavailable.")
        except (TaskFailed, TaskCancelled) as exc:
            return Failure(FailureKind.INTERNAL, failure_text(exc))

    async def invoke(
        self,
        request: CallToolParams
        | ReadResourceParams
        | GetPromptParams
        | TaskGet
        | TaskCancel
        | TaskUpdate,
        previous: PendingCall | None = None,
    ) -> BaseModel:
        parent = self.parent
        if parent.cancelled.is_set():
            raise asyncio.CancelledError
        job = None
        arguments: dict[str, Any]
        if isinstance(request, TaskGet | TaskCancel | TaskUpdate):
            job = request
            if isinstance(job, TaskUpdate):
                action = "update"
            else:
                action = "get" if isinstance(job, TaskGet) else "cancel"
            operation = Operation.EXTENSION
            target = f"tasks/{action}"
            arguments = {"taskId": job.task_id}
            if isinstance(job, TaskUpdate):
                arguments["inputResponses"] = job.input_responses
            params = Params.model_validate(arguments)
        elif isinstance(request, ReadResourceParams):
            params = request
            operation = Operation.READ_RESOURCE
            target, arguments = params.uri, {}
        else:
            params = request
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
            answers=previous.answers if previous else {},
            actions=previous.actions if previous else {},
            state=previous.state if previous else None,
        )
        child = ChildExchange(self.registry, parent.request, parent.adapter, call, parent.session)
        child.job = job
        child.principal = parent.principal
        child.cancelled = parent.cancelled
        child.send = parent.send
        child.sse = parent.sse
        outcome = await self.run(child)
        if isinstance(outcome, NeedsInput):
            asked = NeedInput(outcome.requests)
            if job is not None:
                if (
                    isinstance(job, TaskGet)
                    and (parent.adapter.carries_state or self.pushable(child, asked))
                    and not child.missing_capabilities(asked.requests.values())
                ):
                    raise asked
                raise RuntimeError("Job input unavailable.")
            if (
                parent.call.target == "code_mode"
                and (parent.adapter.carries_state or self.pushable(child, asked))
                and outcome.requests
                and not child.missing_capabilities(asked.requests.values())
            ):
                saved = PendingCall(
                    operation=operation,
                    params=params.wire(),
                    state=outcome.state,
                    answers=dict(call.answers),
                    actions=dict(call.actions),
                )
                raise NeedInput(outcome.requests, saved.model_dump(mode="json"))
            modes = {
                Operation.CALL_TOOL: tool_modes,
                Operation.GET_PROMPT: prompt_modes,
                Operation.READ_RESOURCE: resource_modes,
            }
            if "native" in modes[operation](self.registry, parent.request):
                raise RuntimeError(DIRECT)
            raise RuntimeError("This operation needs input that this connection cannot provide.")
        if isinstance(outcome, Failure):
            raise RuntimeError(outcome.message)
        return outcome.result
