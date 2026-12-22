# Code Mode

Code Mode lets a model send a short Python program to an MCP server.
The server runs the program in a sandbox and returns its last expression.

A large server can [show the model one tool](#show-only-one-tool),
`code_mode`. The model can search for the few operations it needs.
This keeps hundreds of tool descriptions out of the model's context.

Suppose you ask **"Which warehouses are warmer than 30 °C?"** The server
has a tool that reads one sensor at a time. The program can read all the
sensors in parallel, check the temperatures and return only the names
of the warm warehouses. The individual readings stay on the server.

For one operation whose full result you need, a direct call is simpler.
If you operate the server, see [Setup](#enable-code-mode-on-a-server)
and [Multiple nodes](#run-code-mode-on-multiple-nodes).

## Run a program

If your server already offers `code_mode`, select it in the
[Console](console.md). Paste a program into the `code` field. In a Python
client, pass the same text to `await client.call_tool("code_mode", {"code": program})`.

**Find the operation.** Run this program to search for tools and other
entries that mention temperature.

```{code-block} python
import sandbox

sandbox.search("temperature")
```

On the [example server](#try-the-warehouse-example) below, the result
includes `await tools.read(sensor: str)`. Use
`sandbox.describe("tools.read")` to check the arguments and result fields
before you write the next program.

**Read and filter the data.** Send this program in a new `code_mode` call.

```{code-block} python
import asyncio
import tools

sites = ["north", "south", "west"]
rows = await asyncio.gather(*[tools.read(sensor=site) for site in sites])
{"above_limit": [row["site"] for row in rows if row["celsius"] > 30]}
```

The client gets one result for three reads in one MCP request.

```json
{"above_limit": ["south"]}
```

Each new program starts with a fresh sandbox. Import the modules you need
in each program. The **last expression** supplies the JSON result. Use
string keys for objects. The server discards `print` output. On older
protocol revisions, read the JSON text from `result.content[0].text`.

To stop early, use `return` at the top level of the program. Its value
becomes the result, and the server does not run the remaining statements.

```{code-block} python
import tools

for site in ("north", "south", "west"):
    row = await tools.read(sensor=site)
    if row["celsius"] > 30:
        return {"first_above_limit": site}
{"first_above_limit": None}
```

## Find operations

Run `import sandbox` and use the smallest query that gives you the
information you need.

| To find | Call |
| --- | --- |
| Instructions and examples for this server | `sandbox.guide()` |
| Entries that match a word | `sandbox.search("temperature")` |
| A signature and description | `sandbox.describe("tools.read")` |
| Names in one group | `sandbox.tools()`, `sandbox.resources()` or `sandbox.prompts()` |
| Available Python and application modules | `sandbox.modules()` |
| Functions in a standard module | `sandbox.describe("statistics")` |
| Modules that provide a function | `sandbox.search("median")` |
| The configured limits | `sandbox.budget()` |

`describe` also accepts a resource URI or a module name. It returns `None`
if the entry is unavailable. A tool signature shows enum choices as
`Literal` values. If a tool
declares an output schema, `returns` shows the fields at each level.
It defines shared and recursive types once per result. The `type` lines
describe the data. Do not copy them into the program. Both sections in
this example contain tasks with an `id` and a `title`.

```text
{ready: Section, claimed: Section}
type Section = {count: int, items: list[{id: int, title: str}]}
```

The catalogue keeps full descriptions. The configured byte limits apply to
the complete result of a sandbox call.

Clients with access to native resources can read `code-mode://guide` as
Markdown. The JSON catalogues are `code-mode://tools`, `code-mode://resources`,
`code-mode://prompts` and `code-mode://modules`. They show entries for the
current caller. The `sandbox` functions also work when the client sees
only `code_mode`.

## Analyze results in the sandbox

Use `statistics` for means and medians, `collections.Counter` for counts,
and `math` for calculations. Use `csv`, `json` or `re` to extract values from
text. The sandbox supports part of the standard library. Check a module
with `sandbox.describe(name)` before you use it.

For example, use the warehouse readings to calculate the median temperature.

```{code-block} python
import asyncio
import statistics
import tools

sites = ["north", "south", "west"]
rows = await asyncio.gather(*[tools.read(sensor=site) for site in sites])
{"median_celsius": statistics.median([row["celsius"] for row in rows])}
```

**Use `uri` for URLs.** MCP gives each resource an address that is a URI, so
a program must read and build addresses to use resources. Code Mode has the
`uri` module for this work. The interface of `URL` is close to `yarl.URL`.
`URL(text)` splits an absolute URL into `scheme`, `user`, `password`, `host`,
`port`, `path`, `query` and `fragment`, and `URL.build(scheme=..., host=...)`
makes one from parts. These fields are decoded. `raw_path`,
`raw_query_string` and the other `raw_` fields are percent-encoded.
`url.query[name]` gives the first value of a name and
`url.query.getall(name)` gives all its values. `str(url)` writes the address.
A `URL` is immutable: `url / name`, `url % params` and the methods
`with_scheme`, `with_user`, `with_password`, `with_host`, `with_port`,
`with_path`, `with_query`, `update_query`, `extend_query`,
`without_query_params`, `with_fragment`, `with_name`, `with_suffix` and
`joinpath` return a new one. A `URL` in the final result appears as its
address.

```{code-block} python
from uri import URL

url = URL("https://user:p%40ss@api.example.com/v1?tag=a&tag=b")
{
    "password": url.password,
    "tags": url.query.getall("tag"),
    "next": (url / "items") % {"page": 2},
}
```

```json
{
  "password": "p@ss",
  "tags": ["a", "b"],
  "next": "https://user:p%40ss@api.example.com/v1/items?page=2"
}
```

`uri` differs from yarl in some places. `port` is `None` unless the URL has a
port, an empty path stays empty, and a name without a value has the value
`None`. A space in a query is `%20`. `uri` does not convert international
host names. A property that yarl calculates on access is a field or a method
here, and `url.parent` and `len(url.query)` do not exist. Text that is not an
absolute URL raises `ValueError`.

## Call tools, resources and prompts

Use `await` at the top level of the program. Pass tool arguments by name.

- **Tools.** Import `tools` and call `await tools.read(sensor="north")`.
  For a name that Python cannot use as an attribute, or a reserved name,
  use `await tools.call("find-item", key="a")`.
- **Resources.** Import `resources` and call
  `await resources.read("data://item/a")`. Supply the complete URI.
  Read the `contents` field of the result.
- **Prompts.** Import `prompts` and call
  `await prompts.get("summary", topic="a")`. Read the `messages` field.

A tool returns structured data if available. Otherwise, a single text
block gives a string, a single binary block gives an object, and multiple
blocks give a list of typed objects.

Use `asyncio.gather` for independent calls. If the second call needs the
result of the first, await the first call before you start the second.
Creating a coroutine alone does not run the operation. The sandbox does
not support the `return_exceptions` argument of `gather`.

`gather` stops at the first error. If one failed call must not stop the
others, make a task for each call and wait for all of them with
`asyncio.wait`. Then read `task.exception()` and `task.result()`:

```{code-block} python
import asyncio, tools

tasks = [asyncio.create_task(tools.read(sensor=name)) for name in ("north", "south", "west")]
await asyncio.wait(tasks)
{
    "values": [task.result() for task in tasks if task.exception() is None],
    "errors": [str(task.exception()) for task in tasks if task.exception() is not None],
}
```

```json
{"values": [5, 5], "errors": ["RuntimeError: Unknown sensor."]}
```

Catch `ToolError` around a failed operation. This name is an alias for
`RuntimeError`. The message includes all text blocks in order, one per line.
An unhandled error gives an MCP tool error. If the error text exceeds
`max_result_bytes` for a call or `max_output_bytes` for the program, the
caller gets an explicit size error.

To send updates during a call, import `sandbox` and use `await sandbox.progress(1, 2, "Ready")`
or `await sandbox.log("info", "Ready")`.

## Read one page at a time

**Prefer paged tools for large results.** Process one page at a time
to save memory. For example, you can add up 100,000 order amounts in
20 pages of 5,000. The program can release each page after it adds
the amounts to the running total. With `fetch_all()`, it must keep
all 100,000 amounts in memory at once.

Look for `Cursor[int]` in the catalogue if each order amount is an integer.
The [server declares a paged tool](client.md#read-a-paged-tool) with
`Page[int]`. Each direct MCP call returns one page.

In the sandbox, `await tools.amounts(site="north")` creates a cursor.
The first `await cursor.next()` calls the tool. Each page costs one call.
Add the amounts and discard the page. Only the total has to fit in the
final result. Stop at `None` because an empty page can have a continuation.

```{code-block} python
import tools

cursor = await tools.amounts(site="north")
total = 0
while (page := await cursor.next()) is not None:
    total += sum(page)
total
```

A `for` loop reads the same pages, one page for each iteration. The loop
ends after the last page.

```{code-block} python
import tools

total = 0
for page in await tools.amounts(site="north"):
    total += sum(page)
total
```

Use `for item in cursor.items():` to read individual items. This loop skips
empty pages and reads a new page only when needed. A `break` keeps unread
items on the same cursor. A subsequent item loop, page loop, `next()`,
`take()` or `fetch_all()` reads those items first. The continuation token
points past the entire page, including any unread items.

The program stops while either loop reads a page, so a question from the tool
comes between pages and uses the same resume mechanism. Use the `for` loop
outside `asyncio.gather` and other concurrent calls: a question on a page
gives `ToolError` if other calls still run.

To stop early, return `cursor.next_cursor` after the last page you use.
When the token is present, pass it unchanged with the same filters to
a new program. The new program uses the current permissions. A question
on a page uses the usual [resume mechanism](#run-code-mode-on-multiple-nodes).

A cursor in the final result appears as text, with no call to the tool.
The text gives the tool name, its arguments, the token and whether the
cursor is done. `repr(cursor)` gives the same text in the program.

```text
Cursor(tool='amounts', arguments={'site': 'north'}, cursor='batch-B', done=False)
```

This example runs two programs. The second uses `fetch_all()` to collect
all remaining items in one list. Empty pages add no items. Each dictionary
or list stays intact as one item. After the last page, `fetch_all()`
returns `[]`. Use `next()` if you need page boundaries.

Use `fetch_all()` only if all remaining items fit in interpreter memory.
Returning the list also consumes the [output budget](#limits).

To read only the first items, use `await cursor.take(n)`. It reads pages until
it has `n` items and returns at most `n`. The other items of the last page stay
in the cursor, and the next loop, `next()`, `take()` or `fetch_all()` in the same
program returns them first. `cursor.next_cursor` points after the last page
that the cursor read, so a later program does not get these items.

<!-- name: async test_code_mode_pages; fixtures: monty -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Page, Registry
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.testing import connect


class Search(BaseModel):
    site: str
    cursor: str | None = None


registry = Registry("orders", "1", extensions=[CodeMode()])


@registry.tool
async def amounts(args: Search) -> Page[int]:
    if args.cursor is None:
        return Page(items=[10, 20], next_cursor="batch-B")
    if args.cursor == "batch-B":
        return Page(items=[], next_cursor="batch-C")
    return Page(items=[30])


async with connect(registry) as client:
    first = """
import tools
cursor = await tools.amounts(site="north")
[sum(await cursor.next()), cursor.next_cursor]
"""
    result = await client.call_tool("code_mode", {"code": first})
    subtotal, token = result.structured_content
    assert subtotal == 30 and token == "batch-B"

    rest = f"""
import tools
cursor = await tools.call("amounts", site="north", cursor={token!r})
await cursor.fetch_all()
"""
    result = await client.call_tool("code_mode", {"code": rest})
    assert result.structured_content == [30]
```

## Wait for MCP tasks

When `sandbox.modules()` includes `tasks`, check the tool's `returns` field.
A tool that always starts a task returns a `Job`. Its `job_result` field
describes the declared result of `await job.wait()`. A tool that declares
`TaskMaybe[T]` can return `T | Job`. Both paths give you the same result type.
For an explicit union such as `Preview | TaskHandle[Report]`, check
`immediate_result` for the preview and `job_result` for the report.

Register a conditional task with
`@registry.tool(job_when="wait=false", job_meta=Metadata)`.
Use a Pydantic model for `Metadata`. These options describe the condition
and the shape of the initial handle's `_meta`. The handler must implement
the condition and supply the metadata. Direct clients that support tasks
see these details in the tool description. In Code Mode, read `job_when`
and `job_meta` from `sandbox.describe`. Tool signatures show defaults
from the public input schema. An ellipsis indicates an unknown default.

Read `job.meta` for the initial metadata. It defaults to an empty dictionary,
including when you restore a job with `Job(id=job_id)`. Wait and cancellation
use the ID and the current request credentials.

```{code-block} python
import asyncio, tools
from tasks import Job

value = await tools.draft(name="summary")
summary = await value.wait() if isinstance(value, Job) else value
jobs = [await tools.build(name=name) for name in ("north", "south")]
rows = await asyncio.gather(*(job.wait() for job in jobs))
{"summary": summary, "rows": list(rows)}
```

The first wait for an id in a program counts as one call. Repeated waits
give the same result or `ToolError`. A wait occupies the worker and uses
the program timeout.

To continue in a later program, return `job.id` as the last expression.
This is the same `taskId` that MCP returns. Save the id before a long wait.

```{code-block} python
import tools

job = await tools.build(name="north")
job.id
```

In the next call, use the saved id to wait for the same task.

```{code-block} python
from tasks import Job

job = Job(id="paste-the-task-id-here")
await job.wait()
```

The constructor makes no server call. When you wait or cancel, the server
checks the task owner, namespace and current access to the original tool.

A job in the final result appears as the text `Job(id='...')`, at any
depth. `repr(job)` gives the same text in the program.
An expired task or a task without a recorded tool gives `ToolError`.

To cancel work that you no longer need, call `await job.cancel()`.
Each request counts as one call. A completed task keeps its result.
On another node, work can continue after cancellation. The server discards
its late result. Ending the program or reaching its timeout only stops
the wait.

Install the Tasks extension on the registry. Include the original tool
in the Code Mode tool filter. A job can read the result, send answers and
request cancellation even when the client has no task tools.
Code Mode also provides `mcp_task_get`, `mcp_task_update` and `mcp_task_cancel`
on all revisions unless you exclude them with the filter or use
`Tasks(tools=False)`. Middleware sees the job operations as `tasks/get`,
`tasks/update` and `tasks/cancel` on all revisions.
The module name `tasks` is reserved.

## User input

A tool, resource or prompt can [ask the user](asking.md#questions-inside-code-mode)
for a decision or a missing value. For example, a program can find the
warm warehouses and call a tool that asks before it sends an alert.
The handler uses `ex.ask` in the same way as for a direct call.

The client answers the question on the outer `code_mode` call. Supply
`on_ask` to the Python client to handle each question automatically.
If the client cannot answer, the handler can supply a default to `ex.ask`.
Without a default, the program can catch `ToolError`. A direct call is an
option only if the endpoint exposes the operation.

**The program resumes. The handler that asked can run again.** Code Mode
keeps the program variables and the results of completed calls. The
handler can use [explicit state](asking.md#carrying-state-between-the-calls)
to keep a value across attempts. Put writes after its final question.

With `asyncio.gather`, several handlers can use the same local question
key. The server gives each question a separate key. It waits for active
calls to finish or pause before it asks the client. The execution timer
runs while those calls work. It stops while the user decides. Only
pending calls resume. They keep their place in the result and do not
count again toward `max_calls`. MRTR returns all questions in a round.
Push sends them one at a time. See [how replies reach the program](#run-code-mode-on-multiple-nodes).

### Ask from the program

A program can ask the user for explicit agreement before a step. Import
`sandbox` and use `await sandbox.confirm(message)`. It returns `True` if the
user accepts, and `False` if the user declines or cancels.

```{code-block} python
import sandbox, tools

rows = await tools.warehouses()
warm = [row["site"] for row in rows if row["celsius"] > 8]
if await sandbox.confirm(f"Send an alert to {len(warm)} warehouses?"):
    for site in warm:
        await tools.alert(site=site)
warm
```

The question reaches the client in the same way as a question from a tool,
and the program resumes after the reply with its variables. Each question
counts toward `max_calls`. If the client cannot answer a question,
`sandbox.confirm` raises `ToolError`.

The model that writes the program decides to ask. A tool that must not run
without the agreement of the user asks with `ex.ask` in its handler.

## Enable Code Mode on a server

Install the `monty` extra on the **server** with Python 3.11 or later.
The base package also runs on Python 3.10 without Code Mode.

```console
$ pip install 'aiohttp-tiny-mcp[monty]'
```

[Monty](https://github.com/pydantic/monty) is the sandbox interpreter.
It supports a subset of Python and its standard library.

If you already have a server, add these lines before you start it.
Your existing handlers keep their signatures.

```{code-block} python
from aiohttp_tiny_mcp.monty import CodeMode

registry.extension(CodeMode())
```

For a new server, [try the warehouse example](#try-the-warehouse-example)
or follow the [Quickstart](../quickstart.md). Use `Endpoint.setup` or
`Endpoint.app` for automatic shutdown. If you install routes manually,
call `await registry.aclose()` at shutdown. HTTP clients must accept
`text/event-stream` for program calls.

### Show only one tool

By default, the client sees both native tools and `code_mode`. To show
only `code_mode`, keep the registry's resource interfaces enabled and
select all three options on the connection.

- **HTTP.** Connect to `/mcp?tools=code&resources=code&prompts=code`.
- **stdio.** Pass `tools="code", resources="code", prompts="code"` to
  `run_stdio` or `serve_stdio`.
- **Console.** Set `Console(code_mode=True)` on the server. Select the code
  options in **Authentication** or **Add agent**.

You can also select each interface separately. For example, `?tools=code`
hides native tools but leaves native resources and prompts available.
Use `?tools=native` to hide Code Mode. Repeat an option to combine forms,
as in `?resources=code&resources=native`. The code form requires an available
`code_mode` tool.

### Restrict access

Connection options control what the client sees. Use permissions and
filters to control what a program can call. By default, the program
can use all tools, resources and prompts that the caller can access. Set
`CodeMode(tools={"read"}, resources=set(), prompts=set())` to allow only
the example tool. Omit a filter to include all permitted entries in that
group. For a resource template, use its registered URI template in the
filter, such as `resources={"data://item/{name}"}`.

A client can ask for approval once for an entire program. If each write
needs approval, ask in the handler with `ex.ask` or exclude that tool
from Code Mode. See [Security](#security).

### Add an application function

Use an application function when a program needs a calculation that
the sandbox does not provide. Register the function before you install
the extension.

<!-- name: async test_code_mode_function; fixtures: monty -->
```python
from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.testing import connect

mode = CodeMode()


@mode.function(module="units")
def celsius(value: float) -> float:
    """Convert a temperature from Fahrenheit to Celsius."""
    return (value - 32) * 5 / 9


registry = Registry("sensors", "1", extensions=[mode])
async with connect(registry) as client:
    code = "import units\nawait units.celsius(68)"
    result = await client.call_tool("code_mode", {"code": code})
    assert result.structured_content == 20
```

You can also pass `CodeMode(modules={"units": {"celsius": celsius}})`.
Use `await` for synchronous and asynchronous functions. The host checks
annotated arguments and results. Expose only trusted functions.

To add instructions for this server, set
`GUIDE = CodeMode.GUIDE + extra_text` in a subclass of `CodeMode`. Both
`sandbox.guide()` and `code-mode://guide` show this text to all callers.

### Supply a worker pool

By default, Code Mode starts its own pool on the first call and closes it
when the registry closes. To share workers, start an `AsyncMonty` pool in
your application and pass `CodeMode(pool=pool)` to each registry on the
same event loop. The application closes the pool after all registries stop.

To let one registry start and close a pool that you configure, pass
`CodeMode(pool=AsyncMonty(max_processes=4), pool_owner=True)`. Do not
start that pool yourself. For a supplied pool, `pool_owner` defaults to
`False`.

Set `max_processes` on the pool or on `CodeMode`. You cannot set it on
`CodeMode` with `pool`. The program `timeout` still applies.

### Give a program a virtual file system

Override `run` to give the program files without exposing a host directory.
This example shares workers and gives each call a new in-memory file.

<!-- name: async test_code_mode_files; fixtures: monty -->
```python
from pydantic_monty import AsyncMonty, MemoryFile, OSAccess

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.testing import connect


class ReportMode(CodeMode):
    GUIDE = CodeMode.GUIDE + "\nRead temperatures from /data/temperatures.txt."

    async def run(self, ex, program_id, execute):
        fs = OSAccess(files=[MemoryFile("/data/temperatures.txt", "21 34 27")])
        return await execute(os=fs, cwd="/data")


program = """
from pathlib import Path
values = Path("temperatures.txt").read_text().split()
max(int(value) for value in values)
"""
async with AsyncMonty(max_processes=4) as pool:
    registry = Registry("reports", "1", extensions=[ReportMode(pool=pool)])
    async with connect(registry) as client:
        result = await client.call_tool("code_mode", {"code": program})
        assert result.structured_content == 34
```

Use `ex` to check the caller's access. Call `execute` once and return its
result. You can pass a Monty OS handler (`os`), a directory mount or list
of mounts (`mount`), and a working directory (`cwd`). To select a different
pool for this call, pass an open pool to `execute(pool=pool)`. Your application
owns these resources.

When a tool asks for input, `execute` raises `NeedInput`. Let it propagate.
Code Mode calls `run` again with the same `program_id` after the reply.
The snapshot keeps the working directory. Supply the same paths and mounts
on each call. If the program writes files, save them under `program_id`
where any node can read them. Your application must remove them after
completion or expiry. A client can leave a question unanswered.

## Run Code Mode on multiple nodes

A load balancer can send an answer to a different node. The protocol
determines **which node continues the program**. Both routes release
the interpreter worker while the user decides.

| Route | What node A keeps | What node B does with the reply |
| --- | --- | --- |
| Multi-round trip request (MRTR) | A saves a snapshot in the shared store and ends the request. | B loads the snapshot and continues the program on its own worker. |
| Push | A keeps the program in memory and the response stream open. | B sends the reply through the shared hub. A continues the program. |

Give each node its own `Registry` with the same handlers, filters, limits
and Monty version. Set `session_store=` and `hub=` on each registry.
Use the same namespace and [shared backends](../deployment/stores.md#choose-backends-for-the-deployment)
on all nodes. The defaults use process memory. For several processes on
one host, use one SQLite file. For several hosts, use Redis or PostgreSQL.

### Resume a saved program

On `2026-07-28`, MRTR returns all questions for the round in
`inputRequests`. The client receives an opaque `requestState` ID.
The snapshot stays on the server.

1. Call `code_mode` again with the same program, caller, scopes and
   protocol revision. Include the latest `requestState`.
2. Send an answer for each key from `inputRequests` in `inputResponses`.
   Use the keys exactly as the server sent them.
3. If the program asks again, use the new ID for the next round.

Send each reply once. If two nodes receive the same reply at the same
time, both can continue the program and repeat writes after the pause.

The two oldest revisions carry answers and state in
[tool arguments](../reference/revisions.md#asking-where-the-protocol-cannot).
The same snapshot limits apply.

### Answer on an open stream

On `2025-11-25` and `2025-06-18`, a client that declares elicitation
receives one question at a time. Send the JSON-RPC reply with the
question ID. Keep the original stream open for the result. If the stream
closes or node A stops, node B cannot take over that call.

### Timeouts and retries

| Condition | What the client or handler receives |
| --- | --- |
| The user does not answer a pushed question within `ask_timeout_seconds` (default 120 seconds). | `ex.ask` returns the `cancel` action. |
| The snapshot expires or the store no longer has it. | The client gets `invalid requestState`. The program cannot resume. |
| The engine or its exact version differs from the one that saved the snapshot. | The client gets `sandbox killed`. The server deletes the snapshot. |

Each stored snapshot expires after **60 seconds** or
`request_state_ttl_seconds`, whichever is shorter. Finish pending calls
before you upgrade Monty, even for a patch release. Check for earlier
writes before you start a new program.

The raw snapshot and its metadata can use up to
`2 * (memory_limit + max_code_bytes)` bytes. The server uses gzip level 5
for [snapshot storage](../deployment/stores.md#code-mode-snapshots) and
limits the size during decompression. [Try a reply on a second server](#try-a-reply-on-a-second-server)
to check how the program resumes.

## Examples

### Try the warehouse example

The following example starts a temporary HTTP server and calls it with
a Python client. Run both blocks in the same file. You do not need a model
or an API key.

<!-- name: test_code_mode; fixtures: monty -->
```python
import asyncio

from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Registry
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.testing import serving

registry = Registry("warehouses", "1", extensions=[CodeMode()])


class Sensor(BaseModel):
    sensor: str


class Reading(BaseModel):
    site: str
    celsius: int


@registry.tool
async def read(args: Sensor) -> Reading:
    """Read the temperature at a warehouse."""
    values = {"north": 24, "south": 32, "west": 28}
    return Reading(site=args.sensor, celsius=values[args.sensor])
```

The client selects the single-tool URL. It can still find `read` and call
it inside the program.

<!-- name: test_code_mode; fixtures: monty -->
```python
program = """
import asyncio
import tools

sites = ["north", "south", "west"]
rows = await asyncio.gather(*[tools.read(sensor=site) for site in sites])
{"above_limit": [row["site"] for row in rows if row["celsius"] > 30]}
"""


async def main():
    async with serving(registry) as url:
        async with Client(url + "?tools=code&resources=code&prompts=code") as client:
            await client.initialize()
            assert [tool.name for tool in await client.list_tools()] == ["code_mode"]

            search = 'import sandbox\nsandbox.search("temperature")'
            found = await client.call_tool("code_mode", {"code": search})
            assert any(item["name"] == "read" for item in found.structured_content)

            result = await client.call_tool("code_mode", {"code": program})
            print(result.structured_content)
            assert result.structured_content == {"above_limit": ["south"]}


asyncio.run(main())
```

### Try a reply on a second server

This example uses two HTTP servers on one machine. Install
`aiohttp-tiny-mcp[monty,sqlite]`. Each call opens a new connection to the
same SQLite file. The first server stops before the second starts.
The example sends a fixed reply so you can run it without a user interface.

<!-- name: test_code_mode_resume; fixtures: monty -->
```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel

from aiohttp_tiny_mcp import Exchange, Registry, elicit, elicit_accept
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore, SqliteStorage
from aiohttp_tiny_mcp.testing import over_http


class Alert(BaseModel):
    site: str


async def confirm(args: Alert, ex: Exchange):
    answer = await ex.ask("confirm", elicit(f"Send an alert for {args.site}?"))
    return "approved" if answer.accepted else "cancelled"


async def call(path, **reply):
    storage = SqliteStorage(path)
    try:
        registry = Registry(
            "warehouses",
            "1",
            extensions=[CodeMode()],
            session_store=SqliteSessionStore(storage),
            hub=SqliteHub(storage),
        )
        registry.tool(confirm)
        program = 'import tools\nsite = "south"\n[site, await tools.confirm(site=site)]'
        async with over_http(registry, adapter="2026-07-28") as client:
            return await client.call_tool("code_mode", {"code": program}, **reply)
    finally:
        await storage.close()


async def main():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "state.db"
        asked = await call(path)
        (key,) = asked["inputRequests"]
        result = await call(
            path,
            request_state=asked["requestState"],
            input_responses={key: elicit_accept({})},
        )
        assert result.structured_content == ["south", "approved"]


asyncio.run(main())
```

## Limits

Call `sandbox.budget()` to inspect configured limits. Set these options on `CodeMode`.

Each limit protects one resource. The tables say what each option limits
and what happens when a program reaches it.

The diagram shows two programs on one time line. The first program reads
two pages and asks the user. Each computation between host calls stays
under `turn_timeout`, host calls do not count toward it, and the user input
stops the `timeout` timer. The second program never calls the host, so
`turn_timeout` stops it after 0.5 s.

```{mermaid}
gantt
    title Time limits of two programs
    dateFormat x
    axisFormat %S.%L s
    section Reads pages
    Wait for a worker (timeout)              : 0, 200
    Compute, under turn_timeout              : active, 200, 400
    await tools.orders(), host call          : done, 400, 1200
    Compute page 1, under turn_timeout       : active, 1200, 1600
    await cursor.next(), host call           : done, 1600, 2300
    Compute page 2, under turn_timeout       : active, 2300, 2700
    await sandbox.confirm(), timer stopped   : crit, 2700, 4000
    Compute the result, under turn_timeout   : active, 4000, 4200
    section while True
    Wait for a worker (timeout)              : 0, 200
    Compute without host calls               : active, 200, 700
    Stopped by turn_timeout                  : milestone, crit, 700, 700
```

**Server resources.** These limits decide how many programs run at once and
how much memory they take.

| Option | Default | What it limits | When it is reached |
| --- | ---: | --- | --- |
| `max_processes` | 32 | Interpreter workers per registry and event loop in each server process. Each running program holds one worker. | A new program waits for a free worker within its `timeout`. |
| `user_concurrency` | 4 | Programs of one authenticated identity that run at the same time, in each server process. Keeps one caller from taking all workers. | Another program of that identity waits for a place within its `timeout`. |
| `memory_limit` | 64 MiB | Interpreter allocations of one program. With 32 workers, the interpreters use at most about 2.2 GiB. | The program stops with `MemoryError`. |

**Time.** These limits decide how long a program can hold a worker.

| Option | Default | What it limits | When it is reached |
| --- | ---: | --- | --- |
| `timeout` | 60 s | Elapsed time of the program: the wait for a worker, the computation and host calls. The timer stops for user input. | The program stops with "The program timed out." |
| `turn_timeout` | 0.5 s | Computation between two host calls. Stops a loop such as `while True: pass`. Host calls and user input do not count. | The program stops with an error that it cannot catch, for example "TimeoutError: turn time limit exceeded: 500.2ms > 500ms". |
| `time_source` | Automatic | The clock of the interpreter limits: `"cpu"` on Linux, `"wall"` on other systems. With `"cpu"`, a busy processor does not take time from a program. | Not a limit. |

**Calls.** These limits decide how much work a program can ask from the server.

| Option | Default | What it limits | When it is reached |
| --- | ---: | --- | --- |
| `max_calls` | 1024 | MCP operations, application functions and `sandbox` calls of one program, including page reads. Bounds the writes that one program can make. | The call raises `ToolError`, which the program can catch. |
| `concurrency` | 8 | Calls of one program that run at the same time. | Other calls wait until a call finishes. |
| `max_suspensions` | Automatic | Host calls, future resolutions and other interpreter events of one program. A safety net under `max_calls`. | The program stops with an error that it cannot catch. |

**Data size.** These limits bound the data that passes between the program,
the server and the client.

| Option | Default | What it limits | When it is reached |
| --- | ---: | --- | --- |
| `max_code_bytes` | 64 KiB | UTF-8 source of the program. | The server refuses the program before it starts. |
| `max_argument_bytes` | 256 KiB | JSON arguments of one call. | The call raises `ToolError`. |
| `max_result_bytes` | 1 MiB | JSON result of one call, for example one page. | The call raises `ToolError`. |
| `max_output_bytes` | 256 KiB | The final JSON value of the program. | The program returns an error instead of the value. |

The higher call limit also applies to tools that write data. Set a lower
`max_calls` if necessary. A node cannot resume a saved program if its
limits differ from the saved limits. Before you change the limits, let
pending requests finish or expire.

By default, `max_suspensions` is `max(1024, 4 * max_calls)`. For example,
`CodeMode(max_calls=10_000)` allows 40,000 suspensions. Set a positive
`max_suspensions` to override this value. A low limit can stop a program
before it reaches `max_calls`. Use `sandbox.budget()` to see the effective limits.

Loops over local data use time but do not count toward `max_calls`. Read
records in batches and process their fields in the program when possible.

`turn_timeout` stops a program that computes without a host call for too
long, for example `while True: pass`. Without it, such a program holds a
worker until `timeout`. Each tool call, page read or other host call starts
the count again. In 0.5 s, a program can run a double `for` loop over about
1,000 records of a page that compares two fields of each pair. A value larger
than `timeout` has the effect of `timeout`. The limit applies to each program,
so it is the same on one server process, on several processes and on several
hosts.

A loop that calls the host on each pass, such as
`while True: await asyncio.sleep(0)`, starts the `turn_timeout` count again
on each pass. Each host call counts toward `max_suspensions`, and tool and
`sandbox` calls also count toward `max_calls`. With the default limits, such
a loop stops after a few thousand passes. `asyncio.sleep` with a positive
duration raises `ValueError`. A loop over a slow tool, such as
`while True: await tools.slow()`, makes few calls and little computation, so
it holds its worker until `timeout` or `max_calls`. `user_concurrency` limits
the number of such programs that one identity can run at the same time.

`time_source` selects the clock that measures the work of the interpreter.
With `"cpu"`, a program gets its full `turn_timeout` of processor time even
when other programs keep all processors busy. Monty supports `"cpu"` only on
Linux, so the default is `"cpu"` on Linux and `"wall"` on other systems. Set
`"wall"` to measure elapsed time. The program `timeout` that includes host
calls and the worker queue always uses elapsed time. A supplied `pool` has its
own clock, so `time_source` cannot be set with it. Each server process makes
its own pool with this clock, so the setting is the same on one process, on
several processes and on several hosts with the same operating system.

`user_concurrency` limits the programs of one authenticated identity that
run at the same time, with any pool. Another program of that identity waits
for a place within its `timeout`, so programs of other callers can use the
other workers. A program that is saved while it waits for user input gives
its place back.
Anonymous requests have no reliable identity, so this limit does not apply
to them. The count is kept in each server process: with several processes
or hosts, an identity can run `user_concurrency` programs in each of them.
Code Mode cannot determine the pool size of a supplied pool for
`sandbox.budget()`.

Each program gets a fresh session. The interpreter uses the same time limit
as the program. Positive sleep durations are disabled. The recursion depth
limit is 128. A single operation can finish after the timer. When one
operation, such as a multiplication of very large integers, runs longer than
`turn_timeout` and one more second, Monty stops the worker. The agent then
gets "The Python worker could not complete the program.", and the server log
gets a warning with the Monty text. Process memory
can exceed the interpreter allocation limit. Host functions run outside that
limit. A synchronous function can continue in a thread after cancellation.

## Security

Code Mode gives a program no new permissions. Each operation uses the original
caller, authorization checks and middleware.

Monty runs the program in a separate worker process. By default, the program cannot
directly access host files, processes, environment variables or the
network. If a worker fails, Monty replaces it. The program cannot call
`code_mode` recursively. Use the resource and prompt modules to access
those operations inside a program. The transport helper tools are unavailable.

Review the effects of the operations you permit.

- A permitted tool or application function can change data. Use the filters to
  expose only the operations that a program needs.
- One `code_mode` call can run up to `max_calls` operations. The tool
  always has the destructive hint on
  revisions that support annotations.
- Application functions are trusted host code. They run outside the
  interpreter limits.
- Expose only the files that the caller can use. Set storage limits in
  your file system. A mount takes precedence over the OS handler. Keep
  mounts outside the paths for `tools.py` and `tasks.py` in the working directory.
- The server does not restart the program or undo its work. Completed writes
  persist after errors or timeouts. Check the result before you retry.
- Process memory can exceed `memory_limit`. Limit the server process with the
  operating system or a container when callers are not trusted.
