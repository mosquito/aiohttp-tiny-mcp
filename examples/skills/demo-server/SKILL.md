---
name: demo-server
description: Use the tools of the demo MCP server. Read this before you call a demo tool that asks a question or keeps a session.
---

# Demo server

The demo server shows each feature of the package with a small tool.

## Tools that return at once

- `add` adds two numbers.
- `set_debug` changes the `config://app` resource.
- `slow_count` reports progress while it counts.

## Tools that ask a question

`deploy` asks the user to confirm. `summarize` asks the model of the client
for a completion. Answer the question, then the tool continues.

## Tools that keep a session

Call `session_open` first and keep the handle. Give the handle to
`session_set` and `session_info`.
