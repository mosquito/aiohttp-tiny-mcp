"""Store the state of tasks. A client carries only the task id.

Each record is in the store that the deployment supplies, thus each node can
serve a task that a different node created.
"""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol

from aiohttp_tiny_mcp.protocol.core import (
    Answer,
    AnswerAction,
    InputRequest,
    answer_of,
    failure_text,
)
from aiohttp_tiny_mcp.protocol.models import CallToolResult, TaskHandle, TaskStatus
from aiohttp_tiny_mcp.storage.namespaces import current
from aiohttp_tiny_mcp.storage.sessions import SessionStore

from .tasks import stop

if TYPE_CHECKING:
    from .exchange import Exchange

log = logging.getLogger(__name__)

PREFIX = "task/"

#: The JSON-RPC code of a task that failed without a more specific code.
INTERNAL_ERROR = -32603

#: Writes that lose the version check before the write gives up.
WRITE_ATTEMPTS = 16

#: The longest time between two reads of the store while a caller waits.
WAIT_STEP = 1.0


class TaskNotFound(Exception):
    """No task has this id, the task expired, or the caller does not own it."""

    def __init__(self, task_id: str) -> None:
        super().__init__(task_id)
        self.task_id = task_id

    def __mcp_repr__(self) -> str:
        return f"Task {self.task_id} was not found. It does not exist or it expired."


def timestamp(seconds: float) -> str:
    """Give an ISO 8601 time in UTC."""
    moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """One stored task."""

    id: str
    status: TaskStatus
    message: str | None
    created: float
    updated: float
    #: Seconds that the record stays in the store after its last write.
    retention: float
    poll_interval: float
    owner: str | None
    namespace: str | None
    result: Mapping[str, Any] | None = None
    error: Mapping[str, Any] | None = None
    requests: dict[str, InputRequest] = field(default_factory=dict)
    responses: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    tool: str | None = None

    @property
    def ttl_ms(self) -> int:
        """The time from creation to the end of the retention, in milliseconds."""
        return int((self.updated - self.created + self.retention) * 1000)

    def handle(self) -> TaskHandle[Any]:
        return TaskHandle(
            task_id=self.id,
            status=self.status,
            status_message=self.message,
            created_at=timestamp(self.created),
            last_updated_at=timestamp(self.updated),
            ttl_ms=self.ttl_ms,
            poll_interval_ms=int(self.poll_interval * 1000),
        )

    def state(self) -> dict[str, Any]:
        """Give the state of the task for a client, with its result or its error."""
        state: dict[str, Any] = self.handle().wire()
        if self.status is TaskStatus.COMPLETED:
            state["result"] = dict(self.result or {})
        elif self.status is TaskStatus.FAILED:
            state["error"] = dict(self.error or {})
        elif self.status is TaskStatus.INPUT_REQUIRED:
            state["inputRequests"] = self.requests
        return state

    def data(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "message": self.message,
            "created": self.created,
            "updated": self.updated,
            "owner": self.owner,
            "namespace": self.namespace,
            "tool": self.tool,
            "result": self.result,
            "error": self.error,
            "requests": self.requests,
            "responses": self.responses,
        }


def positive(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{name} must be a number of seconds")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive number of seconds")
    return value


class TaskObserver(Protocol):
    """Resolve external work after the store checks the caller and namespace."""

    async def observe(self, ex: Exchange, record: TaskRecord) -> TaskRecord:
        """Poll once or expand a stored result for this request."""
        ...

    async def cancel(self, ex: Exchange, record: TaskRecord) -> TaskRecord:
        """Apply cancellation and return the winning state."""
        ...


class TaskRecords:
    """Create, read and finish tasks in a shared store.

    A task stays in the store for `retention` seconds after its last write.
    The first final state of a task is permanent: a later result or a later
    cancellation does not replace it.
    """

    def __init__(
        self,
        store: SessionStore,
        *,
        retention: float = 3600,
        poll_interval: float = 5,
        max_wait: float = 120,
        clock: Callable[[], float] = time.time,
        observer: TaskObserver | None = None,
        announce: Callable[[TaskRecord], Awaitable[None]] | None = None,
    ) -> None:
        self.store = store
        #: Gets the new record after each write to a task.
        self.announce = announce
        self.observer = observer
        self.retention = positive("retention", retention)
        self.poll_interval = positive("poll_interval", poll_interval)
        self.max_wait = positive("max_wait", max_wait)
        self.clock = clock
        #: Set at each write in this process. Each write installs a new event.
        self.changed = asyncio.Event()
        #: The coroutines that this process runs, by task id.
        self.jobs: dict[str, asyncio.Task[None]] = {}

    def key(self, task_id: str) -> str:
        return PREFIX + task_id

    @property
    def ttl_seconds(self) -> int:
        return max(1, math.ceil(self.retention))

    def record(self, task_id: str, data: Mapping[str, Any]) -> TaskRecord:
        return TaskRecord(
            id=task_id,
            status=TaskStatus(data["status"]),
            message=data.get("message"),
            created=data["created"],
            updated=data["updated"],
            retention=self.retention,
            poll_interval=self.poll_interval,
            owner=data.get("owner"),
            namespace=data.get("namespace"),
            tool=data.get("tool"),
            result=data.get("result"),
            error=data.get("error"),
            requests=data.get("requests", {}),
            responses=data.get("responses", {}),
        )

    async def open(self, owner: str | None = None, *, tool: str | None = None) -> TaskRecord:
        """Create a task in the `working` state for this owner.

        The record is readable when this returns. Without an owner, each caller
        that knows the id can read the task.
        """
        task_id = secrets.token_urlsafe(24)
        now = self.clock()
        record = TaskRecord(
            id=task_id,
            status=TaskStatus.WORKING,
            message=None,
            created=now,
            updated=now,
            retention=self.retention,
            poll_interval=self.poll_interval,
            owner=owner,
            namespace=current(),
            tool=tool,
        )
        created = await self.store.create(
            self.key(task_id), record.data(), ttl_seconds=self.ttl_seconds
        )
        if not created:
            raise RuntimeError("the store refused a fresh task id")
        return record

    async def find(self, task_id: str) -> TaskRecord | None:
        """Read a task without an access check. Use this only in trusted code."""
        stored = await self.store.get(self.key(task_id))
        if stored is None:
            return None
        return self.record(task_id, stored.data)

    async def read(self, task_id: str, owner: str | None = None) -> TaskRecord:
        """Read a task for a caller. Raise `TaskNotFound` when the caller has no access."""
        record = await self.find(task_id)
        if (
            record is None
            or record.namespace != current()
            or (record.owner is not None and record.owner != owner)
        ):
            raise TaskNotFound(task_id)
        return record

    async def change(
        self,
        task_id: str,
        *,
        question: tuple[str, InputRequest] | None = None,
        replies: Mapping[str, Mapping[str, Any]] | None = None,
        **fields: Any,
    ) -> TaskRecord | None:
        """Write new fields to a task that is not final.

        Return the new record. Return None when the task does not exist or is
        already final.
        """
        for _ in range(WRITE_ATTEMPTS):
            stored = await self.store.get(self.key(task_id))
            if stored is None:
                return None
            record = self.record(task_id, stored.data)
            if record.status.is_final():
                return None
            data = {**record.data(), **fields, "updated": self.clock()}
            if question is not None:
                key, request = question
                data["requests"] = {**record.requests, key: request}
                data["status"] = TaskStatus.INPUT_REQUIRED
            elif replies is not None:
                answers = {k: v for k, v in replies.items() if k in record.requests}
                if not answers:
                    return record
                for reply in answers.values():
                    AnswerAction(reply.get("action"))
                    if not isinstance(reply.get("content", {}), Mapping):
                        raise ValueError("Invalid task answer content.")
                data["requests"] = {k: v for k, v in record.requests.items() if k not in answers}
                data["responses"] = {**record.responses, **answers}
                if not data["requests"]:
                    data["status"] = TaskStatus.WORKING
            elif TaskStatus(data["status"]).is_final():
                data.update(requests={}, responses={})
            data["status"] = TaskStatus(data["status"]).value
            saved = await self.store.save(
                self.key(task_id),
                data,
                expected_version=stored.version,
                ttl_seconds=self.ttl_seconds,
            )
            if saved:
                changed, self.changed = self.changed, asyncio.Event()
                changed.set()
                written = self.record(task_id, data)
                await self.announced(written)
                return written
        raise RuntimeError(f"task {task_id} changed too frequently to write")

    async def announced(self, record: TaskRecord) -> None:
        """Tell the listeners about a write. A failure does not undo the write."""
        if self.announce is None:
            return
        try:
            await self.announce(record)
        except Exception:  # noqa: BLE001 -- the record is stored, and a client can poll
            log.exception("task %s: the notification was not sent", record.id)

    async def set_status(self, task_id: str, message: str | None) -> bool:
        """Set the status message of a task that is in progress."""
        return await self.change(task_id, message=message) is not None

    async def set_result(self, task_id: str, result: Any) -> bool:
        """Complete a task with the result of the tool.

        `result` is a `CallToolResult` or a value that a tool can return.
        Return False when the task does not exist or is already final; the
        result is then dropped.
        """
        wire = CallToolResult.of(result).wire()
        return await self.change(task_id, status=TaskStatus.COMPLETED, result=wire) is not None

    async def set_error(
        self,
        task_id: str,
        message: str,
        *,
        code: int = INTERNAL_ERROR,
        data: Any = None,
    ) -> bool:
        """Fail a task with a JSON-RPC error.

        Use this only when the work did not give a tool result. A tool result
        with `is_error` set goes to `set_result`.
        """
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return (
            await self.change(task_id, status=TaskStatus.FAILED, message=message, error=error)
            is not None
        )

    async def set_cancelled(self, task_id: str, message: str | None = None) -> bool:
        """Cancel a task. Return False when the task does not exist or is already final."""
        return await self.change(task_id, status=TaskStatus.CANCELLED, message=message) is not None

    async def update(
        self, task_id: str, owner: str | None, replies: Mapping[str, Mapping[str, Any]]
    ) -> None:
        """Accept each reply once, including replies from another worker."""
        await self.read(task_id, owner)
        await self.change(task_id, replies=replies)

    async def read_for(
        self, task_id: str, owner: str | None, exchange: Exchange | None
    ) -> TaskRecord:
        record = await self.read(task_id, owner)
        if (
            exchange is not None
            and exchange.task_tools is not None
            and record.tool not in exchange.task_tools
        ):
            raise TaskNotFound(task_id)
        return record

    async def wait(
        self,
        task_id: str,
        owner: str | None = None,
        seconds: float = 0,
        *,
        exchange: Exchange | None = None,
        answer_key: str | None = None,
    ) -> TaskRecord:
        """Read a task, and wait up to `seconds` while it is not final.

        The wait is not longer than `max_wait`. A write in this process ends
        the wait at once. A write in a different process is seen at the next
        read of the store.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(max(seconds, 0), self.max_wait)
        while True:
            changed = self.changed
            record = await self.read_for(task_id, owner, exchange)
            if exchange is not None and self.observer is not None:
                record = await self.observer.observe(exchange, record)
                changed = self.changed
            left = deadline - loop.time()
            ready = (
                answer_key in record.responses if answer_key is not None else bool(record.requests)
            )
            if ready or record.status.is_final() or left <= 0:
                return record
            try:
                await asyncio.wait_for(changed.wait(), min(left, WAIT_STEP))
            except asyncio.TimeoutError:
                pass

    def launch(self, task_id: str, work: Coroutine[Any, Any, Any]) -> None:
        """Run `work` in this process and store its outcome in the task."""
        job = asyncio.create_task(self.run(task_id, work))
        self.jobs[task_id] = job

        def forget(done: asyncio.Task[None]) -> None:
            self.jobs.pop(task_id, None)
            # A job that is cancelled before its first step never starts the work.
            work.close()

        job.add_done_callback(forget)

    async def run(self, task_id: str, work: Coroutine[Any, Any, Any]) -> None:
        """Wait for `work`, then complete the task.

        A value completes the task as the result of the tool. An exception
        completes it as a tool error, as for a tool that raises. A
        cancellation cancels the task.
        """
        try:
            result = await work
        except asyncio.CancelledError:
            await self.set_cancelled(task_id)
            raise
        except Exception as error:  # noqa: BLE001 -- a fault of the work is a tool error
            log.exception("task %s failed", task_id)
            await self.set_result(task_id, CallToolResult.failure(failure_text(error)))
        else:
            await self.set_result(task_id, result)

    async def drop(self, task_id: str, message: str | None = None) -> bool:
        """Cancel a task without an access check, and stop its coroutine in this process.

        Return False when the task does not exist or is already final.
        """
        cancelled = await self.set_cancelled(task_id, message)
        job = self.jobs.get(task_id)
        if job is not None:
            job.cancel()
        return cancelled

    async def cancel(
        self, task_id: str, owner: str | None = None, *, exchange: Exchange | None = None
    ) -> TaskRecord:
        """Cancel a task for a caller. Raise `TaskNotFound` when the caller has no access.

        A coroutine in this process stops. Work in a different process
        continues, and its late result is dropped.
        """
        record = await self.read_for(task_id, owner, exchange)
        if exchange is not None and self.observer is not None:
            return await self.observer.cancel(exchange, record)
        await self.drop(task_id)
        return await self.read(task_id, owner)

    async def aclose(self) -> None:
        """Cancel the coroutines that this process runs and wait for them."""
        jobs = list(self.jobs.values())
        if jobs:
            await stop(*jobs)


@dataclass(frozen=True, slots=True)
class TaskContext:
    """Ask the caller for input while task work continues in this process."""

    records: TaskRecords
    task_id: str
    owner: str | None

    async def ask(self, key: str, request: InputRequest) -> Answer:
        """Wait for one reply. A later question can use the same local key."""
        token = f"{key}:{secrets.token_urlsafe(16)}"
        if await self.records.change(self.task_id, question=(token, request)) is None:
            raise asyncio.CancelledError
        while True:
            record = await self.records.wait(
                self.task_id, self.owner, self.records.max_wait, answer_key=token
            )
            if record.status.is_final():
                raise asyncio.CancelledError
            if token in record.responses:
                return answer_of(record.responses[token])
