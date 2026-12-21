"""Optional Python programs for a local MCP registry."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Set
from typing import Any, ClassVar, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, PositiveFloat, PositiveInt

from aiohttp_tiny_mcp import CallToolResult, Exchange, Extension, Hint, Registry, Text, TextContent

from .bindings import Bindings
from .execution import Execute, restore
from .functions import RESERVED, Function, Modules, check_name
from .guide import DEFAULT_GUIDE
from .resources import publish
from .runtime import TIMEOUT, Runtime, bounded_json, error_message, monty

__all__ = ["CodeMode", "Execute"]

log = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


class Limits(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, allow_inf_nan=False)
    max_processes: PositiveInt | None
    time_source: Literal["wall", "cpu"] | None
    max_calls: PositiveInt
    max_suspensions: PositiveInt | None
    concurrency: PositiveInt
    user_concurrency: PositiveInt
    timeout: PositiveFloat
    turn_timeout: PositiveFloat
    memory_limit: PositiveInt
    max_code_bytes: PositiveInt
    max_argument_bytes: PositiveInt
    max_result_bytes: PositiveInt
    max_output_bytes: PositiveInt

    def interpreter(self) -> monty.ResourceLimits:
        return {
            "max_feed_duration_secs": self.timeout,
            # Stop computation that does not call the host, such as an endless loop.
            "max_turn_duration_secs": min(self.turn_timeout, self.timeout),
            "max_total_sleep_secs": 0.0,
            "max_memory": self.memory_limit,
            "max_recursion_depth": 128,
            # Allow for host calls, future resolutions and name lookups.
            "max_suspensions": self.max_suspensions or max(1024, 4 * self.max_calls),
        }

    def budget(self) -> dict[str, int | float]:
        limits = self.model_dump(exclude_none=True)
        limits.update(self.interpreter())
        del limits["max_memory"]
        return limits


class Program(BaseModel):
    code: Text


def selected(names: Set[str] | None) -> frozenset[str] | None:
    if names is None:
        return None
    if isinstance(names, str) or not all(isinstance(name, str) for name in names):
        raise TypeError("Use a set of names.")
    return frozenset(names)


class CodeMode(Extension):
    """Run one Python program with the operations that the caller can use.

    Omit a filter to include all permitted entries. Use an empty set to exclude all.
    Resource filters contain registered URIs or URI templates.

    Supply an open pool to share it. Set pool_owner=True with a new pool
    to let the registry start and close it. Omit pool to use the default
    pool. Only the default pool accepts max_processes.

    The memory limit counts interpreter allocations. It does not bound process
    memory or a host callback. One long operation can finish after the timer.
    A timeout does not undo changes or stop a synchronous host function.
    """

    GUIDE: ClassVar[str] = DEFAULT_GUIDE

    def __init__(
        self,
        *,
        tools: Set[str] | None = None,
        resources: Set[str] | None = None,
        prompts: Set[str] | None = None,
        modules: Modules | None = None,
        pool: monty.AsyncMonty | None = None,
        pool_owner: bool = False,
        max_processes: int | None = None,
        time_source: Literal["wall", "cpu"] | None = None,
        max_calls: int = 1024,
        max_suspensions: int | None = None,
        concurrency: int = 8,
        user_concurrency: int = 4,
        timeout: float = 60.0,
        turn_timeout: float = 0.5,
        memory_limit: int = 64 * 1024 * 1024,
        max_code_bytes: int = 64 * 1024,
        max_argument_bytes: int = 256 * 1024,
        max_result_bytes: int = 1024 * 1024,
        max_output_bytes: int = 256 * 1024,
    ) -> None:
        super().__init__("aiohttp-tiny-mcp/code-mode")
        if not isinstance(pool_owner, bool):
            raise TypeError("Use a boolean for pool_owner.")
        if pool is not None and max_processes is not None:
            raise ValueError("Set either pool or max_processes.")
        if pool is not None and time_source is not None:
            raise ValueError("Set either pool or time_source.")
        if pool is None and max_processes is None:
            max_processes = 32
        if pool is None and time_source is None:
            # Monty supports CPU time only on Linux.
            time_source = "cpu" if sys.platform.startswith("linux") else "wall"
        self.pool = pool
        self.pool_owner = pool is None or pool_owner
        publish(self)
        self.tool_names = selected(tools)
        self.resource_uris = selected(resources)
        self.prompt_names = selected(prompts)
        self.functions: dict[str, dict[str, Function]] = {}
        for module, functions in (modules or {}).items():
            for name, fn in functions.items():
                self.function(module=module, name=name)(fn)
        self.limits = Limits(
            max_processes=max_processes,
            time_source=time_source,
            max_calls=max_calls,
            max_suspensions=max_suspensions,
            concurrency=concurrency,
            user_concurrency=user_concurrency,
            timeout=timeout,
            turn_timeout=turn_timeout,
            memory_limit=memory_limit,
            max_code_bytes=max_code_bytes,
            max_argument_bytes=max_argument_bytes,
            max_result_bytes=max_result_bytes,
            max_output_bytes=max_output_bytes,
        )

    def function(self, *, module: str, name: str | None = None) -> Callable[[F], F]:
        """Expose a host function. Interpreter memory limits do not apply to its work."""
        check_name(module)
        if module in RESERVED:
            raise ValueError(f"Reserved module: {module}")

        def register(fn: F) -> F:
            key = getattr(fn, "__name__", "") if name is None else name
            check_name(key)
            if key in self.functions.get(module, {}):
                raise ValueError(f"Duplicate function: {module}.{key}")
            self.functions.setdefault(module, {})[key] = Function(fn)
            return fn

        return register

    def attach(self, registry: Registry) -> None:
        registry.tool(
            self.code_mode, annotations=Hint.DESTRUCTIVE | ~Hint.READ_ONLY, streaming=True
        )
        registry.code_mode = Runtime(
            self.limits.max_processes,
            self.limits.timeout,
            frozenset(self.resources),
            registry.request_state,
            pool=self.pool,
            pool_owner=self.pool_owner,
            user_concurrency=self.limits.user_concurrency,
            time_source=self.limits.time_source or "wall",
        )

    async def run(self, ex: Exchange, program_id: str, execute: Execute) -> Any:
        """Run one part of a program. The program ID stays the same after input.

        Override this method to supply a file system. Return the result of
        await execute(...). Let NeedInput propagate when the program pauses.
        """
        return await execute()

    async def code_mode(self, args: Program, ex: Exchange) -> CallToolResult:
        """Combine MCP calls in a Python sandbox.

        Import `sandbox`. Find operations with `sandbox.tools()`, `sandbox.search(query)`
        or `sandbox.describe(name)` without `await`.
        Import `tools`, `resources` or `prompts`. Await each MCP call.
        Pass tool arguments by name, as in `await tools.read(sensor="north")`.
        Use the last expression for the JSON result.
        To ask the user before a write, use `if await sandbox.confirm(message):`.
        Assume writes persist after errors or timeouts.
        For examples, read code-mode://guide or run `import sandbox; sandbox.guide()`.
        """
        limits = self.limits
        if len(args.code.encode()) > limits.max_code_bytes:
            return CallToolResult.failure(f"Code exceeds {limits.max_code_bytes} bytes.")
        bindings = Bindings(self, ex)
        try:
            checkpoint = await restore(ex, bindings)
            program_id = checkpoint.program_id if checkpoint else uuid4().hex
            execute = Execute(bindings, args.code, program_id, checkpoint)
            value = await self.run(ex, program_id, execute)
        except TimeoutError:
            return CallToolResult.failure(TIMEOUT)
        except (monty.MontyRuntimeError, monty.MontySyntaxError, ValueError) as exc:
            return CallToolResult.failure(error_message(exc, limits.max_output_bytes))
        except monty.MontyError as exc:
            # The text can contain details of the worker process, so only the log gets it.
            log.warning("Code Mode worker failed: %s", exc)
            return CallToolResult.failure("The Python worker could not complete the program.")

        try:
            value = bindings.output(value)
            text = bounded_json(value, limits.max_output_bytes, "Output")
        except RecursionError:
            return CallToolResult.failure("Output must be a JSON value.")
        except ValueError as exc:
            return CallToolResult.failure(str(exc))
        return CallToolResult(content=[TextContent(text=text)], structured_content=value)
