"""Run a program until it finishes or needs input from the client."""

from __future__ import annotations

import asyncio
import gzip
import inspect
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveFloat

from aiohttp_tiny_mcp import Exchange, NeedInput, NeedsInput
from aiohttp_tiny_mcp.server.tasks import stop

from .bindings import Bindings
from .dispatch import PendingCall
from .dispatch import pending as read_pending
from .runtime import Runtime, bounded_json, monty
from .snapshots import unpack

# The interpreter stops at a call of these functions until the host gives the result.
# A synchronous method, such as Cursor.__next__, can use them.
BLOCKING = frozenset({"_pages.read"})


class Checkpoint(BaseModel):
    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64", allow_inf_nan=False)
    program_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    snapshot: bytes
    pending: dict[int, NeedsInput]
    remaining: NonNegativeInt
    seconds: PositiveFloat

    def requests(self):
        return {
            f"{key}:{name}": request
            for key, pending in self.pending.items()
            for name, request in pending.requests.items()
        }


def context(ex: Exchange, bindings: Bindings) -> dict[str, Any]:
    principal = ex.principal
    return {
        "owner": principal.identity if principal else None,
        "scopes": sorted(principal.scopes) if principal else [],
        "protocol": ex.adapter.version,
        "has_jobs": bindings.has_jobs,
        "limits": bindings.mode.limits.model_dump(),
    }


async def restore(ex: Exchange, bindings: Bindings) -> Checkpoint | None:
    if ex.state is None and not ex.call.answers and not ex.call.actions:
        return None
    if isinstance(ex.state, Checkpoint):
        # Only the stream dispatcher can supply a live checkpoint.
        return ex.state
    invalid = ValueError("Invalid Code Mode request state.")
    if not ex.adapter.carries_state or not isinstance(ex.state, dict):
        raise invalid
    stored = ex.state.get("context")
    if ex.state.get("engine") != "monty" or ex.state.get("engine_version") != monty.__version__:
        raise ValueError("sandbox killed")
    if stored != context(ex, bindings) or ex.state.get("encoding") != "gzip":
        raise invalid
    try:
        limits = bindings.mode.limits
        raw = await asyncio.to_thread(
            unpack, ex.state["snapshot"], 2 * (limits.memory_limit + limits.max_code_bytes)
        )
        saved = Checkpoint.model_validate({**ex.state["checkpoint"], "snapshot": raw})
        for pending in saved.pending.values():
            if not isinstance(pending.state, str):
                call = read_pending(pending.state)
                if isinstance(call, PendingCall):
                    call.parameters()
    except (KeyError, TypeError, ValueError, EOFError, OSError, zlib.error):
        raise invalid from None
    if (
        not saved.pending
        or saved.remaining > bindings.mode.limits.max_calls
        or saved.seconds > bindings.mode.limits.timeout
        or not all(ex.answered(key) for key in saved.requests())
    ):
        raise invalid
    return saved


async def suspend(ex: Exchange, bindings: Bindings, saved: Checkpoint) -> NeedInput:
    limits = bindings.mode.limits
    requests = saved.requests()
    if not ex.adapter.can_ask and bindings.ops.pushable(ex, NeedInput(requests)):
        return NeedInput(requests, saved)
    state = {
        "context": context(ex, bindings),
        "engine": "monty",
        "engine_version": monty.__version__,
        "encoding": "gzip",
        "checkpoint": saved.model_dump(mode="json", exclude={"snapshot"}),
    }
    limit = 2 * (limits.memory_limit + limits.max_code_bytes)
    bounded_json(state, max(0, limit - len(saved.snapshot)), "Saved program metadata")
    state["snapshot"] = await asyncio.to_thread(gzip.compress, saved.snapshot, compresslevel=5)
    return NeedInput(requests, state)


async def answer(
    fn: Callable[..., Awaitable[Any]], /, *args: Any, **kwargs: Any
) -> monty.ExternalSettledResult | NeedsInput:
    try:
        return {"return_value": await fn(*args, **kwargs)}
    except NeedInput as exc:
        return NeedsInput(exc.requests, exc.state)
    except Exception as exc:
        return {"exception": exc}


@dataclass
class Execute:
    """Start or resume the program for this call to CodeMode.run."""

    bindings: Bindings
    code: str
    program_id: str
    checkpoint: Checkpoint | None

    async def __call__(
        self,
        *,
        pool: monty.AsyncMonty | None = None,
        os: monty.OsHandler | None = None,
        mount: monty.MountDir | list[monty.MountDir] | None = None,
        cwd: str = "/",
    ) -> Any:
        """Use the supplied resources for this call. The application owns them."""
        ex = self.bindings.ops.parent
        runtime = ex.registry.code_mode
        assert runtime is not None
        self.bindings.pool = pool
        self.bindings.os = os
        self.bindings.cwd = PurePosixPath(cwd)
        value = await execute(
            runtime,
            self.bindings,
            self.code,
            self.checkpoint,
            self.bindings.resume,
            program_id=self.program_id,
            mount=mount,
        )
        if isinstance(value, Checkpoint):
            raise await suspend(ex, self.bindings, value)
        return value


async def execute(
    runtime: Runtime,
    bindings: Bindings,
    code: str,
    checkpoint: Checkpoint | None = None,
    resume: Callable[[int, NeedsInput], Awaitable[Any]] | None = None,
    *,
    program_id: str,
    mount: monty.MountDir | list[monty.MountDir] | None = None,
) -> Any:
    limits = bindings.mode.limits
    parent = bindings.ops.parent
    modules = bindings.modules()
    functions = {
        f"{name}.{key}": fn
        for name, module in modules.items()
        for key, fn in module.attrs.items()
        if inspect.iscoroutinefunction(fn)
    }
    clock = asyncio.get_running_loop().time
    deadline = clock() + (checkpoint.seconds if checkpoint else limits.timeout)
    running: dict[int, asyncio.Task[monty.ExternalSettledResult | NeedsInput]] = {}
    waiting: dict[int, NeedsInput] = {}

    def blocking(step: Any) -> monty.AsyncFunctionSnapshot | None:
        if (
            isinstance(step, monty.AsyncFunctionSnapshot)
            and not step.is_os_function
            and step.function_name in BLOCKING
        ):
            return step
        return None

    def save(step: monty.AsyncFunctionSnapshot | monty.AsyncFutureSnapshot, pending) -> Checkpoint:
        return Checkpoint(
            program_id=program_id,
            snapshot=step.dump(),
            pending=pending,
            remaining=bindings.remaining,
            seconds=deadline - clock(),
        )

    async with runtime.session(
        pool=bindings.pool,
        deadline=deadline,
        limits=limits.interpreter(),
        modules=modules,
        identity=parent.principal.identity if parent.principal is not None else None,
    ) as session:
        try:
            if checkpoint is None:
                step = await session.feed_start(
                    code,
                    cwd=str(bindings.cwd),
                    mount=mount,
                    os=bindings.handle_os,
                    inputs={"ToolError": RuntimeError},
                    print_callback=lambda *_: None,
                )
            else:
                assert resume is not None
                bindings.remaining = checkpoint.remaining
                try:
                    step = await session.load_snapshot(
                        checkpoint.snapshot,
                        mount=mount,
                        os=bindings.handle_os,
                        print_callback=lambda *_: None,
                    )
                except (ValueError, RuntimeError, monty.MontyError):
                    raise ValueError("Invalid Code Mode snapshot.") from None
                if (call := blocking(step)) is not None:
                    (key, pending), *others = checkpoint.pending.items()
                    if others or key != call.call_id:
                        raise ValueError("Invalid pending calls.")
                    result = await answer(resume, key, pending)
                    if isinstance(result, NeedsInput):
                        return save(call, {key: result})
                    step = await call.resume(result)
                elif (
                    not isinstance(step, monty.AsyncFutureSnapshot)
                    or set(step.pending_call_ids) != checkpoint.pending.keys()
                ):
                    raise ValueError("Invalid pending calls.")
                else:
                    for key, pending in checkpoint.pending.items():
                        running[key] = asyncio.create_task(answer(resume, key, pending))

            while not isinstance(step, monty.MontyComplete):
                if (call := blocking(step)) is not None:
                    result = await answer(functions[call.function_name], *call.args, **call.kwargs)
                    if isinstance(result, NeedsInput):
                        if running or waiting:
                            # A saved program waits at this call only.
                            # It cannot keep the other calls.
                            result = monty.ExternalException(
                                exception=RuntimeError(
                                    "A for loop over a cursor cannot ask the user "
                                    "while other calls run. Use await cursor.next()."
                                )
                            )
                        else:
                            return save(call, {call.call_id: result})
                    step = await call.resume(result)
                elif isinstance(step, monty.AsyncFutureSnapshot):
                    if not running:
                        if not waiting:
                            raise ValueError("Missing host call.")
                        return save(step, waiting)
                    await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
                    results: dict[int, monty.ExternalSettledResult] = {}
                    for key, task in list(running.items()):
                        if task.done():
                            del running[key]
                            result = task.result()
                            if isinstance(result, NeedsInput):
                                waiting[key] = result
                            else:
                                results[key] = result
                    if results:
                        step = await step.resume(results)
                elif (
                    isinstance(step, monty.AsyncFunctionSnapshot)
                    and not step.is_os_function
                    and (fn := functions.get(step.function_name)) is not None
                ):
                    running[step.call_id] = asyncio.create_task(
                        answer(fn, *step.args, **step.kwargs)
                    )
                    step = await step.resume({"future": ...})
                else:
                    step = await step.resume_auto()
            return step.output
        finally:
            await stop(*running.values())
