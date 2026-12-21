"""Host functions for one sandbox program."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    CallToolResult,
    Exchange,
    NeedInput,
    NeedsInput,
    TaskHandle,
    TextContent,
)
from aiohttp_tiny_mcp.protocol.core import LOG_LEVELS, failure_text
from aiohttp_tiny_mcp.protocol.models import CallToolParams, GetPromptParams, ReadResourceParams
from aiohttp_tiny_mcp.server.resource_auth import resource_refusal, visible_resource
from aiohttp_tiny_mcp.server.specs import ResourceSpec
from aiohttp_tiny_mcp.server.task_records import WAIT_STEP, TaskNotFound
from aiohttp_tiny_mcp.server.task_tools import (
    TaskCancelled,
    TaskFailed,
    TaskGet,
    TaskNotReady,
    mcp_task_get,
)

from .catalogue import Catalogue, attribute
from .dispatch import Operations, PendingCall
from .functions import Function
from .runtime import bounded_json, error_message, monty

if TYPE_CHECKING:
    from . import CodeMode

TASKS_MODULE = """
import asyncio
import _jobs

class Job:
    def __init__(self, reference):
        self.reference = reference
        self.pending = None

    async def wait(self):
        if self.pending is None:
            self.pending = asyncio.create_task(_jobs.wait(self.reference))
        return await self.pending

def unpack(pair):
    ref, value = pair
    return Job(ref) if ref is not None else value
"""


def tool_value(result: BaseModel) -> Any:
    if not isinstance(result, CallToolResult):
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)
    if result.is_error:
        messages = [block.text for block in result.content if isinstance(block, TextContent)]
        raise RuntimeError("\n".join(messages) if messages else "Tool failed.")
    if result.structured_content is not None:
        return result.structured_content
    if len(result.content) == 1:
        block = result.content[0]
        return block.text if isinstance(block, TextContent) else block.wire()
    return [block.wire() for block in result.content]


class Bindings:
    def __init__(self, mode: CodeMode, parent: Exchange) -> None:
        self.mode = mode
        self.ops = Operations(parent, mode.tool_names)
        self.remaining = mode.limits.max_calls
        self.slots = asyncio.Semaphore(mode.limits.concurrency)
        self.tools = {
            name: spec
            for name, spec in self.ops.tools().items()
            if mode.tool_names is None or name in mode.tool_names
        }
        self.tool_functions = {key: self.bind(key) for key in self.tools if attribute(key)}
        self.tool_functions["call"] = self.call
        self.has_jobs = self.ops.forms.available and any(
            tool.task or tool.task_optional for tool in self.tools.values()
        )
        self.jobs: dict[str, tuple[str, str]] = {}

    def count_call(self) -> None:
        if not self.remaining:
            raise RuntimeError("The program reached its call limit.")
        self.remaining -= 1

    async def run(
        self, arguments: Any, invoke: Callable[[], Awaitable[Any]], *, resuming: bool = False
    ) -> Any:
        if not resuming:
            self.count_call()
        limits = self.mode.limits
        try:
            bounded_json(arguments, limits.max_argument_bytes, "Arguments")
            async with self.slots:
                try:
                    result = await invoke()
                except NeedInput:
                    raise
                except (RuntimeError, ValueError) as exc:
                    raise RuntimeError(error_message(exc, limits.max_result_bytes)) from None
                except Exception:
                    raise RuntimeError("The operation failed.") from None
            bounded_json(result, limits.max_result_bytes, "Result")
            return result
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None

    async def call(self, *args: Any, **kwargs: Any) -> Any:
        if len(args) != 1 or not isinstance(args[0], str):
            raise RuntimeError("Use tools.call(name, **kwargs).")
        name = args[0]
        return await self.invoke(CallToolParams(name=name, arguments=kwargs))

    async def resume(self, key: int, pending: NeedsInput) -> Any:
        previous = PendingCall.model_validate(pending.state)
        parent = self.ops.parent.call
        for name in pending.requests:
            wire = f"{key}:{name}"
            if wire in parent.answers:
                previous.answers[name] = parent.answers[wire]
            if wire in parent.actions:
                previous.actions[name] = parent.actions[wire]
        return await self.invoke(previous.parameters(), previous)

    async def invoke(
        self,
        params: CallToolParams | ReadResourceParams | GetPromptParams,
        previous: PendingCall | None = None,
    ) -> Any:
        arguments: Any
        if isinstance(params, CallToolParams):
            if params.name not in self.tools:
                raise RuntimeError("Tool unavailable.")
            arguments = params.arguments
        elif isinstance(params, ReadResourceParams):
            parent = self.ops.parent
            spec = visible_resource(parent.registry, parent.adapter, params.uri)
            if spec is None or self.resource_address(spec) is None:
                raise RuntimeError("Resource unavailable.")
            arguments = params.uri
        else:
            if not self.has_prompt(params.name):
                raise RuntimeError("Prompt unavailable.")
            arguments = [params.name, params.arguments]

        ref: str | None = None

        async def invoke() -> Any:
            nonlocal ref
            result = await self.ops.invoke(params, previous)
            if isinstance(params, CallToolParams) and isinstance(result, TaskHandle):
                ref = secrets.token_urlsafe(16)
                self.jobs[ref] = (params.name, result.task_id)
                return None
            return tool_value(result)

        value = await self.run(arguments, invoke, resuming=previous is not None)
        if self.has_jobs and isinstance(params, CallToolParams):
            return ref, value
        return value

    def task_id(self, ref: str) -> str:
        job = self.jobs.get(ref) if isinstance(ref, str) else None
        if job is None or job[0] not in self.tools or not self.has_jobs:
            raise RuntimeError("Job unavailable.")
        return job[1]

    async def wait(self, ref: str) -> Any:
        async def read() -> Any:
            args = TaskGet(task_id=self.task_id(ref), wait=WAIT_STEP)
            try:
                return tool_value(await mcp_task_get(args, self.ops.parent))
            except TaskNotReady:
                return None
            except TaskNotFound:
                raise RuntimeError("Job unavailable.") from None
            except (TaskFailed, TaskCancelled) as exc:
                raise RuntimeError(failure_text(exc)) from None

        # Release the slot between reads so a queued call can cancel the job.
        self.count_call()
        while (value := await self.run(ref, read, resuming=True)) is None:
            pass
        return value

    def bind(self, name: str) -> Callable[..., Awaitable[Any]]:
        async def call(*args: Any, **kwargs: Any) -> Any:
            if args:
                raise RuntimeError("Pass tool arguments by name.")
            return await self.call(name, **kwargs)

        return call

    def resource_address(self, spec: ResourceSpec) -> str | None:
        parent = self.ops.parent
        if (
            resource_refusal(spec, parent.principal)
            or parent.adapter.describe_resource(spec) is None
        ):
            return None
        if spec.definition is not None:
            address = spec.definition.uri
        else:
            assert spec.template is not None
            address = spec.template.uri_template
        allowed = self.mode.resource_uris
        return address if allowed is None or address in allowed else None

    async def read(self, uri: str) -> Any:
        return await self.invoke(ReadResourceParams(uri=uri))

    def has_prompt(self, name: str) -> bool:
        parent = self.ops.parent
        allowed = self.mode.prompt_names
        spec = parent.registry.prompts.get(name)
        return (
            (allowed is None or name in allowed)
            and spec is not None
            and parent.adapter.describe_prompt(spec) is not None
        )

    async def get(self, name: str, /, **kwargs: Any) -> Any:
        return await self.invoke(GetPromptParams(name=name, arguments=kwargs))

    def host_function(self, fn: Function) -> Callable[..., Awaitable[Any]]:
        async def call(*args: Any, **kwargs: Any) -> Any:
            return await self.run([args, kwargs], lambda: fn.invoke(*args, **kwargs))

        return call

    async def progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        if (
            type(progress) not in (int, float)
            or (total is not None and type(total) not in (int, float))
            or (message is not None and not isinstance(message, str))
        ):
            raise RuntimeError("Invalid progress arguments.")
        await self.run(
            [progress, total, message],
            lambda: self.ops.parent.progress(progress, total, message),
        )

    async def log(self, level: str, data: Any) -> None:
        if level not in LOG_LEVELS:
            raise RuntimeError("Invalid log level.")
        await self.run([level, data], lambda: self.ops.parent.log(level, data))

    def handle_os(self, *, name: str, args: tuple[Any, ...], **kwargs: Any) -> Any:
        if name in ("time.sleep", "asyncio.sleep"):
            if args[0] > 0:
                raise ValueError("Positive sleep durations are disabled.")
            return None
        if name != "Path.read_text":
            return monty.NOT_HANDLED
        if self.has_jobs and str(args[0]) == "/tasks.py":
            return TASKS_MODULE
        if str(args[0]) != "/tools.py":
            return monty.NOT_HANDLED
        # Monty starts external calls immediately. A sandbox coroutine waits for await.
        unpack = (
            "    from tasks import unpack\n    return unpack(value)\n"
            if self.has_jobs
            else "    return value\n"
        )
        return "".join(
            f"async def {key}(*args, **kwargs):\n"
            "    import _tools\n"
            f"    value = await _tools.{key}(*args, **kwargs)\n"
            f"{unpack}"
            for key in self.tool_functions
        )

    def modules(self) -> dict[str, monty.ExternalModule]:
        return {
            "_tools": monty.ExternalModule(self.tool_functions),
            **({"_jobs": monty.ExternalModule({"wait": self.wait})} if self.has_jobs else {}),
            "resources": monty.ExternalModule({"read": self.read}),
            "prompts": monty.ExternalModule({"get": self.get}),
            "sandbox": monty.ExternalModule(
                {
                    "progress": self.progress,
                    "log": self.log,
                    **Catalogue(self).api(),
                }
            ),
            **{
                module: monty.ExternalModule(
                    {name: self.host_function(fn) for name, fn in functions.items()}
                )
                for module, functions in self.mode.functions.items()
            },
        }
