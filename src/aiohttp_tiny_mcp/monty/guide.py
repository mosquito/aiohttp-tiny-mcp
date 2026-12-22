from .stdlib import STANDARD_MODULES

DEFAULT_GUIDE = (
    """# Code Mode

Pass Python source in `code`. Each program starts in a fresh sandbox.
The last expression gives the JSON result. Use string keys and finite numbers.
Use `return value` at the top level to stop early.

## Find operations

```python
import sandbox

{"tools": sandbox.tools(), "resources": sandbox.resources(),
 "prompts": sandbox.prompts(), "modules": sandbox.modules(),
 "limits": sandbox.budget()}
```

Inspect only the groups you need. Find entries with `sandbox.search("sensor")`.
Check a signature with `sandbox.describe("tools.read")`. `describe` also accepts
a module name or a resource URI. A missing entry gives `None`. Do not run the
`type` lines of an entry. Call `tools()`, `search()`, `describe()` and
`budget()` without `await`.

## Analyze data

Standard modules include """
    + ", ".join(f"`{name}`" for name in STANDARD_MODULES)
    + """.

Some modules give only part of the Python API. Check a module with
`sandbox.describe("statistics")`. Call local functions without `await`.
For CSV text from a tool, use `text.splitlines(True)` to keep line breaks
inside fields. For URLs, use `from uri import URL`; see `sandbox.describe("uri")`.

```python
import csv
import statistics
from collections import Counter

lines = ["status,ms", "ok,12", "error,48", "ok,18"]
rows = list(csv.DictReader(lines))
{"counts": dict(Counter(row["status"] for row in rows)),
 "median_ms": statistics.median([int(row["ms"]) for row in rows])}
```

## Python subset

The sandbox discards `print` output. Use the last expression for the result.

The program cannot start if it contains `del`, `yield`, `async for`,
async comprehensions, `async with`, method decorators (`@property`,
`@staticmethod`, `@classmethod`) or `except*`.
To remove a key, use `d.pop(k, None)`.

Other limits apply at run time. Call `Base.__init__(self)` directly because
the sandbox has no `super()`.
You cannot subclass `Exception`. Give exceptions zero arguments or one string.
Use `key=lambda s: s.lower()` because you cannot pass `str.lower` as a value.
Give `re.sub` a replacement string. It cannot call a replacement function.

The sandbox lacks `dir`, `vars`, `callable`, `asyncio.wait_for`,
`asyncio.Semaphore`, `asyncio.TaskGroup`, `dataclasses.asdict` and
`collections.OrderedDict`.

## Combine calls

Adapt this example to the names and result fields in your catalogue.

```python
import asyncio
import statistics
import tools

rows = await asyncio.gather(tools.read(sensor="north"), tools.read(sensor="south"))
{"mean": statistics.mean([row["value"] for row in rows])}
```

- Await each call to a tool, resource, prompt or application function.
  Await a result before you pass it to another call.
- Pass tool arguments by name. For an exact name, use
  `await tools.call("find-item", key="a")`.
- Use `asyncio.gather` with positional arguments only for independent calls.
  To keep results when a call fails, use `asyncio.create_task` for each
  call, then `await asyncio.wait(tasks)`. Read `task.result()` only if
  `task.exception()` is `None`.
- A tool gives structured data if available. Otherwise one text block gives
  a string, one other block gives an object, and no or many blocks give a list.
- Use `r = await resources.read("data://item/a")` after `import resources`.
  Fill in template values first. Read `r["contents"]`.
- Use `p = await prompts.get("summary", topic="a")` after `import prompts`.
  Read `p["messages"]`.

## Read pages

Prefer paged tools for large results. For `Cursor[T]`, use
`cursor = await tools.orders(...)`. This does not call the tool.
Use `for page in cursor:` for pages or `for item in cursor.items():` for individual items.
Both loops read pages as needed. A break keeps unread items on the same cursor.
Inside `asyncio.gather` or while other calls run, use
`await cursor.next()` instead. Stop at `None`. An empty list is a page.

`await cursor.take(n)` reads only the pages needed for up to `n` items.
Use `await cursor.fetch_all()` only if all remaining items fit in memory.

To continue in a later program, return `cursor.next_cursor`. If it is not
`None`, pass it as `cursor` with the same filters. The token skips unread items in the current page.

## Ask the user

Tools and application functions can change data. To get the agreement of the
user before a step, use `if await sandbox.confirm("Delete 3 items?"):`.
It gives `False` if the user declines or cancels. It raises `ToolError` if the
client cannot ask the user.

## Jobs

If `sandbox.modules()` includes `tasks`, a tool can return a `Job`. Check
`job_result` if the entry has it. For `T | Job`, wait only for a `Job`.

```python
import asyncio, tools
from tasks import Job

value = await tools.draft(name="summary")
summary = await value.wait() if isinstance(value, Job) else value
jobs = [await tools.build(name=name) for name in ("north", "south")]
rows = await asyncio.gather(*(job.wait() for job in jobs))
{"summary": summary, "rows": list(rows)}
```

To continue in a later program, return `job.id` and use `Job(id=job_id)`.
Waits use program time. The end of the program and a timeout do not stop
jobs. `await job.cancel()` requests cancellation, if permitted.

## Limits and writes

`sandbox.budget()` gives the configured limits. By default, the sandbox has no direct
access to host files, environment variables, processes or the network.
You cannot call `code_mode` from a program. Positive sleep durations are
disabled. The timeout includes queue time and host calls. Code that runs
longer than `max_turn_duration_secs` without a call stops, so read large data
page by page.

Each call to `sandbox`, a tool, `resources`, `prompts` or an application
function counts toward `max_calls`. Each page read, the first wait for a job
and each cancellation also count. Return only the data you need.

Catch `ToolError` around an operation that can fail. Errors and timeouts do not
undo writes. Check what changed before you retry.
"""
)
