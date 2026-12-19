DEFAULT_GUIDE = """# Code Mode

Pass a Python program as the `code` string of `code_mode`. Monty runs a subset
of Python in a separate worker. Each call starts a fresh session. Use the
last expression for the JSON result. Use strings for all object keys.
The server discards `print` output.

## Find available operations

Run this program first. It does not call application tools.

```python
import sandbox

{"tools": sandbox.tools(), "resources": sandbox.resources(),
 "prompts": sandbox.prompts(), "modules": sandbox.modules(),
 "limits": sandbox.budget()}
```

Use `sandbox.search("sensor")` to find related entries. Use
`sandbox.describe("tools.read")` for the signature and description.
Use a qualified name such as `prompts.summary`, a resource URI or a module
name such as `statistics`. A missing entry returns `None`. Check the listed
functions before you import a module. Monty supports only part of the
standard library.

MCP clients can also read the JSON catalogues at `code-mode://tools`,
`code-mode://resources`, `code-mode://prompts` and `code-mode://modules`.

## Combine operations

If `read(sensor=...)` returns an object with a numeric `value`, this program
computes the mean of two readings. Adapt the names to your catalogue.

```python
import asyncio
import statistics
import tools

rows = await asyncio.gather(tools.read(sensor="north"), tools.read(sensor="south"))
{"mean": statistics.mean([row["value"] for row in rows])}
```

Use `await` at the top level. Run independent reads with `asyncio.gather`.
For dependent calls, await the first result and pass it to the next call.
Use positional arguments for `asyncio.gather`. It has no `return_exceptions` option.

- Pass tool arguments by name. Use `await tools.call("find-item", key="a")`
  for exact names. A tool returns structured data if available, a string
  for one text block, an object for one binary block or a list for multiple blocks.
- Import `resources` and use `await resources.read("data://item/a")`.
  Fill in template values first. Read the `contents` field of the result.
- Import `prompts` and use `await prompts.get("summary", topic="a")`.
  Read the `messages` field of the result.
- Import application modules and await their functions. Use
  `await sandbox.progress(1, 2)` or `await sandbox.log("info", "Ready")`
  after `import sandbox` to send updates.

## Limits and effects

The program has no direct access to host files, environment variables,
processes or the network. Operations use your permissions. You cannot call
`code_mode` from the program. Tools and application functions can change data.

`sandbox.budget()` gives configured limits. Each call to `sandbox`, `tools`,
`resources`, `prompts` or an application function counts toward `max_calls`.
Read data once and loop over its fields locally to save calls. Host calls
and events such as future resolutions count toward `max_suspensions`.
Check `concurrency` and the byte limits. Return only the data you need.
Positive sleep durations are disabled.
The timeout includes queue time and host calls. The memory limit covers
interpreter allocations. Host functions run outside that limit.

Catch `ToolError` around a failed operation. This name is an alias for
`RuntimeError`. If an operation needs user input, call it outside the program.
Errors and timeouts do not undo writes. Check the result before you retry.
"""
