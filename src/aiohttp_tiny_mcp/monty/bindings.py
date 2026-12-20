"""Host functions for one sandbox program."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from aiohttp_tiny_mcp import CallToolResult, Exchange, TextContent
from aiohttp_tiny_mcp.protocol.core import LOG_LEVELS
from aiohttp_tiny_mcp.protocol.models import CallToolParams, GetPromptParams, ReadResourceParams
from aiohttp_tiny_mcp.server.resource_auth import resource_refusal, visible_resource
from aiohttp_tiny_mcp.server.specs import ResourceSpec
from aiohttp_tiny_mcp.server.tasks import stop

from .catalogue import Catalogue, attribute
from .dispatch import Operations
from .functions import Function
from .runtime import bounded_json, error_message, monty

if TYPE_CHECKING:
    from . import CodeMode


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
        self.ops = Operations(parent)
        self.remaining = mode.limits.max_calls
        self.slots = asyncio.Semaphore(mode.limits.concurrency)
        self.active: set[asyncio.Task[Any]] = set()
        self.tools = {
            name: spec
            for name, spec in self.ops.tools().items()
            if mode.tool_names is None or name in mode.tool_names
        }
        self.tool_functions = {key: self.bind(key) for key in self.tools if attribute(key)}
        self.tool_functions["call"] = self.call

    def count_call(self) -> None:
        if not self.remaining:
            raise RuntimeError("The program reached its call limit.")
        self.remaining -= 1

    async def run(self, arguments: Any, invoke: Callable[[], Awaitable[Any]]) -> Any:
        self.count_call()
        limits = self.mode.limits
        task = asyncio.current_task()
        assert task is not None
        self.active.add(task)
        try:
            bounded_json(arguments, limits.max_argument_bytes, "Arguments")
            async with self.slots:
                try:
                    result = await invoke()
                except (RuntimeError, ValueError) as exc:
                    raise RuntimeError(error_message(exc, limits.max_result_bytes)) from None
                except Exception:
                    raise RuntimeError("The operation failed.") from None
            bounded_json(result, limits.max_result_bytes, "Result")
            return result
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        finally:
            self.active.discard(task)

    async def aclose(self) -> None:
        # A cancelled interpreter can leave host callbacks in the event loop.
        self.remaining = 0
        await stop(*self.active)

    async def call(self, *args: Any, **kwargs: Any) -> Any:
        if len(args) != 1 or not isinstance(args[0], str):
            raise RuntimeError("Use tools.call(name, **kwargs).")
        name = args[0]
        if name not in self.tools:
            raise RuntimeError("Tool unavailable.")

        async def invoke() -> Any:
            return tool_value(await self.ops.invoke(CallToolParams(name=name, arguments=kwargs)))

        return await self.run(kwargs, invoke)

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
        async def invoke() -> Any:
            parent = self.ops.parent
            spec = visible_resource(parent.registry, parent.adapter, uri)
            if spec is None or self.resource_address(spec) is None:
                raise RuntimeError("Resource unavailable.")
            return tool_value(await self.ops.invoke(ReadResourceParams(uri=uri)))

        return await self.run(uri, invoke)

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
        async def invoke() -> Any:
            if not self.has_prompt(name):
                raise RuntimeError("Prompt unavailable.")
            params = GetPromptParams(name=name, arguments=kwargs)
            return tool_value(await self.ops.invoke(params))

        return await self.run([name, kwargs], invoke)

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
        if name != "Path.read_text" or str(args[0]) != "/tools.py":
            return monty.NOT_HANDLED
        # Monty starts external calls immediately. A sandbox coroutine waits for await.
        return "".join(
            f"async def {key}(*args, **kwargs):\n"
            "    import _tools\n"
            f"    return await _tools.{key}(*args, **kwargs)\n"
            for key in self.tool_functions
        )

    def modules(self) -> dict[str, monty.ExternalModule]:
        return {
            "_tools": monty.ExternalModule(self.tool_functions),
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
