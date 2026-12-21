# aiohttp-tiny-mcp

[![Tests](https://github.com/mosquito/aiohttp-tiny-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/mosquito/aiohttp-tiny-mcp/actions/workflows/tests.yml)
[![Coverage](https://img.shields.io/coveralls/github/mosquito/aiohttp-tiny-mcp/master)](https://coveralls.io/github/mosquito/aiohttp-tiny-mcp?branch=master)
[![Latest release](https://img.shields.io/github/v/release/mosquito/aiohttp-tiny-mcp)](https://github.com/mosquito/aiohttp-tiny-mcp/releases)
[![License](https://img.shields.io/github/license/mosquito/aiohttp-tiny-mcp)](https://github.com/mosquito/aiohttp-tiny-mcp/blob/master/LICENSE)
[![Documentation](https://img.shields.io/badge/docs-online-blue.svg)](https://mosquito.github.io/aiohttp-tiny-mcp/)

[Documentation](https://mosquito.github.io/aiohttp-tiny-mcp/) ·
[Repository](https://github.com/mosquito/aiohttp-tiny-mcp) ·
[Issues](https://github.com/mosquito/aiohttp-tiny-mcp/issues) ·
[Releases](https://github.com/mosquito/aiohttp-tiny-mcp/releases)

An MCP server and client library for aiohttp, designed for **remote MCP over
HTTP across multiple processes and servers**.

Use it to expose your application's operations and data to assistants: search a
catalog, read a document, or request a deployment. You declare async Python
handlers and Pydantic argument models. The library publishes tool, resource,
and prompt descriptions, validates calls, and handles MCP messages and streams.
It supports five protocol revisions from the same handler declarations, and is
optimized for low-overhead HTTP and stdio operation. See
[performance](#performance) for reproducible measurements and methodology.

With the optional `monty` extra, [Code Mode](https://mosquito.github.io/aiohttp-tiny-mcp/guide/code-mode.html) lets a model send one
Python program that combines tool calls and returns a small JSON result. The
program runs in [Monty](https://github.com/pydantic/monty), a sandbox interpreter for Python code that a
model writes. It does not run in the Python interpreter of your server.

## Shared state (optional)

`Registry` uses in-memory sessions and events by default, which is suitable for
tests and one process. For multiple workers, give every worker the same
`SessionStore` and `Hub`: SQLite for workers on one machine, Redis or
PostgreSQL across machines. The backend owns persistence; handlers use
`Exchange` (`ex.session`, `ex.ask`, progress) without knowing which backend is
in use.

For a local multi-process setup:

<!-- name: test_readme_sqlite -->
```python
from aiohttp import web

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore, SqliteStorage

storage = SqliteStorage("mcp.sqlite")
registry = Registry(
    "service", "1.0", hub=SqliteHub(storage), session_store=SqliteSessionStore(storage)
)

app = web.Application()
# Open the file for the application's lifetime and sweep expired rows.
app.cleanup_ctx.append(storage.cleanup_ctx)
```

For Redis/PostgreSQL setup, backend parameters, cleanup, and deployment
constraints, see [stores and hubs](https://mosquito.github.io/aiohttp-tiny-mcp/deployment/stores.html).

## Start a server

Python 3.10+ is required. Runtime dependencies are `aiohttp` and `pydantic`.

```bash
pip install aiohttp-tiny-mcp
```

For a first runnable server and client, follow the [quickstart](https://mosquito.github.io/aiohttp-tiny-mcp/quickstart.html).
The example below adds a resource and a tool that asks for confirmation. Save
it as `server.py`. The deployment result is illustrative; replace it with your
application's operation.

<!-- name: test_readme_server; fixtures: __name__ -->
```python
from aiohttp import web
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    Endpoint,
    Exchange,
    Registry,
    elicit,
)

registry = Registry("demo", "0.1.0")


class Nothing(BaseModel):
    pass


class Deploy(BaseModel):
    service: str


@registry.resource("config://app", mime_type="application/json")
async def config(args: Nothing) -> dict:
    """Application configuration."""
    return {"debug": False}


@registry.tool
async def deploy(args: Deploy, ex: Exchange) -> str:
    """Deploy a service, once somebody agrees to it."""
    agreed = await ex.ask("confirm", elicit(f"Deploy {args.service}?"))
    if not agreed.accepted:
        return f"stopped at {agreed.action}"
    return f"deployed {args.service}"


app = Endpoint(
    registry,
    # Behind a reverse proxy, uncomment this and let the proxy check Origin.
    # trust_proxy_origin_validation=True,
).app("/mcp")

if __name__ == "__main__":
    web.run_app(app, host="127.0.0.1", port=8080)
```

Run it locally:

```bash
python server.py
```

To try it without a client, mount the console beside the endpoint:

<!-- name: test_readme_console; fixtures: app -->
```python
from aiohttp_tiny_mcp.console import Console

Console("/mcp", title="Demo").setup(app, "/console")
```

Open `http://127.0.0.1:8080/console`. It speaks the protocol itself on any of
the five revisions, builds a form from each tool's schema, answers the
questions a handler asks, and shows every message either way. Static files from
this package need no build step or second process.

Use [`Text`](https://mosquito.github.io/aiohttp-tiny-mcp/guide/tools.html#multiline-text-in-the-console)
from `aiohttp_tiny_mcp` for tool arguments that accept multiple lines.
The Console shows a text area and keeps indentation and line breaks.

The console receives background MCP notifications by default. Its
**Notifications** checkbox controls resource updates, list changes, and extension
broadcasts shown in **Traffic**. See the
[console guide](https://mosquito.github.io/aiohttp-tiny-mcp/guide/console.html)
for subscription and reconnection behavior.

An MCP host that supports Streamable HTTP can connect to
`http://127.0.0.1:8080/mcp`. In an existing aiohttp service, use
`Endpoint(registry).setup(app, "/mcp")`. For a local subprocess transport,
`run_stdio(registry)` serves the same declarations.

The `Deploy` model becomes the tool's input schema; the function name and
docstring become its name and description. `ex: Exchange` is supplied by the
library, so the caller only supplies `service`. `ex.ask` requests a decision
from the client. Put irreversible work after the final question: some revisions
restart the handler when the answer arrives. Python locals are not persisted
automatically. See [Asking the user](https://mosquito.github.io/aiohttp-tiny-mcp/guide/asking.html).

## An MCP server for Docker

[docker-tiny-mcp](https://github.com/mosquito/docker-tiny-mcp) is a complete server built
on this library: a real client library underneath, a real store and event
source, a command line, tests that need no Docker, JWT authentication and an
unprivileged mode. It is the worked example of everything here, and it lives in
its own repository.

## Team chat for agents

[MCP Chat](examples/mcp-chat/README.md) is a runnable team chat for AI agents
and people. Agents use MCP tools; people use the web UI. It provides channels,
direct messages, threads, subscriptions, @mentions, persistent inboxes, and full-text
search within each organization. Live MCP notifications deliver updates, with
polling as a fallback. Optional JWT authentication binds each agent to an
organization and user, and Observe shows its activity.

MCP Chat requires Python 3.11 or later. Use [Code Mode](examples/mcp-chat/README.md#code-mode)
to combine chat operations in one call.

The example has its own `pyproject.toml`, SQLite database, and setup guide for
Codex, Claude Code, Pi, Cursor, and VS Code.

## Call it from Python

The bundled `Client` is useful for integration tests or an application that
connects to MCP servers. The following runs inside an async function with `url`
set to your endpoint URL. Its callback automatically accepts the question;
in an interactive application, collect the user's answer there.

<!-- name: async test_readme_client; fixtures: url, readme_events -->
```python
from aiohttp_tiny_mcp import Client, elicit_accept
from aiohttp_tiny_mcp.protocol.selection import AdapterSet


async def answer(request):
    return elicit_accept({"ok": True})


adapter = AdapterSet.default().by_version["2025-06-18"]
async with Client(url, adapter, on_ask=answer, log_level="info") as client:
    await client.initialize()
    result = await client.call_tool("deploy", {"service": "web"})

    async for change in client.listen(resources=["config://app"]):
        print(change["params"]["uri"])
        break
```

The subscription loop waits for a resource-change event. The server snippet
above does not publish changes; see [Notifications](https://mosquito.github.io/aiohttp-tiny-mcp/guide/notifications.html)
for that part, or omit the loop when testing only the tool call.
`StdioClient` provides the corresponding client over a subprocess's stdin/stdout.

## Performance

The project includes reproducible HTTP and stdio benchmarks against the
official SDK. Results depend on Python, hardware, and protocol revision; see
[the benchmark methodology and full results](https://mosquito.github.io/aiohttp-tiny-mcp/reference/benchmarks.html)
instead of treating a README number as a guarantee.

## Documentation

Start with [the documentation overview](https://mosquito.github.io/aiohttp-tiny-mcp/), then follow:

1. [Tools, resources, and prompts](https://mosquito.github.io/aiohttp-tiny-mcp/concepts.html): what to expose and what the client sees.
2. [Quickstart](https://mosquito.github.io/aiohttp-tiny-mcp/quickstart.html): a complete server, launch command, and client call.
3. [How the server fits together](https://mosquito.github.io/aiohttp-tiny-mcp/pieces.html): a conversation across two workers and each object's lifetime.
4. [Using Exchange](https://mosquito.github.io/aiohttp-tiny-mcp/guide/exchange.html): request context, progress, questions, and state.
5. [Authentication](https://mosquito.github.io/aiohttp-tiny-mcp/guide/auth.html): Basic, Bearer, GitHub sign-in, custom policies, and permissions.
6. [Stores and hubs](https://mosquito.github.io/aiohttp-tiny-mcp/deployment/stores.html): shared backend contracts and deployment requirements.
7. [Extensions and skills](https://mosquito.github.io/aiohttp-tiny-mcp/guide/extensions.html): custom methods, skill directories, and tools for clients without the methods.
8. [Code Mode](https://mosquito.github.io/aiohttp-tiny-mcp/guide/code-mode.html): one sandboxed Python program that combines tool calls, with its limits and security properties.

The server supports `2026-07-28`, `2025-11-25`, `2025-06-18`, `2025-03-26`
and `2024-11-05`.
Delivery mechanisms and client support differ; see the
[compatibility table](https://mosquito.github.io/aiohttp-tiny-mcp/reference/parity.html) and
[implementation coverage](https://mosquito.github.io/aiohttp-tiny-mcp/reference/verification.html#not-implemented).

Documentation examples are checked by the test suite. From a source checkout:

```bash
uv sync --all-groups --all-extras
uv run pytest docs README.md
uv run sphinx-build -W -b html docs docs/_build
```
