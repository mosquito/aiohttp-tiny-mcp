from .stdlib import STANDARD_MODULES

DEFAULT_GUIDE = (
    """# Code Mode

Pass Python source in `code`. Each new program starts a fresh sandbox. The last
expression gives the JSON result. Use string keys. The sandbox ignores `print`.
To stop early, use `return value` at the top level of the program.

## Find available operations

Inspect only the groups you need.

```python
import sandbox

{"tools": sandbox.tools(), "resources": sandbox.resources(),
 "prompts": sandbox.prompts(), "modules": sandbox.modules(),
 "limits": sandbox.budget()}
```

Use `sandbox.search("sensor")` to find entries. For signatures and descriptions,
call `sandbox.describe("tools.read")` with a qualified name, resource URI
or module name. If a tool declares an output schema, `returns` shows all nested
fields. The `type` lines describe shared and recursive types. Do not run them.
Missing entries return `None`.

MCP clients can also read the JSON catalogues at `code-mode://tools`,
`code-mode://resources`, `code-mode://prompts` and `code-mode://modules`.

## Analyze data with the standard library

Available modules include """
    + ", ".join(f"`{name}`" for name in STANDARD_MODULES)
    + """.

Some modules provide only part of the Python API. Use
`sandbox.describe("statistics")` to see supported functions or
`sandbox.search("median")` to find a function. Call local data processing
functions without `await`.

For example, count requests by status and calculate the median response time.
For CSV text from a tool, use `text.splitlines()` as the input.

```python
import csv
import statistics
from collections import Counter

lines = ["status,ms", "ok,12", "error,48", "ok,18"]
rows = list(csv.DictReader(lines))
{"counts": dict(Counter(row["status"] for row in rows)),
 "median_ms": statistics.median([int(row["ms"]) for row in rows])}
```

For URLs, use `from uri import URL`. Its interface is close to `yarl.URL`.
`URL(text)` gives `scheme`, `user`, `password`, `host`, `port`, `path`,
`query` and `fragment`. `url / name`, `url % params` and the `with_` methods
give a new URL. `str(url)` writes the address. A URL in the result appears as
that text.

## Combine operations

Adapt this example to the names and result fields in your catalogue.

```python
import asyncio
import statistics
import tools

rows = await asyncio.gather(tools.read(sensor="north"), tools.read(sensor="south"))
{"mean": statistics.mean([row["value"] for row in rows])}
```

Use `await` at the top level. Group independent reads with `asyncio.gather`
(positional arguments only). Await a result before you pass it to another call.

- Pass tool arguments by name. Use `await tools.call("find-item", key="a")`
  for exact names. A tool returns structured data if available, a string
  for one text block, an object for one binary block or a list for multiple blocks.
- For large results, prefer paged tools to save memory. Process one page
  at a time and keep only the summary. For `Cursor[T]`, use
  `cursor = await tools.orders(...)`. Each
  `await cursor.next()` reads one page. Stop at `None`. An empty list is a page.
  To resume, pass `cursor.next_cursor` as `cursor` with the same filters.
  `await cursor.fetch_all()` returns all remaining items in one list.
  Use it only if they fit in memory.
  A cursor in the result appears as text that gives its tool, arguments
  and token. It has no items. Read the pages before the program ends.
- Import `resources` and use `await resources.read("data://item/a")`.
  Fill in template values first. Read the `contents` field of the result.
- Import `prompts` and use `await prompts.get("summary", topic="a")`.
  Read the `messages` field of the result.
- Import application modules and await their functions. Use
  `await sandbox.progress(1, 2)` or `await sandbox.log("info", "Ready")`
  after `import sandbox` to send updates.
- To get the explicit agreement of the user before a step, use
  `if await sandbox.confirm("Delete 3 items?"):`. It gives `False` if the
  user declines. It raises `ToolError` if the client cannot ask the user.

## Jobs

If `sandbox.modules()` includes `tasks`, a tool can return a `Job`.
Check `job_result` for its result fields. For `T | Job`, use the value
directly or wait for the job to give you `T`.

```python
import asyncio, tools
from tasks import Job

value = await tools.draft(name="summary")
summary = await value.wait() if isinstance(value, Job) else value
jobs = [await tools.build(name=name) for name in ("north", "south")]
rows = await asyncio.gather(*(job.wait() for job in jobs))
{"summary": summary, "rows": list(rows)}
```

Return `job.id` to keep the MCP task id. In a later program, use
`from tasks import Job` and `job = Job(id=job_id)` to wait or cancel.
A job in the result appears as the text `Job(id='...')`.
Waits use program time. Exit and timeout leave server tasks running.
To stop an unwanted job, use `await job.cancel()` if permitted.

## Limits and effects

By default, the program has no direct access to host files, environment variables,
processes or the network. Operations use your permissions. You cannot call
`code_mode` from the program. Tools and application functions can change data.

`sandbox.budget()` gives configured limits. Each call to `sandbox`, `tools`,
`resources`, `prompts` or an application function counts toward `max_calls`.
The first wait on a job and each cancellation also count.
Read data once and loop over its fields locally to save calls. Host calls
and events such as future resolutions count toward `max_suspensions`.
Check `concurrency` and the byte limits. Return only the data you need.
Positive sleep durations are disabled.
The timeout includes queue time and host calls. The memory limit covers
interpreter allocations. Host functions run outside that limit.

Catch `ToolError` around a failed operation. This name is an alias for
`RuntimeError`. If a call needs input, answer through the client. A reply
resumes the program. Waiting for input does not use program time.
Send each reply once. A duplicate can repeat writes.
Errors and timeouts do not undo writes. Check the result before you retry.
"""
)
