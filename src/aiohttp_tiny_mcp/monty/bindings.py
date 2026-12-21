"""Host functions for one sandbox program."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    CallToolResult,
    Exchange,
    NeedInput,
    NeedsInput,
    Page,
    TaskHandle,
    TextContent,
)
from aiohttp_tiny_mcp.protocol.core import LOG_LEVELS, AnswerAction
from aiohttp_tiny_mcp.protocol.models import CallToolParams, GetPromptParams, ReadResourceParams
from aiohttp_tiny_mcp.server.resource_auth import resource_refusal, visible_resource
from aiohttp_tiny_mcp.server.specs import ResourceSpec
from aiohttp_tiny_mcp.server.task_records import WAIT_STEP
from aiohttp_tiny_mcp.server.task_tools import TaskCancel, TaskGet, TaskUpdate

from .catalogue import Catalogue, attribute
from .dispatch import Operations, PendingCall
from .functions import Function
from .runtime import bounded_json, error_message, monty

if TYPE_CHECKING:
    from . import CodeMode

TASKS_MODULE = """
import asyncio
import _jobs

pending = {}

class Job:
    def __init__(self, id):
        if not isinstance(id, str) or not id:
            raise RuntimeError("Job unavailable.")
        self.id = id

    async def wait(self):
        if self.id not in pending:
            pending[self.id] = asyncio.create_task(_jobs.wait(self.id))
        return await pending[self.id]

    async def cancel(self):
        return await _jobs.cancel(self.id)

    def __repr__(self):
        return "Job(id=%r)" % self.id

def unpack(pair):
    task_id, value = pair
    return value if task_id is None else Job(id=task_id)
"""

CURSOR_SOURCE = """
class {cursor}:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments
        self.next_cursor = arguments.get("cursor")
        self.done = False

    async def next(self):
        if self.done:
            return None
        import _tools
        items, token = await _tools.call(self.name, **self.arguments)
        self.next_cursor = token
        self.done = token is None
        self.arguments["cursor"] = token
        return items

    async def fetch_all(self):
        items = []
        while (page := await self.next()) is not None:
            items.extend(page)
        return items

    def __repr__(self):
        arguments = dict(self.arguments)
        arguments.pop("cursor", None)
        return "{cursor}(tool=%r, arguments=%r, cursor=%r, done=%r)" % (
            self.name, arguments, self.next_cursor, self.done
        )
"""
CURSOR_FIELDS = frozenset({"name", "arguments", "next_cursor", "done"})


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
        self.pool: monty.AsyncMonty | None = None
        self.os: monty.OsHandler | None = None
        self.cwd = PurePosixPath("/")
        self.ops = Operations(parent, mode.tool_names)
        self.remaining = mode.limits.max_calls
        self.slots = asyncio.Semaphore(mode.limits.concurrency)
        self.tools = self.ops.tools
        self.tool_functions = {key: self.bind(key) for key in self.tools if attribute(key)}
        self.tool_functions["call"] = self.call
        self.has_jobs = bool(self.ops.job_tools)
        self.cursor = "Cursor"
        while self.cursor in self.tool_functions:
            self.cursor += "_"

    def budget(self) -> dict[str, int | float]:
        limits = self.mode.limits.budget()
        if self.pool is not None:
            limits.pop("max_processes", None)
        return limits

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
        parent = self.ops.parent.call
        if isinstance(pending.state, str):
            task_id = pending.state
            replies = {}
            for name in pending.requests:
                wire = f"{key}:{name}"
                action = parent.actions.get(wire, AnswerAction.ACCEPT)
                replies[name] = {"action": action.value}
                if action is AnswerAction.ACCEPT:
                    replies[name]["content"] = parent.answers[wire]
            update = TaskUpdate(task_id=task_id, input_responses=replies)

            async def submit():
                return tool_value(await self.ops.invoke(update))

            await self.run(replies, submit, resuming=True)
            return await self.poll(task_id)
        previous = PendingCall.model_validate(pending.state)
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

        task_id: str | None = None

        async def invoke() -> Any:
            nonlocal task_id
            result = await self.ops.invoke(params, previous)
            if isinstance(params, CallToolParams) and isinstance(result, TaskHandle):
                if params.name not in self.ops.job_tools:
                    raise RuntimeError("Job unavailable.")
                task_id = result.task_id
                return None
            return tool_value(result)

        value = await self.run(arguments, invoke, resuming=previous is not None)
        if isinstance(params, CallToolParams):
            if self.tools[params.name].paged:
                try:
                    page = Page.model_validate(value)
                except ValueError:
                    raise RuntimeError("The tool returned an invalid page.") from None
                if page.next_cursor is not None and page.next_cursor == params.arguments.get(
                    "cursor"
                ):
                    raise RuntimeError("The tool repeated the cursor.")
                return page.items, page.next_cursor
            if self.has_jobs:
                return task_id, value
        return value

    async def wait(self, task_id: str) -> Any:
        self.count_call()
        return await self.poll(task_id)

    async def poll(self, task_id: str) -> Any:
        async def read() -> Any:
            args = TaskGet(task_id=task_id, wait=WAIT_STEP)
            try:
                result = await self.ops.invoke(args)
            except NeedInput as exc:
                raise NeedInput(exc.requests, task_id) from None
            return None if isinstance(result, TaskHandle) else tool_value(result)

        # Release the slot between reads so a queued call can cancel the job.
        while (value := await self.run(task_id, read, resuming=True)) is None:
            pass
        return value

    async def cancel(self, task_id: str) -> str:
        async def cancel() -> str:
            return tool_value(await self.ops.invoke(TaskCancel(task_id=task_id)))

        return await self.run(task_id, cancel)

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

    def handle_os(self, *, name: monty.OsFunction, args: tuple[Any, ...], **kwargs: Any) -> Any:
        if name in ("time.sleep", "asyncio.sleep"):
            if args[0] > 0:
                raise ValueError("Positive sleep durations are disabled.")
            return None
        if name == "Path.read_text":
            if args[0] == self.cwd / "tools.py":
                return self.tools_module()
            if self.has_jobs and args[0] == self.cwd / "tasks.py":
                return TASKS_MODULE
            # Monty checks for a package before it loads a module.
            if args[0] == self.cwd / "tools/__init__.py" or (
                self.has_jobs and args[0] == self.cwd / "tasks/__init__.py"
            ):
                return monty.NOT_HANDLED
        if self.os is not None:
            return self.os(name=name, args=args, **kwargs)
        return monty.NOT_HANDLED

    def output(self, value: Any) -> Any:
        """Replace each cursor and job in the program output with its text."""
        if isinstance(value, dict):
            return {key: self.output(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.output(item) for item in value]
        if not isinstance(value, monty.MontyClassProxy):
            return value
        fields = value.attributes
        if self.has_jobs and value.name == "Job" and fields.keys() == {"id"}:
            return f"Job(id={fields['id']!r})"
        if (
            value.name != self.cursor
            or fields.keys() != CURSOR_FIELDS
            or not isinstance(fields["arguments"], dict)
        ):
            return value
        arguments = {key: item for key, item in fields["arguments"].items() if key != "cursor"}
        return (
            f"{self.cursor}(tool={fields['name']!r}, arguments={arguments!r}, "
            f"cursor={fields['next_cursor']!r}, done={fields['done']!r})"
        )

    def tools_module(self) -> str:
        # Monty starts external calls immediately. A sandbox coroutine waits for await.
        unpack = (
            "    from tasks import unpack\n    return unpack(value)\n"
            if self.has_jobs
            else "    return value\n"
        )
        paged = tuple((name,) for name, tool in self.tools.items() if tool.paged)
        cursor = self.cursor
        source = [CURSOR_SOURCE.format(cursor=cursor)] if paged else []
        for key in self.tool_functions:
            source.append(f"async def {key}(*args, **kwargs):\n")
            if key == "call" and paged:
                source.append(
                    f"    if args in {paged!r}:\n        return {cursor}(args[0], kwargs)\n"
                )
            elif key in self.tools and self.tools[key].paged:
                source.append(f"    if not args:\n        return {cursor}({key!r}, kwargs)\n")
            source.append(
                f"    import _tools\n    value = await _tools.{key}(*args, **kwargs)\n{unpack}"
            )
        return "".join(source)

    def modules(self) -> dict[str, monty.ExternalModule]:
        return {
            "_tools": monty.ExternalModule(self.tool_functions),
            **(
                {"_jobs": monty.ExternalModule({"wait": self.wait, "cancel": self.cancel})}
                if self.has_jobs
                else {}
            ),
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
