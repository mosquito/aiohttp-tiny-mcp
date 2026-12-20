# Code Mode

Use one `code_mode` call to combine operations and return a small JSON result.
The program runs in [Monty](https://github.com/pydantic/monty), a sandbox interpreter for Python code that a
model writes. Monty is not CPython. It implements a subset of Python and gives
the program no direct access to the host. Install it on Python 3.11 or later.

```console
$ pip install 'aiohttp-tiny-mcp[monty]'
```

Python 3.10 supports the base package without Code Mode. Import `CodeMode`
from `aiohttp_tiny_mcp.monty` only in applications that use it.

## Run a program

This server supplies a tool and an application function. The program gets two
readings in parallel and returns their mean. The client sends one string in
the `code` argument. In the [Console](console.md), select `code_mode` and
paste the program into the `code` text area. The Console keeps the indentation.

<!-- name: async test_code_mode; fixtures: monty -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.testing import connect


class Reading(BaseModel):
    sensor: str


mode = CodeMode(tools={"read"}, resources=set(), prompts=set())


@mode.function(module="units")
def celsius(value: float) -> float:
    """Convert a temperature from Fahrenheit to Celsius."""
    return (value - 32) * 5 / 9


registry = Registry("sensors", "1", extensions=[mode])


@registry.tool
async def read(args: Reading):
    return {"value": {"north": 32, "south": 68}[args.sensor]}


program = """
import asyncio
import statistics
import tools
import units

rows = await asyncio.gather(tools.read(sensor="north"), tools.read(sensor="south"))
values = [await units.celsius(row["value"]) for row in rows]
{"average": statistics.mean(values)}
"""

async with connect(registry) as client:
    result = await client.call_tool("code_mode", {"code": program})
    assert result.structured_content == {"average": 10}
```

You can also call `registry.extension(mode)` before you start the server.
Register application functions before you install the extension.
Use `CodeMode(modules={"units": {"celsius": celsius}})` to supply a mapping.
Use `await` for both synchronous and asynchronous application functions.
The host checks annotated arguments and results. Expose only trusted functions.

## Find operations

Import `sandbox` in the program. Call `sandbox.modules()`, `sandbox.tools()`,
`sandbox.resources()` or `sandbox.prompts()` to list names. Use
`sandbox.search("temperature")` to find entries. Use
`sandbox.describe("tools.read")` for a signature and description.
Enum arguments show the accepted values as `Literal` choices. If a tool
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

The `code-mode://tools` resource contains the same entries.
Monty implements a subset of Python. For example, check
`sandbox.describe("statistics")` before you select a function.

A client can also read `code-mode://guide`, `code-mode://modules`,
`code-mode://tools`, `code-mode://resources` and `code-mode://prompts`.
The guide is Markdown. If your client can only call tools, run
`import sandbox; sandbox.guide()` in `code_mode` to get the same guide.
The other resources contain JSON for the current caller.
To add instructions for your server, set `GUIDE = CodeMode.GUIDE + extra_text`
in a subclass of `CodeMode`. Both interfaces use this text. Keep it safe for
all callers.

| Import | Example | Result |
| --- | --- | --- |
| `tools` | `await tools.read(sensor="north")` | Structured JSON if available |
| `tools` | `await tools.call("find-item", key="a")` | Use the exact name for a reserved or invalid Python name |
| `resources` | `await resources.read("data://item/a")` | An object with `contents`, including URIs, text or blobs and MIME types |
| `prompts` | `await prompts.get("summary", topic="a")` | An object with `messages`, including roles and content |

Use `await` to run a tool call or pass it to `await asyncio.gather(...)`.
Creating the coroutine alone does not run the tool. Monty does not support
the `return_exceptions` argument of `gather`.

A tool with one text block returns a string. One binary block returns a typed
object. Multiple blocks return a list of typed objects. Catch `ToolError` to
handle a failed operation inside a program. `ToolError` is an alias for
`RuntimeError`. The message includes all text blocks in order, one per line.
An unhandled error gives an MCP tool error. If the error text exceeds
`max_result_bytes` for a call or `max_output_bytes` for the program, the
caller gets an explicit size error.

The last expression supplies the JSON result. Print output is discarded.
Read the JSON text from `result.content[0].text` on older revisions.
Use `await sandbox.progress(1, 2, "Ready")` or
`await sandbox.log("info", "Ready")` to send updates on the current request.

## Select access and presentation

`CodeMode()` exposes all permitted tools, registered resources and prompts.
Set each filter independently. For example, `resources={"data://item/{name}"}`
selects the registered template. An empty set excludes all entries in that group.
The program uses the original caller, authorization checks and middleware.
It cannot call `code_mode` again. Use the resource and prompt modules for those
operations. The corresponding transport helper tools are unavailable inside a program.

With the extension installed, clients see both native tools and `code_mode`
by default. Use `?tools=code` or `?tools=native` to select one interface.
Repeat `tools=native&tools=code` for both. On stdio pass `tools="code"` or
`tools="native"` to `run_stdio` or `serve_stdio`. Omit the option for both.
Native mode hides the Code Mode resources. Code mode keeps the permitted
inner tools available. These options control presentation. Use permissions
and filters to restrict access.

To expose only one tool, use
`/mcp?tools=code&resources=code&prompts=code`. On stdio, pass
`tools="code", resources="code", prompts="code"`. Keep the resource
interfaces enabled in the registry. The client can still use
`sandbox.guide()`, `resources.read()` and `prompts.get()` inside a program.

Select each form independently. For example, `resources=code` hides the
native resource interface and its helper tools. Add `resources=native`
to keep native access. The code form requires an available `code_mode` tool.
Use `Console(code_mode=True)` to show these choices in Authentication and
Add agent.

Accept `text/event-stream` for HTTP program calls. Use `Endpoint.setup` or
`Endpoint.app` for automatic shutdown. If you install routes manually, call
`await registry.aclose()` when the server stops.

## Limits

Call `sandbox.budget()` to inspect configured limits. Set these options on `CodeMode`.

| Option | Default | Scope |
| --- | ---: | --- |
| `max_processes` | 32 | Workers per registry and event loop in each server process |
| `max_calls` | 32 | MCP operations, application functions and all `sandbox` calls per program |
| `max_suspensions` | Automatic | Host calls, future resolutions and other Monty events per program |
| `concurrency` | 8 | Concurrent calls in a program |
| `timeout` | 30 s | Wall time, including the wait for a worker and host calls |
| `memory_limit` | 32 MiB | Interpreter allocations |
| `max_code_bytes` | 64 KiB | UTF-8 source |
| `max_argument_bytes` | 256 KiB | JSON arguments per call |
| `max_result_bytes` | 256 KiB | JSON result per call |
| `max_output_bytes` | 256 KiB | Final JSON value |

By default, `max_suspensions` is `max(1024, 3 * max_calls)`. For example,
`CodeMode(max_calls=10_000)` allows 30,000 suspensions. Set a positive
`max_suspensions` to override this value. A low limit can stop a program
before it reaches `max_calls`. Use `sandbox.budget()` to see the effective limits.

Loops over local data use time but do not count toward `max_calls`. Read
records in batches and process their fields in the program when possible.

Each authenticated identity can use up to `max(1, max_processes - 1)` workers
at a time. With the default pool, a second caller can use the remaining worker.
Anonymous requests share the pool without an identity limit. With one worker,
all callers wait for the current program to finish.

Each program gets a fresh session. The interpreter uses the same time limit
as the program. Positive sleep durations are disabled. The recursion depth
limit is 128. A single operation can finish after the timer. Process memory
can exceed the interpreter allocation limit. Host functions run outside that
limit. A synchronous function can continue in a thread after cancellation.

## Security

Code Mode gives a program no new permissions. Each operation uses the original
caller, authorization checks and middleware.

[Monty](https://github.com/pydantic/monty) runs the program in a separate worker process, not in the Python
interpreter of the server. The program cannot directly access host files,
processes, environment variables or the network. If a program makes a worker
fail, Monty replaces the worker and the server continues.

The sandbox limits the code. It does not limit the effects of permitted
operations.

- A permitted tool or application function can change data. Use the filters to
  expose only the operations that a program needs.
- A host that asks for approval shows one `code_mode` call. That call can run
  up to `max_calls` operations. The tool always has the destructive hint on
  revisions that support annotations.
- Application functions are trusted host code. They run outside the
  interpreter limits.
- The server does not restart the program or undo its work. Completed writes
  persist after errors or timeouts. Check the result before you retry.
- Process memory can exceed `memory_limit`. Limit the server process with the
  operating system or a container when callers are not trusted.

## User input

A nested tool, prompt or resource can ask for input. For a multi-round trip
request (MRTR), the server saves a Monty snapshot and releases the worker.
The client sends the same program with the returned `requestState` and
the answers in `inputResponses`. The library client does this for you
when you supply an answer callback.

On a connection that supports push, the server sends questions on the
active stream. The client can send the answer to any node that shares
the session store and hub. The original node keeps the program in memory
and releases the worker while it waits. Each question uses
`ask_timeout_seconds`. A timeout gives the handler a cancel action.
A disconnected stream cannot resume on another node.

If the client cannot answer, a handler can supply a default to `ex.ask`.
Without a default, try a direct call if the endpoint exposes the operation.

In both modes the program continues at the pending call. Its handler can start again.
Put irreversible work in that handler after its last question. Send each
reply once. If two nodes receive the same reply at the same time, both
can continue the program and repeat writes after the pause.

With `asyncio.gather`, operations can use the same local question key.
The server gives each question a separate key. It waits for active work
to finish or pause before it asks the client. The execution timer runs
while that work continues. MRTR returns all questions for the round.
Send an answer for each key. Push sends one question at a time.
Only calls that need an answer resume. The program keeps completed
results in argument order. A resumed call does not use another call
from the budget.

Use a trusted shared session store for several workers or nodes. Only the
server stores snapshots. Use the same caller, scopes, protocol revision,
Monty version and limits across rounds. The raw snapshot and its metadata can use up to
`2 * (memory_limit + max_code_bytes)` bytes. Each stored MRTR snapshot expires after 60 seconds
or `request_state_ttl_seconds`, whichever is shorter. Waiting for a reply
does not use or reset the remaining execution time. The server uses
gzip level 5 for [snapshot storage](../deployment/stores.md#code-mode-snapshots).
It limits the size when it decompresses the data.

Finish pending calls before you upgrade Monty. Code Mode checks the exact
version before it loads a snapshot. If the versions differ, the server
returns `sandbox killed` and deletes the snapshot. This also applies to
patch releases with the same snapshot format. Check for earlier writes
before you start a new program.
