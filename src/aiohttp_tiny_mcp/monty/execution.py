"""Run a program until it finishes or needs input from the client."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, NonNegativeInt, PositiveFloat

from aiohttp_tiny_mcp import Exchange, NeedInput, NeedsInput
from aiohttp_tiny_mcp.server.tasks import stop

from .bindings import Bindings
from .dispatch import PendingCall
from .runtime import Runtime, bounded_json, monty


class Checkpoint(BaseModel):
    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64", allow_inf_nan=False)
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
        "version": monty.__version__,
        "protocol": ex.adapter.version,
        "limits": bindings.mode.limits.model_dump(),
    }


def restore(ex: Exchange, bindings: Bindings) -> Checkpoint | None:
    if ex.state is None and not ex.call.answers and not ex.call.actions:
        return None
    invalid = ValueError("Invalid Code Mode request state.")
    if not ex.adapter.carries_state or not isinstance(ex.state, dict):
        raise invalid
    stored = ex.state.get("context")
    if isinstance(stored, dict) and stored.get("version") != monty.__version__:
        raise ValueError("sandbox killed")
    if stored != context(ex, bindings):
        raise invalid
    try:
        saved = Checkpoint.model_validate(ex.state["checkpoint"])
        for pending in saved.pending.values():
            PendingCall.model_validate(pending.state).parameters()
    except (KeyError, ValueError):
        raise invalid from None
    if (
        not saved.pending
        or saved.remaining > bindings.mode.limits.max_calls
        or saved.seconds > bindings.mode.limits.timeout
        or not all(ex.answered(key) for key in saved.requests())
    ):
        raise invalid
    return saved


def suspend(ex: Exchange, bindings: Bindings, saved: Checkpoint) -> NeedInput:
    limits = bindings.mode.limits
    state = {"context": context(ex, bindings), "checkpoint": saved.model_dump(mode="json")}
    # Allow for base64 expansion and the source in the snapshot.
    bounded_json(state, 2 * (limits.memory_limit + limits.max_code_bytes), "Saved program")
    return NeedInput(saved.requests(), state)


async def answer(
    fn: Callable[..., Awaitable[Any]], /, *args: Any, **kwargs: Any
) -> monty.ExternalSettledResult | NeedsInput:
    try:
        return {"return_value": await fn(*args, **kwargs)}
    except NeedInput as exc:
        return NeedsInput(exc.requests, exc.state)
    except Exception as exc:
        return {"exception": exc}


async def execute(
    runtime: Runtime,
    bindings: Bindings,
    code: str,
    checkpoint: Checkpoint | None = None,
    resume: Callable[[int, NeedsInput], Awaitable[Any]] | None = None,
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
    async with runtime.session(
        deadline=deadline,
        limits=limits.interpreter(),
        modules=modules,
        identity=parent.principal.identity if parent.principal is not None else None,
    ) as session:
        try:
            if checkpoint is None:
                step = await session.feed_start(
                    code,
                    cwd="/",
                    os=bindings.handle_os,
                    inputs={"ToolError": RuntimeError},
                    print_callback=lambda *_: None,
                )
            else:
                assert resume is not None
                bindings.remaining = checkpoint.remaining
                try:
                    step = await session.load_snapshot(
                        checkpoint.snapshot, os=bindings.handle_os, print_callback=lambda *_: None
                    )
                except (ValueError, RuntimeError, monty.MontyError):
                    raise ValueError("Invalid Code Mode snapshot.") from None
                if (
                    not isinstance(step, monty.AsyncFutureSnapshot)
                    or set(step.pending_call_ids) != checkpoint.pending.keys()
                ):
                    raise ValueError("Invalid pending calls.")
                for key, pending in checkpoint.pending.items():
                    running[key] = asyncio.create_task(answer(resume, key, pending))

            while not isinstance(step, monty.MontyComplete):
                if isinstance(step, monty.AsyncFutureSnapshot):
                    if not running:
                        if not waiting:
                            raise ValueError("Missing host call.")
                        return Checkpoint(
                            snapshot=step.dump(),
                            pending=waiting,
                            remaining=bindings.remaining,
                            seconds=deadline - clock(),
                        )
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
