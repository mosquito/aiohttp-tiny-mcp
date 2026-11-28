# Middlewares

A middleware is an asynchronous function that runs around each MCP call. Use
it for work that applies to many handlers: timing, tracing, metrics, audit
records, or a limit on calls.

This package provides the mechanism only. It does not include ready-made
middlewares or a tracing integration. The examples on this page are the
starting point for your own.

:::{note}
These are not aiohttp middlewares. An aiohttp middleware sees one HTTP request.
An MCP middleware sees one decoded MCP call, on each transport and revision.
:::

## Write a middleware

A middleware receives the `Exchange` of the call and the next handler. It
returns the outcome of the call. Pass the middlewares to `Registry`.

<!-- name: async test_middleware_timing -->
```python
import time

from pydantic import BaseModel

from aiohttp_tiny_mcp import Exchange, Handler, Operation, Outcome, Registry
from aiohttp_tiny_mcp.testing import connect

timings = []


async def timing(ex: Exchange, handler: Handler) -> Outcome:
    started = time.perf_counter()
    try:
        return await handler(ex)
    finally:
        elapsed = time.perf_counter() - started
        timings.append((ex.call.operation, ex.call.target, elapsed))


registry = Registry("inventory", "1.0", middlewares=[timing])


class Item(BaseModel):
    name: str


@registry.tool
async def order(args: Item) -> str:
    """Reserve one item."""
    return f"reserved {args.name}"


async with connect(registry) as client:
    await client.list_tools()
    await client.call_tool("order", {"name": "bolt"})

calls = [(operation, target) for operation, target, elapsed in timings]
assert (Operation.LIST_TOOLS, None) in calls
assert (Operation.CALL_TOOL, "order") in calls
```

The `Exchange` identifies the call:

| Value | Meaning |
| --- | --- |
| `ex.call.operation` | The `Operation`: a tool call, a resource read, a listing, and so on. |
| `ex.call.target` | The tool name, resource URI, prompt name, or extension method. |
| `ex.call.id` | The JSON-RPC request id. A notification has no id. |
| `ex.adapter.version` | The protocol revision that serves the call. |
| `ex.call.client` | The name, version, and capabilities that the client declared. |
| `ex.principal` | The verified `Principal`, or `None` without authentication. |
| `ex.session` | The session, or `None` when the request reached no session. |
| `ex.request` | The transport request. Over HTTP, it is the aiohttp request. |

A middleware runs for each operation, not only for tool calls. This includes
`initialize`, `ping`, listings, and extension methods. Examine
`ex.call.operation` to select the calls that you need.

## Order

The first middleware of the list is the outermost one. With
`middlewares=[outer, inner]`, a call goes through `outer`, then `inner`, then
the handler. The outcome returns through `inner`, then `outer`.

`Registry` copies the list when you create it. A later change of the list has
no effect.

## Read the outcome

The handler returns one of three outcomes:

- `Value` holds the result of the call.
- `Failure` holds a protocol error. It has a `kind` and a `message`.
- `NeedsInput` means that the call is not complete. The client must answer a
  question and call again. See [Asking the user](asking.md).

A tool handler that raises an exception does not give a `Failure`. It gives a
`Value` whose result has `is_error` set. See
[failures are results](tools.md#failures-are-results-not-errors). Examine both
when you count errors:

<!-- name: async test_middleware_outcome -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    CallToolResult,
    ClientError,
    Exchange,
    Failure,
    Handler,
    Outcome,
    Registry,
    Value,
)
from aiohttp_tiny_mcp.testing import connect

errors = []


def failed(outcome: Outcome) -> bool:
    if isinstance(outcome, Failure):
        return True
    return (
        isinstance(outcome, Value)
        and isinstance(outcome.result, CallToolResult)
        and outcome.result.is_error
    )


async def count_errors(ex: Exchange, handler: Handler) -> Outcome:
    outcome = await handler(ex)
    if failed(outcome):
        errors.append(ex.call.target)
    return outcome


registry = Registry("inventory", "1.0", middlewares=[count_errors])


class Nothing(BaseModel):
    pass


@registry.tool
async def audit(args: Nothing) -> str:
    """Always fails."""
    raise RuntimeError("the audit log is not available")


async with connect(registry) as client:
    result = await client.call_tool("audit", {})
    try:
        await client.call_tool("missing", {})
    except ClientError:
        pass

assert result.is_error
assert errors == ["audit", "missing"]
```

## Refuse or replace a call

A middleware can return an outcome without a call to the handler. It can also
return a different outcome than the handler gave.

<!-- name: async test_middleware_refusal -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    ClientError,
    Exchange,
    Failure,
    FailureKind,
    Handler,
    Operation,
    Outcome,
    Registry,
)
from aiohttp_tiny_mcp.testing import connect

budget = {"calls": 1}


async def limit(ex: Exchange, handler: Handler) -> Outcome:
    if ex.call.operation is not Operation.CALL_TOOL:
        return await handler(ex)
    if budget["calls"] == 0:
        return Failure(FailureKind.ACCESS_DENIED, "call limit reached")
    budget["calls"] -= 1
    return await handler(ex)


registry = Registry("inventory", "1.0", middlewares=[limit])


class Nothing(BaseModel):
    pass


@registry.tool
async def count(args: Nothing) -> str:
    """Count the stock."""
    return "42"


async with connect(registry) as client:
    first = await client.call_tool("count", {})
    try:
        await client.call_tool("count", {})
    except ClientError as error:
        refusal = str(error)

assert first.content[0].text == "42"
assert refusal == "call limit reached"
```

A middleware can also raise `Rejected(Failure(...))` from
`aiohttp_tiny_mcp.protocol.core`. The client receives that failure.

Any other exception that a middleware raises becomes a
`Failure` of the kind `FailureKind.INTERNAL`. The error fails that one call.
The transport continues to serve other calls.

## Make the call visible to other code

Code that a handler calls does not always receive the `Exchange`. A logging
filter is an example. Set your own context variable in a middleware, and such
code can read it.

<!-- name: async test_middleware_context -->
```python
import logging
from contextvars import ContextVar

from pydantic import BaseModel

from aiohttp_tiny_mcp import Exchange, Handler, Outcome, Registry
from aiohttp_tiny_mcp.testing import connect

current_target: ContextVar[str | None] = ContextVar("current_target", default=None)
log = logging.getLogger("inventory")
records = []


class TargetFilter(logging.Filter):
    def filter(self, record):
        record.mcp_target = current_target.get()
        records.append(record)
        return True


log.addFilter(TargetFilter())


async def expose(ex: Exchange, handler: Handler) -> Outcome:
    token = current_target.set(ex.call.target)
    try:
        return await handler(ex)
    finally:
        current_target.reset(token)


registry = Registry("inventory", "1.0", middlewares=[expose])


class Item(BaseModel):
    name: str


def reserve(name: str) -> None:
    # This function does not receive the exchange.
    log.warning("reserved %s", name)


@registry.tool
async def order(args: Item) -> str:
    """Reserve one item."""
    reserve(args.name)
    return "reserved"


async with connect(registry) as client:
    await client.call_tool("order", {"name": "bolt"})

assert records[0].mcp_target == "order"
assert current_target.get() is None
```

## Trace calls

This example opens an OpenTelemetry span for each call. It needs the
`opentelemetry-api` package, which this package does not install. The test
suite does not run this example.

```python
from opentelemetry import trace
from opentelemetry.trace import StatusCode

tracer = trace.get_tracer("inventory")


async def tracing(ex: Exchange, handler: Handler) -> Outcome:
    name = f"mcp {ex.call.operation} {ex.call.target or ''}".strip()
    with tracer.start_as_current_span(name) as span:
        span.set_attribute("mcp.revision", ex.adapter.version)
        outcome = await handler(ex)
        if failed(outcome):
            span.set_status(StatusCode.ERROR)
        return outcome
```

`failed` is the function from [Read the outcome](#read-the-outcome). Spans that
the handler opens become children of this span.

## Limits

**A question can cause more than one run.** On `2026-07-28`, a handler that
asks a question returns `NeedsInput`, and the client calls again with the
answer. The middleware runs for each of these calls. On `2025-11-25` and
`2025-06-18`, the question goes to the client on the stream of the same call,
and the middleware runs one time.

**The resource tools read resources directly.** `mcp_resources_list` and
`mcp_resources_read` are tools. A middleware sees the tool call. It does not
see a separate resource read for the same request.

**HTTP+SSE runs the handler after the response.** The POST returns `202` before
the MCP handler runs. An aiohttp middleware has completed at that time. An MCP
middleware runs around the handler in each transport.
