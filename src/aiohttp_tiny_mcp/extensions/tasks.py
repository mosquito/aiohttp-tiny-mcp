"""Let a tool return a task that the client reads later (MCP Tasks extension)."""

from __future__ import annotations

from typing import Any

from aiohttp_tiny_mcp.extensions import Extension, ExtensionResult
from aiohttp_tiny_mcp.icons import Icons
from aiohttp_tiny_mcp.protocol.core import Failure, FailureKind, Rejected
from aiohttp_tiny_mcp.protocol.models import Hint, Model
from aiohttp_tiny_mcp.server.exchange import Exchange
from aiohttp_tiny_mcp.server.extension_tools import declares
from aiohttp_tiny_mcp.server.task_records import (
    TaskContext,
    TaskNotFound,
    TaskObserver,
    TaskRecord,
    TaskRecords,
    positive,
)
from aiohttp_tiny_mcp.server.task_tools import (
    TASKS_EXTENSION,
    mcp_task_cancel,
    mcp_task_get,
    mcp_task_update,
    owner_of,
)
from aiohttp_tiny_mcp.storage.namespaces import namespace
from aiohttp_tiny_mcp.storage.sessions import SessionStore

#: The notification that carries the state of a task after each write.
TASK_NOTIFICATION = "notifications/tasks"


class TaskParams(Model):
    task_id: str


class UpdateParams(TaskParams):
    input_responses: dict[str, dict[str, Any]]


async def update_task(args: UpdateParams, ex: Exchange) -> ExtensionResult:
    """Give the task one or more answers and acknowledge the update."""
    require_declaration(ex)
    try:
        await ex.registry.tasks.update(args.task_id, owner_of(ex), args.input_responses)
    except TaskNotFound:
        raise not_found(args.task_id) from None
    except ValueError:
        raise Rejected(Failure(FailureKind.INVALID_PARAMS, "Invalid task input.")) from None
    return ExtensionResult()


def require_declaration(ex: Exchange) -> None:
    """Refuse a task method of a client that did not declare the extension."""
    if declares(ex, TASKS_EXTENSION):
        return
    raise Rejected(
        Failure(
            FailureKind.MISSING_REQUIRED_CAPABILITY,
            "client did not declare the Tasks extension",
            data={"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
        )
    )


def not_found(task_id: str) -> Rejected:
    return Rejected(Failure(FailureKind.INVALID_PARAMS, f"Task not found: {task_id}"))


async def get_task(args: TaskParams, ex: Exchange) -> ExtensionResult:
    """Return the state of a task, with its result when the task is complete."""
    require_declaration(ex)
    try:
        record = await ex.registry.tasks.wait(args.task_id, owner_of(ex), exchange=ex)
    except TaskNotFound:
        raise not_found(args.task_id) from None
    return ExtensionResult.model_validate(record.state())


async def cancel_task(args: TaskParams, ex: Exchange) -> ExtensionResult:
    """Cancel a task. The reply is an empty acknowledgement."""
    require_declaration(ex)
    try:
        await ex.registry.tasks.cancel(args.task_id, owner_of(ex), exchange=ex)
    except TaskNotFound:
        raise not_found(args.task_id) from None
    return ExtensionResult()


async def accept_tasks(task_ids: list[str], ex: Exchange) -> list[str]:
    """Select the tasks that this listener can read."""
    require_declaration(ex)
    owner = owner_of(ex)
    accepted: list[str] = []
    for task_id in task_ids:
        try:
            await ex.registry.tasks.read(task_id, owner)
        except TaskNotFound:
            continue
        accepted.append(task_id)
    return accepted


class Tasks(Extension):
    """Settings of the Tasks extension for one registry.

    Each time is a number of seconds. `store` holds the task records; without
    it, the records go to the session store of the registry. A record stays
    for `retention` seconds after its last write. `poll_interval` is the
    interval that the client gets as advice. `max_wait` is the longest wait of
    one `mcp_task_get` call. `tools` installs `mcp_task_get`, `mcp_task_update` and
    `mcp_task_cancel` for clients without native Tasks.
    """

    def __init__(
        self,
        *,
        store: SessionStore | None = None,
        retention: float = 3600,
        poll_interval: float = 5,
        max_wait: float = 120,
        tools: bool = True,
        observer: TaskObserver | None = None,
    ) -> None:
        # The native methods need the per-request declaration of 2026-07-28.
        super().__init__(TASKS_EXTENSION)
        self.store = store
        self.observer = observer
        self.retention = positive("retention", retention)
        self.poll_interval = positive("poll_interval", poll_interval)
        self.max_wait = positive("max_wait", max_wait)
        self.method("tasks/get", get_task)
        self.method("tasks/update", update_task)
        self.method("tasks/cancel", cancel_task)
        self.notification(TASK_NOTIFICATION, topic="taskId", listen="taskIds", accept=accept_tasks)
        if tools:
            self.tool(mcp_task_get, annotations=Hint.READ_ONLY, icons=[Icons.HOURGLASS_HALF])
            self.tool(mcp_task_update, icons=[Icons.COMMENTS])
            self.tool(mcp_task_cancel, icons=[Icons.XMARK])

    def attach(self, registry: Any) -> None:
        async def announce(record: TaskRecord) -> None:
            # The writer can be outside the request that created the task.
            token = namespace.set(record.namespace)
            try:
                await registry.broadcast(TASK_NOTIFICATION, record.state())
            finally:
                namespace.reset(token)

        registry.task_records = TaskRecords(
            self.store if self.store is not None else registry.session_store,
            retention=self.retention,
            poll_interval=self.poll_interval,
            max_wait=self.max_wait,
            announce=announce,
            observer=self.observer,
        )


__all__ = ["TASKS_EXTENSION", "TASK_NOTIFICATION", "TaskContext", "TaskObserver", "Tasks"]
