from .stdlib import STANDARD_MODULES

DEFAULT_GUIDE = (
    """# Code Mode

Pass Python in `code`. Each program starts in a fresh sandbox.
The last expression gives the JSON result. Use string keys and finite numbers.
Use a top-level `return value` to stop early.

## Find operations

```python
import sandbox

{"tools": sandbox.tools(), "resources": sandbox.resources(),
 "prompts": sandbox.prompts(), "modules": sandbox.modules(),
 "limits": sandbox.budget()}
```

Use `sandbox.search("sensor")` to find entries and `sandbox.describe("tools.read")`
to check a signature. `describe` also accepts module names and resource URIs.
It returns `None` for missing entries. Do not execute `type` lines.
Call `tools()`, `search()`, `describe()` and `budget()` without `await`.

## Analyze data

Standard modules include """
    + ", ".join(f"`{name}`" for name in STANDARD_MODULES)
    + """.

Some modules have partial APIs. Check `sandbox.describe("statistics")`.
Call local functions without `await`. For URLs, use `from uri import URL`.
For CSV, `text.splitlines(True)` preserves line breaks inside fields.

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

The sandbox discards `print` output.

The program cannot start if it contains `del`, `yield`, `async for`,
async comprehensions, `async with`, method decorators (`@property`,
`@staticmethod`, `@classmethod`) or `except*`.
To remove a key, use `d.pop(k, None)`.

Call `Base.__init__(self)` directly. The sandbox has no `super()`.
You cannot subclass `Exception`. Give exceptions zero arguments or one string.
Use `key=lambda s: s.lower()` because you cannot pass `str.lower` as a value.
The replacement in `re.sub` must be a string.

The sandbox lacks `dir`, `vars`, `callable`, `asyncio.wait_for`,
`asyncio.Semaphore`, `asyncio.TaskGroup`, `dataclasses.asdict` and
`collections.OrderedDict`.

## Combine calls

Use names and fields from your catalogue.

```python
import asyncio
import statistics
import tools

rows = await asyncio.gather(tools.read(sensor="north"), tools.read(sensor="south"))
{"mean": statistics.mean([row["value"] for row in rows])}
```

- Await each tool, resource, prompt or application function before you use its result.
- Pass tool arguments by name. For an exact name, use
  `await tools.call("find-item", key="a")`.
- For independent calls, use `asyncio.gather` with positional arguments only.
  To keep partial results on failure, use `asyncio.create_task` per call,
  then `await asyncio.wait(tasks)`. Read `task.result()` only if
  `task.exception()` is `None`.
- Tools return structured data when available. Otherwise, a single block
  gives a string for text or an object for other content. Zero or multiple
  blocks give a list.
- After `import resources`, fill in the URI template and read
  `(await resources.read("data://item/a"))["contents"]`.
- After `import prompts`, read `(await prompts.get("summary", topic="a"))["messages"]`.

## Read pages

For large results, prefer tools that return `Cursor[T]`.
`cursor = await tools.orders(...)` defers the call until the first read.
Use `for page in cursor:` or `for item in cursor.items():`.
A break keeps unread items on the cursor. Inside `asyncio.gather` or while
other calls run, use `await cursor.next()`. Stop at `None`. An empty list is a page.

`await cursor.take(n)` reads only the pages needed for up to `n` items.
Use `await cursor.fetch_all()` only if all remaining items fit in memory.

To resume later, return `cursor.next_cursor`. If it is not `None`, pass it as
`cursor` with the same filters. The token skips unread items on the current page.

## Ask the user

Tools and application functions can change data. To ask for approval, use
`if await sandbox.confirm("Delete 3 items?"):`. A refusal or cancellation
returns `False`. If the client cannot ask, the call raises `ToolError`.

## Jobs

If `sandbox.modules()` includes `tasks`, check `job_result` in the tool entry.
For `T | Job`, wait only for a `Job`.

```python
import asyncio, tools
from tasks import Job

value = await tools.draft(name="summary")
summary = await value.wait() if isinstance(value, Job) else value
jobs = [await tools.build(name=name) for name in ("north", "south")]
rows = await asyncio.gather(*(job.wait() for job in jobs))
{"summary": summary, "rows": list(rows)}
```

Return `job.id` to resume later with `Job(id=job_id)`. Waits use program time.
Jobs can continue after the program ends or times out.
`await job.cancel()` requests cancellation, if permitted.

## Limits and writes

By default, the sandbox has no direct access to host files, environment
variables, processes or the network. Recursive `code_mode` calls and positive
sleep durations are disabled. The timeout includes queue time and host calls.
Read large data page by page. The program stops after `max_turn_duration_secs`
without a host call.

Calls to `sandbox`, tools, resources, prompts and application functions count
toward `max_calls`. Each page read, the first wait per job and each cancellation
also count. Return only the data you need.

Catch `ToolError`. Errors and timeouts do not undo writes.
Check what changed before you retry.
"""
)
