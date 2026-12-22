"""Give a task to the client in the form that the client can use.

A client that declares the Tasks extension gets the native result and reads
the task with `tasks/get`. Other clients get the handle as a tool result and
read the task with the tool `mcp_task_get`, which the extension declares.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from aiohttp_tiny_mcp.protocol.models import (
    TASK_ID_KEY,
    CallToolResult,
    Meta,
    TaskHandle,
    TaskStatus,
    TextContent,
)

from .exchange import Exchange
from .extension_tools import declares, shows_tools
from .task_records import TaskRecord

if TYPE_CHECKING:
    from .registry import Registry

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
TASK_TOOL_NAMES = frozenset({"mcp_task_get", "mcp_task_cancel", "mcp_task_update"})

#: The wait that a tool result recommends to the model, in seconds.
SUGGESTED_WAIT = 30


@dataclass(frozen=True, slots=True)
class TaskForms:
    """The forms of a task that one request can use."""

    #: The client declares the Tasks extension on this request.
    native: bool
    #: The request gets the task tools.
    tools: bool

    @property
    def available(self) -> bool:
        return self.native or self.tools


NO_TASKS = TaskForms(native=False, tools=False)


def task_forms(registry: Registry, ex: Exchange) -> TaskForms:
    """Select the forms of a task for this request.

    The tools follow the rule for the tools of each extension.
    """
    spec = registry.extensions.get(TASKS_EXTENSION)
    if spec is None or not spec.serves(ex.adapter.version):
        return NO_TASKS
    return TaskForms(
        native=declares(ex, TASKS_EXTENSION),
        tools=bool(spec.tools) and shows_tools(ex, TASKS_EXTENSION),
    )


def owner_of(ex: Exchange) -> str | None:
    """Give the identity that owns the tasks of this caller, or None without one."""
    return ex.principal.identity if ex.principal is not None else None


def suggested_wait(ex: Exchange) -> int:
    return max(1, int(min(SUGGESTED_WAIT, ex.registry.tasks.max_wait)))


class TaskNotReady(Exception):
    """The task did not reach a final state in the time of the call."""

    def __init__(self, record: TaskRecord, wait: int) -> None:
        super().__init__(record.id)
        self.record = record
        self.wait = wait

    def __mcp_repr__(self) -> str:
        progress = f": {self.record.message}" if self.record.message else ""
        return (
            f"Task {self.record.id} is still working{progress}. "
            f"Call mcp_task_get again with wait={self.wait}."
        )


class TaskFailed(Exception):
    """The work of the task ended with an error."""

    def __init__(self, record: TaskRecord) -> None:
        super().__init__(record.id)
        self.record = record

    def __mcp_repr__(self) -> str:
        reason = (self.record.error or {}).get("message") or self.record.message or "no details"
        return f"Task {self.record.id} failed: {reason}"


class TaskCancelled(Exception):
    """The task was cancelled and has no result."""

    def __init__(self, record: TaskRecord) -> None:
        super().__init__(record.id)
        self.record = record

    def __mcp_repr__(self) -> str:
        reason = f": {self.record.message}" if self.record.message else "."
        return f"Task {self.record.id} was cancelled{reason}"


class TaskGet(BaseModel):
    task_id: str = Field(description="The id of the task.")
    wait: float = Field(
        default=0,
        ge=0,
        description="Seconds to wait for the result. 0 returns the current state at once.",
    )
    state: bool = Field(default=False, description="Return the full task state.")


class TaskCancel(BaseModel):
    task_id: str = Field(description="The id of the task.")


class TaskUpdate(BaseModel):
    task_id: str
    input_responses: dict[str, dict[str, Any]]


async def mcp_task_update(args: TaskUpdate, ex: Exchange) -> str:
    """Answer pending task questions. Use the keys from inputRequests."""
    await ex.registry.tasks.update(args.task_id, owner_of(ex), args.input_responses)
    return "The task received the answers."


async def mcp_task_get(args: TaskGet, ex: Exchange) -> CallToolResult:
    """Get the result of a task that a tool started.

    Returns the tool result or pending questions for mcp_task_update.
    Set wait to wait for a result or a question. Other states give a tool error.
    """
    record = await ex.registry.tasks.wait(args.task_id, owner_of(ex), args.wait, exchange=ex)
    if args.state or record.status is TaskStatus.INPUT_REQUIRED:
        return CallToolResult.of(record.state())
    return task_result(record, ex)


def task_result(record: TaskRecord, ex: Exchange) -> CallToolResult:
    if record.status is TaskStatus.COMPLETED:
        return CallToolResult.model_validate(record.result or {"content": []})
    if record.status is TaskStatus.FAILED:
        raise TaskFailed(record)
    if record.status is TaskStatus.CANCELLED:
        raise TaskCancelled(record)
    raise TaskNotReady(record, suggested_wait(ex))


async def mcp_task_cancel(args: TaskCancel, ex: Exchange) -> str:
    """Cancel a task that a tool started.

    A task that is already complete stays complete, and its result stays readable.
    """
    record = await ex.registry.tasks.cancel(args.task_id, owner_of(ex), exchange=ex)
    if record.status is TaskStatus.CANCELLED:
        return f"Task {record.id} is cancelled."
    return f"Task {record.id} is already {record.status}. It was not cancelled."


def handle_result(handle: TaskHandle[Any], ex: Exchange) -> CallToolResult:
    """Give the handle as a tool result to a client without native Tasks."""
    text = (
        f"Task {handle.task_id} started. To get the result, call mcp_task_get with "
        f'task_id="{handle.task_id}" and wait={suggested_wait(ex)}.'
    )
    wire = handle.wire()
    content = [TextContent(text=text)]
    if ex.adapter.version < "2025-06-18" and "_meta" in wire:
        content.append(TextContent(text=json.dumps(wire)))
    return CallToolResult(
        content=content,
        structured_content=wire,
        meta=Meta.model_validate({TASK_ID_KEY: handle.task_id}),
    )
