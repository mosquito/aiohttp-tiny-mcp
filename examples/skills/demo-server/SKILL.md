---
name: demo-server
description: Use the tools of the demo MCP server. Read this before you call a demo tool that returns a task, asks a question, or keeps a session.
---

# Demo server

The demo server shows each feature of the package with a small tool.

## Tools that return at once

- `add` adds two numbers.
- `set_debug` changes the `config://app` resource.
- `slow_count` reports progress while it counts.

## A tool that returns a task

`build_report` starts long work and returns a task, not the report.

1. Call `build_report`. Keep the task id from the result.
2. If the client has native Tasks, read the task with `tasks/get`.
3. If the client has no native Tasks, call `mcp_task_get` with `task_id` and
   `wait=30`. Call it again while the result tells you that the task is still
   working.
4. To stop the work, call `mcp_task_cancel` with the `task_id`.

## Tools that ask a question

`deploy` asks the user to confirm. `summarize` asks the model of the client
for a completion. Answer the question, then the tool continues.

## Tools that keep a session

Call `session_open` first and keep the handle. Give the handle to
`session_set` and `session_info`.
