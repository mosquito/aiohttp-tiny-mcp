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
    elicit,
)
from aiohttp_tiny_mcp.protocol.core import LOG_LEVELS, AnswerAction
from aiohttp_tiny_mcp.protocol.models import CallToolParams, GetPromptParams, ReadResourceParams
from aiohttp_tiny_mcp.server.resource_auth import resource_refusal, visible_resource
from aiohttp_tiny_mcp.server.specs import ResourceSpec
from aiohttp_tiny_mcp.server.task_records import WAIT_STEP
from aiohttp_tiny_mcp.server.task_tools import TaskCancel, TaskGet, TaskUpdate

from .catalogue import Catalogue, attribute
from .dispatch import Operations, PendingCall, PendingConfirm
from .dispatch import pending as read_pending
from .functions import Function
from .lib import SOURCES, uri
from .runtime import bounded_json, error_message, monty

if TYPE_CHECKING:
    from . import CodeMode

CURSOR_FIELDS = frozenset({"name", "arguments", "next_cursor", "done", "rest"})
URL_FIELDS = frozenset(uri.URL.__dataclass_fields__)
QUERY_FIELDS = frozenset(uri.Query.__dataclass_fields__)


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
        previous = read_pending(pending.state)
        if isinstance(previous, PendingConfirm):
            action = parent.actions.get(f"{key}:confirm", AnswerAction.ACCEPT)
            return action is AnswerAction.ACCEPT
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
                return result.wire().get("_meta", {})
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

    async def confirm(self, *args: Any) -> bool:
        """Ask the user to agree. Return False if the user declines or cancels."""
        message = args[0] if len(args) == 1 else None
        if not isinstance(message, str) or not message:
            raise RuntimeError("Use sandbox.confirm(message) with a message that is not empty.")

        async def ask() -> bool:
            parent = self.ops.parent
            asked = NeedInput(
                {"confirm": elicit(message)}, PendingConfirm(confirm=message).model_dump()
            )
            if (
                parent.call.target != "code_mode"
                or not (parent.adapter.carries_state or self.ops.pushable(parent, asked))
                or parent.missing_capabilities(asked.requests.values())
            ):
                raise RuntimeError("This connection cannot ask the user.")
            raise asked

        return await self.run(message, ask)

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
            for module, source in SOURCES.items():
                if module == "tasks" and not self.has_jobs:
                    continue
                if args[0] == self.cwd / f"{module}.py":
                    return source
                # Monty checks for a package before it loads a module.
                if args[0] == self.cwd / module / "__init__.py":
                    return monty.NOT_HANDLED
            if args[0] == self.cwd / "tools/__init__.py":
                return monty.NOT_HANDLED
        if self.os is not None:
            return self.os(name=name, args=args, **kwargs)
        return monty.NOT_HANDLED

    def output(self, value: Any) -> Any:
        """Replace each cursor, job and URL in the program output with its text.

        The query of a URL becomes its list of pairs.
        """
        if isinstance(value, dict):
            return {key: self.output(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.output(item) for item in value]
        if not isinstance(value, monty.MontyClassProxy):
            return value
        fields = value.attributes
        if self.has_jobs and value.name == "Job" and fields.keys() == {"id", "meta"}:
            return f"Job(id={fields['id']!r})"
        if value.name == "URL" and fields.keys() == URL_FIELDS:
            try:
                return uri.compose(
                    fields["scheme"],
                    fields["raw_user"],
                    fields["raw_password"],
                    fields["host"],
                    fields["port"],
                    fields["raw_path"],
                    fields["raw_query_string"],
                    fields["raw_fragment"],
                )
            except (TypeError, AttributeError):
                return value
        if value.name == "Query" and fields.keys() == QUERY_FIELDS:
            return self.output(fields["pairs"])
        if (
            value.name != "Cursor"
            or fields.keys() != CURSOR_FIELDS
            or not isinstance(fields["arguments"], dict)
            or not isinstance(fields["rest"], list)
        ):
            return value
        arguments = {key: item for key, item in fields["arguments"].items() if key != "cursor"}
        return (
            f"Cursor(tool={fields['name']!r}, arguments={arguments!r}, "
            f"cursor={fields['next_cursor']!r}, done={fields['done']!r}"
            + (f", rest={len(fields['rest'])})" if fields["rest"] else ")")
        )

    def tools_module(self) -> str:
        # Monty starts external calls immediately. A sandbox coroutine waits for await.
        unpack = (
            "    from tasks import unpack\n    return unpack(value)\n"
            if self.has_jobs
            else "    return value\n"
        )
        paged = tuple((name,) for name, tool in self.tools.items() if tool.paged)
        source = []
        for key in self.tool_functions:
            source.append(f"async def {key}(*args, **kwargs):\n")
            if key == "call" and paged:
                source.append(
                    f"    if args in {paged!r}:\n"
                    "        import _cursor\n        return _cursor.Cursor(args[0], kwargs)\n"
                )
            elif key in self.tools and self.tools[key].paged:
                source.append(
                    "    if not args:\n"
                    f"        import _cursor\n        return _cursor.Cursor({key!r}, kwargs)\n"
                )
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
            # The program waits for each call of this module. See execution.BLOCKING.
            "_pages": monty.ExternalModule({"read": self.call}),
            "resources": monty.ExternalModule({"read": self.read}),
            "prompts": monty.ExternalModule({"get": self.get}),
            "sandbox": monty.ExternalModule(
                {
                    "progress": self.progress,
                    "confirm": self.confirm,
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
