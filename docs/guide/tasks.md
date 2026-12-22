# Tasks

A tool that needs a long time can return a task. The call ends at once with a
handle, the work continues, and the client reads the result later. This is the
[Tasks extension](https://modelcontextprotocol.io/extensions/tasks/overview)
of `2026-07-28`. This package gives the same tool to clients of the older
revisions through ordinary tools.

## Return a task from a tool

Install the extension first. Then declare `TaskHandle[...]` as the return
annotation of the tool, and return the handle that the exchange gives you. The
type argument names the result that the task gives when it is complete.

<!-- name: test_tasks -->
```python
import asyncio

from pydantic import BaseModel

from aiohttp_tiny_mcp import Exchange, Registry, TaskHandle
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks

registry = Registry("reports", "1.0")
registry.extension(Tasks())


class Period(BaseModel):
    year: int


class Report(BaseModel):
    year: int
    pages: int


async def render(year: int) -> Report:
    """The long work. It runs after the call returned."""
    await asyncio.sleep(0.05)
    return Report(year=year, pages=12)


@registry.tool
async def build_report(args: Period, ex: Exchange) -> TaskHandle[Report]:
    """Build the annual report. This takes some minutes."""
    return await ex.create_task(render(args.year))
```

`ex.create_task(coroutine)` creates the task, runs the coroutine in this
process, and stores what the coroutine returns as the result of the tool. The
value follows the same rules as the return value of a tool: a model, a string,
or a `CallToolResult`. An exception in the coroutine completes the task with a
tool error, as for a tool that raises.

The dependencies of the call are released when the handler returns. The
coroutine must open its own connections.

A tool with this annotation always returns a task. A tool without it cannot
create one.

## Give the result at once or a task

A tool can decide in each call. Declare `TaskMaybe[...]` as the return
annotation; it is the same as `Report | TaskHandle[Report]`. Return the
result when it is ready, or a handle when the work must continue.

<!-- name: test_tasks -->
```python
from aiohttp_tiny_mcp import TaskMaybe


@registry.tool
async def quick_report(args: Period, ex: Exchange) -> TaskMaybe[Report]:
    """Give the report of the current year at once. Build other years as a task."""
    if args.year == 2026 or not ex.can_create_task:
        return Report(year=args.year, pages=1)
    return await ex.create_task(render(args.year))
```

Each client gets the form that it can use:

| Client | Output schema | Answer |
| --- | --- | --- |
| Declares the Tasks extension | The result | The result, or a task with `resultType: "task"` |
| Reads tasks with `mcp_task_get` | The result or the handle | The result, or the handle with a text that tells the model to call `mcp_task_get` |
| Cannot read a task | The result | The result |

The second client also gets a sentence at the end of the description of the
tool. It tells the model that the answer can be a handle, and how to read it.
A revision older than `2026-07-28` gets no output schema there, because it
cannot carry the union.

`ex.can_create_task` is False for a client that cannot read a task. A task
for that client fails the call. A task that the call created is cancelled
when the tool gives its result at once.

## Do the work in a different process

`ex.create_task_handle()` creates the task and nothing more. Send the task id
to your worker, and store the result when the worker replies. The reply can
arrive at any server process, because the task record is in the shared store.

<!-- name: test_tasks -->
```python
queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()


@registry.tool
async def build_archive(args: Period, ex: Exchange) -> TaskHandle[Report]:
    """Build the archive of one year in the worker pool."""
    handle = await ex.create_task_handle()
    await queue.put((handle.task_id, args.year))
    return handle


async def on_worker_reply(task_id: str, report: Report) -> None:
    """Call this from the code that receives the replies of the workers."""
    await registry.tasks.set_result(task_id, report)
```

`registry.tasks` has these operations for trusted code:

| Operation | Effect |
| --- | --- |
| `set_result(task_id, result)` | Completes the task with the result of the tool. A `CallToolResult` with `is_error` set is also a result. |
| `set_error(task_id, message)` | Fails the task with a JSON-RPC error. Use it when the work gave no tool result. |
| `set_status(task_id, message)` | Sets the status message of a task that is in progress. |
| `set_cancelled(task_id)` | Cancels the task. |

Each operation returns `False` when the task does not exist or is already
final. The first final state of a task is permanent: a late result does not
replace a cancellation, and a late cancellation does not replace a result.

## Poll external work with the current request

Use `Tasks(observer=observer)` when the external service needs the caller's
current credentials. Implement the two asynchronous methods of `TaskObserver`.
The server checks ownership and namespace before calling either method.

- `observe(ex, record)` polls once and returns a `TaskRecord`. The server calls
  it for each read by native Tasks, task tools and Code Mode jobs. It also
  receives final records, so it can expand a stored reference for this request.
- `cancel(ex, record)` applies the cancellation policy and returns the winning
  record. Use `await ex.registry.tasks.cancel(record.id, record.owner)` to
  cancel the stored task without invoking the observer again.

Use the exchange only during the callback. Bound each external call separately.
The wait limit controls polling between calls.

## Use one client on all revisions

Pass the reply from `call_tool` to `client.task()`. An immediate result gives
`None`. For a task, the client uses the interface that the server selected.
You can use the same code with `Client` and `StdioClient`.

<!-- name: async test_tasks; fixtures: serve -->
```python
from aiohttp_tiny_mcp import Client, TaskStatus

url = await serve(registry)
async with Client(url, extensions={TASKS_EXTENSION: {}}) as client:
    await client.initialize()
    reply = await client.call_tool("build_report", {"year": 2026})
    task = client.task(reply)
    assert task is not None
    state = await task.get()
    while state.status == TaskStatus.WORKING:
        await asyncio.sleep(0.1)
        state = await task.get()
    assert state.status == TaskStatus.COMPLETED
    assert state.result.structured_content == {"year": 2026, "pages": 12}
```

`task.id` is the MCP task id. Each `task.get()` reads one `TaskState`.
Use `state.input_requests` for questions, `state.result` for a completed
task and `state.error` for a failed task. To stop the work, use
`await task.cancel()`. The raw methods and task tools remain available.

## What a client with native Tasks gets

A client declares the extension in its capabilities on `2026-07-28`. The
bundled `Client` does this with `extensions=`. The call then returns the task
as it arrived, and `tasks/get` returns the state. A complete task carries the
result of the tool.

<!-- name: async test_tasks; fixtures: serve -->
```python
from aiohttp_tiny_mcp import Client
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

url = await serve(registry)
modern = AdapterSet.default().by_version["2026-07-28"]
async with Client(url, modern, extensions={TASKS_EXTENSION: {}}) as client:
    created = await client.call_tool("build_report", {"year": 2026})
    assert created["resultType"] == "task"
    assert created["status"] == "working"

    state = await client.request_method("tasks/get", {"taskId": created["taskId"]})
    while state["status"] == "working":
        await asyncio.sleep(created["pollIntervalMs"] / 1000 / 100)
        state = await client.request_method("tasks/get", {"taskId": created["taskId"]})

assert state["status"] == "completed"
assert state["result"]["structuredContent"] == {"year": 2026, "pages": 12}
```

`tasks/cancel` asks the server to cancel the task. The reply is an empty
acknowledgement. A coroutine that `ex.create_task` started in the process that
gets the request stops. Work in a different process continues, and its late
result is dropped.

Over Streamable HTTP, `tasks/get`, `tasks/update` and `tasks/cancel` must carry the task id in
the `Mcp-Name` header. The bundled `Client` sets it. A request without the
header, or with a different value, gets HTTP 400.

A request for these methods from a client that did not declare
the extension gets error `-32021`. An unknown task id gets error `-32602`.

### Listen for the state of a task

A client does not have to poll. It sends the ids of its tasks below `taskIds`
in `subscriptions/listen`, and the server sends `notifications/tasks` after
each write to one of these tasks. The notification carries the state that
`tasks/get` returns at that moment. The bundled `Client` sends the ids with
`extra=`.

<!-- name: async test_tasks; fixtures: serve -->
```python
async with Client(url, modern, extensions={TASKS_EXTENSION: {}}) as client:
    created = await client.call_tool("build_archive", {"year": 2025})
    task_id = created["taskId"]

    stream = client.listen(extra={"taskIds": [task_id]})
    reading = asyncio.ensure_future(stream.__anext__())
    while not client.accepted:
        await asyncio.sleep(0.01)
    assert client.accepted == {"taskIds": [task_id]}

    await on_worker_reply(task_id, Report(year=2025, pages=40))
    change = await reading
    await stream.aclose()

assert change["method"] == "notifications/tasks"
assert change["params"]["status"] == "completed"
assert change["params"]["result"]["structuredContent"] == {"year": 2025, "pages": 40}
```

The acknowledgement lists the tasks that the server accepted. It keeps only
the tasks that exist and that the caller owns. A request with `taskIds` from a
client that did not declare the extension gets error `-32021`.

The notification goes through the hub. Thus a listener gets the write of a
different server process. Clients of the older revisions do not get it: they
poll.

## Ask a question during a task

Pass an async function to `ex.create_task` to receive a task context.
The function keeps its local variables while the caller decides.

```{code-block} python
from aiohttp_tiny_mcp import elicit
from aiohttp_tiny_mcp.extensions.tasks import TaskContext

@registry.tool
async def review(args: Period, ex: Exchange) -> TaskHandle[str]:
    async def work(job: TaskContext) -> str:
        answer = await job.ask("publish", elicit(f"Publish the {args.year} report?"))
        return "Approved" if answer.accepted else "Skipped"

    return await ex.create_task(work)
```

The state changes to `input_required`. Both `tasks/get` and
`notifications/tasks` include `inputRequests`. Use the keys from that map
when you send the user's answers. To decline one question on any revision,
use the task from `client.task(reply)`.

```{code-block} python
state = await task.get()
if state.input_requests:
    key = next(iter(state.input_requests))
    await task.update({key: {"action": "decline"}})
```

For a direct call to the native method, use the state from `tasks/get`.

```{code-block} python
key = next(iter(state["inputRequests"]))
await client.request_method("tasks/update", {
    "taskId": state["taskId"],
    "inputResponses": {key: {"action": "decline"}},
})
```

The reply acknowledges the update. Read the task again for the result.
Parallel questions can have separate replies. The server ignores unknown
keys and keys that already have an answer.
Any node with access to the shared task store can receive the answer.
The original worker continues the task. The task retention period still applies.

## What other clients get

Clients of the older revisions, and clients of `2026-07-28` that do not
declare the extension, get the handle as an ordinary tool result. The text
tells the model how to continue. The client reads the id from
`_meta["dev.aiohttp-tiny-mcp/taskId"]`, even on revisions without
`structuredContent`.

- `mcp_task_get(task_id, wait=0)` returns the result of the tool when the task
  is complete. It returns early with `inputRequests` when a task needs input.
  Other states give a tool error. `wait` limits the wait in seconds.
  Set `state=True` to read the full state in all cases.
- `mcp_task_update(task_id, input_responses)` sends the answers.
- `mcp_task_cancel(task_id)` cancels the task.

<!-- name: async test_tasks; fixtures: serve -->
```python
url = await serve(registry)
older = AdapterSet.default().by_version["2025-11-25"]
async with Client(url, older) as client:
    await client.initialize()
    started = await client.call_tool("build_report", {"year": 2025})
    task_id = started.structured_content["taskId"]
    assert started.content[0].text == (
        f"Task {task_id} started. To get the result, call mcp_task_get with "
        f'task_id="{task_id}" and wait=30.'
    )

    early = await client.call_tool("mcp_task_get", {"task_id": task_id})
    assert early.is_error is True
    assert early.content[0].text == (
        f"Task {task_id} is still working. Call mcp_task_get again with wait=30."
    )

    done = await client.call_tool("mcp_task_get", {"task_id": task_id, "wait": 10})

assert done.is_error is False
assert done.structured_content == {"year": 2025, "pages": 12}
```

The output schema of a task tool depends on the client. A client with native
Tasks sees the schema of the final result. Other clients see the schema of the
handle, because the handle is what the call returns to them. For this reason,
`tools/list` on `2026-07-28` carries `ttlMs: 0` and `cacheScope: "private"`
when the extension is installed.

`2025-03-26` and `2024-11-05` have no structured content. There the task id is
in the text of the result only.

## Which form a request gets

| Request | Native task | `mcp_task_*` tools |
| --- | --- | --- |
| A revision with a handshake | no | yes |
| `2026-07-28`, the client declares the extension | yes | no |
| `2026-07-28`, no declaration | no | yes |
| `2026-07-28` with `?extensions=core` | no | yes |
| `2026-07-28` with `?extensions=native` | by declaration | no |

This is the rule for the tools of each extension; see
[Tools for a client without the methods](extension-compatibility.md#tools-for-a-client-without-the-methods).
A client that has no form, for example `?extensions=native` without a
declaration, does not see the task tools: they are absent from `tools/list`,
and a call gets the unknown-tool error.

## Settings

<!-- name: test_tasks_settings -->
```python
from aiohttp_tiny_mcp import MemorySessionStore, Registry
from aiohttp_tiny_mcp.extensions.tasks import Tasks

registry = Registry("reports", "1.0")
registry.extension(
    Tasks(
        store=MemorySessionStore(),
        retention=3600,
        poll_interval=5,
        max_wait=120,
        tools=True,
    )
)
```

Each time is a number of seconds.

| Setting | Meaning | Default |
| --- | --- | --- |
| `store` | The store of the task records. It has the same interface as the [session store](../deployment/stores.md). | the session store of the registry |
| `retention` | How long a record stays after its last write. The client gets it as `ttlMs`, counted from the creation of the task. | 3600 |
| `poll_interval` | The interval between two reads that the client gets as `pollIntervalMs`. | 5 |
| `max_wait` | The longest wait of one `mcp_task_get` call. | 120 |
| `tools` | Install `mcp_task_get`, `mcp_task_update` and `mcp_task_cancel`. Set `False` to use only native Tasks. | `True` |

Use a shared store before you run more than one worker process. A task whose
work is longer than `retention` without a write expires while it is in
progress; set a status message from the work, or increase `retention`.

## Who can read a task

The record keeps the identity of the caller that created the task. With
[authentication](auth.md), only the same caller can read or cancel the task,
and a different caller gets the same reply as for an unknown id. A server
without authentication has no caller identity: each client that knows the task
id can read the task. The id is random and long.

## Rules for a handler

**Use `job.ask` inside the task.** `ex.ask` and `ex.completion` fail after the
handler created a task. A question can start the handler again, and the second
run would create the task again.

**Return the handle.** When a call does not return the handle of a task that it
created, the task is cancelled. This applies to a handler that raises, and to a
handler that creates two tasks and returns one.

**The application sets its own limits.** The package does not limit the number
of tasks that run at the same time. Put a semaphore in the coroutine if you
need a limit.

## When the server stops

`Endpoint.setup`, `SseEndpoint.setup` and the stdio functions call
`registry.aclose()` when they stop. This cancels the coroutines that
`ex.create_task` started in the process, and their tasks become `cancelled`.
Call `await registry.aclose()` yourself when you mount the routes without
`setup`.

A process that ends without this step leaves its tasks in the `working` state
until the record expires.

## What is not included

- The experimental Tasks of `2025-11-25`. Clients of that revision use the tools.
