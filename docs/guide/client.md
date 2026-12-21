# The client

`Client` negotiates the protocol revision with the server, or it uses the one
adapter that you give it. The calling code is the same for all revisions.
`StdioClient` offers the same MCP calls over a subprocess's standard streams.

For protected HTTP servers, use [Client OAuth](client-oauth.md) for browser login
and token refresh, or [Sending credentials](auth.md#sending-credentials) for
existing credentials.

<!-- name: async test_client; fixtures: serve -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

registry = Registry("demo", "1.0")


class Add(BaseModel):
    a: int
    b: int


class Sum(BaseModel):
    total: int


@registry.tool
async def add(args: Add) -> Sum:
    """Add two integers."""
    return Sum(total=args.a + args.b)


url = await serve(registry)
adapter = AdapterSet.default().by_version["2026-07-28"]

async with Client(url, adapter) as client:
    await client.initialize()
    tools = await client.list_tools()
    result = await client.call_tool("add", {"a": 2, "b": 3})

assert [tool.name for tool in tools] == ["add"]
assert result.structured_content == {"total": 5}
```

`list_tools`, `list_resources`, `list_resource_templates` and `list_prompts`
read every page: a server
answers a listing in chunks of its own choosing, and these follow `nextCursor`
until it stops. Use `client.pages(...)` where the pages themselves matter -- a
listing large enough to show as it arrives.

<!-- name: async test_client_pages; fixtures: serve, registry -->
```python
from aiohttp_tiny_mcp import Client
from aiohttp_tiny_mcp.protocol.core import Operation
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

url = await serve(registry)
async with Client(url, AdapterSet.default().by_version["2026-07-28"]) as client:
    await client.initialize()
    names = [
        tool["name"] async for page in client.pages(Operation.LIST_TOOLS) for tool in page["tools"]
    ]

assert names == sorted(names), "one page follows the last, in order"
```

`initialize` must come first. On a revision with a handshake it is the
handshake; on `2026-07-28` it is `server/discover`, and the client sends what
that revision expects instead.

## Read a paged tool

For large results, use pages to save memory. For example, an order
search can read one batch from the database per call. The client can
process each order and keep only a running total. If you collect all
the orders in a list, memory use grows with the full result.

Use `call_tool()` for one page or
`iter_tool()` to read individual items. The same code works over HTTP
and stdio on all five revisions. Use `client.pages()` for MCP listings.

On the server, declare `Page[T]` as the return type and add
`cursor: str | None = None` to the input model. The registry checks
this field when you register the tool. The handler sets the page size
and supplies the token for the next page.

<!-- name: async test_paged_orders -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Page, Registry
from aiohttp_tiny_mcp.testing import connect


class Search(BaseModel):
    site: str
    cursor: str | None = None


registry = Registry("orders", "1")


@registry.tool
async def orders(args: Search) -> Page[str]:
    """List order numbers for a site."""
    if args.cursor is None:
        return Page(items=[f"{args.site}-1", f"{args.site}-2"], next_cursor="batch-B")
    if args.cursor == "batch-B":
        return Page(items=[f"{args.site}-3"])
    raise ValueError("Invalid cursor")
```

Each direct call returns `items` and an optional `nextCursor`. Copy the
token unchanged into `cursor` and keep the filters. An empty list can
have a continuation. Stop when the token is absent or null. The JSON
text is available even on revisions without structured results.

<!-- name: async test_paged_orders -->
```python
async with connect(registry) as client:
    filters = {"site": "north"}
    reply = await client.call_tool("orders", filters)
    page = Page[str].model_validate_json(reply.content[0].text)
    assert page.items == ["north-1", "north-2"]
    if page.next_cursor is not None:
        reply = await client.call_tool("orders", {**filters, "cursor": page.next_cursor})
        assert Page[str].model_validate_json(reply.content[0].text).items == ["north-3"]
```

With `iter_tool()`, the first iteration requests the first page. If you
stop at the first matching item, the client skips all later requests.
Pass an initial `cursor` in the arguments to start at a known page.

<!-- name: async test_paged_orders -->
```python
async with connect(registry) as client:
    async for order in client.iter_tool("orders", {"site": "north"}):
        if order == "north-2":
            break
    assert order == "north-2"
```

The iterator raises `ClientError` on a failed tool, an invalid page,
a repeated token, a task handle or a request for input that the client
cannot answer. Use `call_tool()` to handle those replies yourself.
In [Code Mode](code-mode.md#read-one-page-at-a-time), use a `Cursor`.

## Choosing a revision

`AdapterSet.default()` holds every revision this package speaks.

<!-- name: async test_client -->
```python
versions = [adapter.version for adapter in AdapterSet.default().adapters]
assert versions == [
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
]
```

### Automatic revision

A client that receives no adapter negotiates the revision in `initialize()`.

<!-- name: async test_client_negotiation; fixtures: serve -->
```python
from aiohttp_tiny_mcp import Client, Registry

registry = Registry("demo", "1.0")
url = await serve(registry)

async with Client(url) as client:
    assert client.negotiated is None
    await client.initialize()

assert client.negotiated == "2026-07-28"
assert client.adapter.version == "2026-07-28"
```

The client first sends `server/discover` on the newest revision that has no
handshake. A server that serves this revision answers, and the negotiation
adds no request. If the server refuses, the client sends the `initialize`
handshake. A refusal usually names the revisions that the server supports in
`data.supported`. The client uses the newest of these that it has. If the
refusal names none, the client offers `2025-11-25`. `client.negotiated` names
the revision in use. The negotiation runs one time for each client.

A server that has only handshake revisions costs one refused request before
the handshake. With OAuth, that request can also get a token. Give the client a
revision when you know it.

The client falls back to the handshake after these replies to the probe:

- A JSON-RPC error.
- An HTTP `4xx` reply that is not a JSON-RPC message. A wrong address gives the
  same reply.
- A `server/discover` result that does not list the probed revision.

The client logs each fallback at `WARNING` with the revision and the HTTP
status or the JSON-RPC code. The log does not quote the reply body, because the
body can hold a credential.

These errors propagate, and the client does not fall back:

- A connection error.
- An HTTP `5xx` reply that is not a JSON-RPC message. It raises
  `TransportError`, a subclass of `ClientError`, and `data["status"]` holds the
  status.
- A refusal or a `server/discover` result that names only revisions unknown to
  this client.

The client does not send the session id of a refused request with the next
request.

In the handshake, the client keeps the adapter that it offered. It does not
change to an older revision that the server names in `protocolVersion` of the
result.

### Explicit revision

Give the client a revision string, an `Adapter`, or an `AdapterSet`:

- `Client(url, "2025-11-25")` and `Client(url, adapter)` use that one revision
  and send no probe.
- `Client(url, adapters)` negotiates among the revisions of that `AdapterSet`
  only.

A server that cannot serve an explicit revision refuses the request and names
the revisions that it supports. Give the endpoint a narrower set to build a
server that has only older revisions:

<!-- name: async test_client_version; fixtures: serve -->
```python
import pytest
from aiohttp import web

from aiohttp_tiny_mcp import Client, ClientError, Endpoint, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.protocol.v2025_11_25 import Adapter2025_11_25

registry = Registry("demo", "1.0")

legacy_only = AdapterSet([Adapter2025_11_25()])
runner = web.AppRunner(Endpoint(registry, adapters=legacy_only).app("/mcp"))
await runner.setup()
site = web.TCPSite(runner, "127.0.0.1", 0)
await site.start()
host, port = runner.addresses[0]

try:
    async with Client(
        f"http://{host}:{port}/mcp", AdapterSet.default().by_version["2026-07-28"]
    ) as client:
        with pytest.raises(ClientError) as raised:
            await client.initialize()
finally:
    await runner.cleanup()

assert raised.value.data["supported"] == ["2025-11-25"]
assert raised.value.data["requested"] == "2026-07-28"
```

The refusal is rendered by the newest revision the *server* speaks, since the
one the client asked for is exactly what it does not have. A server that speaks
`2026-07-28` uses that revision's `-32022`; the one above has only
`2025-11-25`, whose vocabulary has no such code, so it answers `-32600`. The
`data` is the same either way, and is the part worth reading.

## What the constructor takes

<!-- name: async test_client_options; fixtures: serve -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Registry, elicit_accept
from aiohttp_tiny_mcp.protocol.models import Implementation
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

registry = Registry("demo", "1.0")

notifications = []


async def answer(request):
    """Answer a question the server asks. Also declares that it can be."""
    return elicit_accept({})


async def complete(request):
    """Answer `sampling/createMessage` with a completion. Also declares the capability."""
    return {
        "role": "assistant",
        "content": {"type": "text", "text": "a completion"},
        "model": "example-model",
    }


async def note(frame):
    """Every notification the server sends, progress and logging included."""
    notifications.append(frame["method"])


url = await serve(registry)
client = Client(
    url,
    AdapterSet.default().by_version["2025-11-25"],
    client_info=Implementation(name="my-agent", version="2.0"),
    on_ask=answer,
    on_completion=complete,
    on_notification=note,
    log_level="info",
)
```

`on_ask` handles user questions. How the client declares elicitation depends
on the revision. See [Asking the user](asking.md#the-clients-side).
`on_completion` handles model requests and declares the sampling capability.
Set `completion_tools=True` if the callback also supports
[sampling with tools](asking.md#sampling-with-tools).
See [Model completions](asking.md#completions-asking-the-clients-model).
`headers` adds headers to each request, for example a credential. See
[Sending credentials](auth.md#sending-credentials).

### Declaring extensions

`extensions` names the extensions that the client supports, each with its
settings. An empty mapping means no settings. On `2026-07-28` the client sends
the declaration with each request. On the older revisions, which have no
native extensions, the client sends nothing about them. The application code
is the same for each negotiated revision.

<!-- name: async test_client_extensions -->
```python
import json

from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Exchange, Registry
from aiohttp_tiny_mcp.testing import serving


class Nothing(BaseModel):
    pass


registry = Registry("demo", "1.0")


@registry.tool
async def declared(args: Nothing, ex: Exchange) -> str:
    """Return the extensions that the client declared."""
    return json.dumps(ex.call.client.capabilities.get("extensions", {}))


async with serving(registry) as url:
    async with Client(url, extensions={"io.modelcontextprotocol/skills": {}}) as client:
        await client.initialize()
        assert client.negotiated == "2026-07-28"
        result = await client.call_tool("declared", {})
        assert json.loads(result.content[0].text) == {"io.modelcontextprotocol/skills": {}}
```

The declaration states what the client supports. It does not check what the
server declares: read `capabilities.extensions` from the result of
`initialize()` before you call a method of an extension. `StdioClient` takes
the same argument.

## Calls

<!-- name: async test_client_calls; fixtures: serve -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

registry = Registry("demo", "1.0")


class Nothing(BaseModel):
    pass


class Ref(BaseModel):
    id: int


class Lang(BaseModel):
    language: str


@registry.tool
async def ping(args: Nothing) -> str:
    """Answer."""
    return "pong"


@registry.resource("config://app", mime_type="application/json")
async def config(args: Nothing) -> dict:
    """Configuration."""
    return {"debug": False}


@registry.resource("catalog://items/{id}", name="item")
async def item(args: Ref) -> str:
    """One item."""
    return f"item-{args.id}"


@registry.prompt
async def greet(args: Lang) -> str:
    """A greeting."""
    return f"Say hello in {args.language}."


url = await serve(registry)
async with Client(url, AdapterSet.default().by_version["2025-06-18"]) as client:
    await client.initialize()

    assert {tool.name for tool in await client.list_tools()} == {"ping"}
    assert (await client.call_tool("ping", {})).content[0].text == "pong"

    assert {r.uri for r in await client.list_resources()} == {"config://app"}
    assert "item-7" in (await client.read_resource("catalog://items/7")).contents[0].text

    assert {p.name for p in await client.list_prompts()} == {"greet"}
    prompt = await client.get_prompt("greet", {"language": "en"})
    assert "en" in prompt.messages[0].content.text
```

`listen` is covered in [Notifications](notifications.md#changes-to-what-the-server-offers),
`call_tool`'s question handling in [Asking the user](asking.md).

For a tool that can start a [task](tasks.md#use-one-client-on-all-revisions),
pass the reply to `client.task(reply)`. The result is a `ClientTask` or
`None` if the tool gave an immediate answer.

## Errors

A protocol-level failure raises `ClientError`, carrying the JSON-RPC code and
data. A tool that raised, or was called with bad arguments, does not: it comes
back as a result with `is_error` set, because the call reached the tool.

<!-- name: async test_client_errors; fixtures: serve -->
```python
import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

registry = Registry("demo", "1.0")


class Add(BaseModel):
    a: int
    b: int


@registry.tool
async def add(args: Add) -> int:
    """Add two integers."""
    return args.a + args.b


url = await serve(registry)
async with Client(url, AdapterSet.default().by_version["2026-07-28"]) as client:
    await client.initialize()

    # The tool was reached and the arguments were wrong.
    bad = await client.call_tool("add", {"a": "not a number"})
    assert bad.is_error is True

    # The tool does not exist, which is a protocol failure.
    with pytest.raises(ClientError):
        await client.call_tool("absent", {})
```

A reply that is not JSON at all raises `ClientError` too, naming the HTTP
status, the address and the start of the body: `404 Not Found from
https://example.test/mcp is not an MCP reply: Not Found`. That is what a
mistyped address, a proxy error page and a gateway timeout look like, and
`error.data["status"]` carries the status for a caller that branches on it. The
address is named without its query, because a query may carry a credential and
an exception message travels into logs.

## Several servers

One `Client` serves one server. To use several servers, open one client for
each, and keep the clients in a `contextlib.AsyncExitStack`.

The application gives each client a label. The server cannot do it: two
connections to the same server with different credentials get the same
`serverInfo` and the same tool names. The label makes each tool name unique.

The clients can share one `aiohttp.ClientSession`. Each `Client` keeps its
own MCP session and its own headers, so the credentials do not mix:

<!-- name: async test_client_several_servers; fixtures: serve -->
```python
from contextlib import AsyncExitStack

import aiohttp
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Registry
from aiohttp_tiny_mcp.auth import Authorization, Principal, StaticVerifier

tokens = {"work-token": Principal(subject="work"), "home-token": Principal(subject="home")}
registry = Registry(
    "notes",
    "1.0",
    auth=Authorization(verifier=StaticVerifier(tokens), resource="https://mcp.example.com/mcp"),
)


class Nothing(BaseModel):
    pass


@registry.tool
async def whoami(args: Nothing, principal: Principal) -> str:
    """Name the account of the caller."""
    return principal.subject


url = await serve(registry)
async with AsyncExitStack() as stack:
    http_session = await stack.enter_async_context(aiohttp.ClientSession())

    clients: dict[str, Client] = {}
    for label, token in {"work": "work-token", "home": "home-token"}.items():
        headers = {"Authorization": f"Bearer {token}"}
        client = Client(url, session=http_session, headers=headers)
        clients[label] = await stack.enter_async_context(client)
        await clients[label].initialize()

    tools = {}
    for label, client in clients.items():
        for tool in await client.list_tools():
            tools[f"{label}_{tool.name}"] = (client, tool.name)

    client, name = tools["home_whoami"]
    result = await client.call_tool(name, {})

assert sorted(tools) == ["home_whoami", "work_whoami"]
assert result.content[0].text == "home"
```

Give `call_tool` the name that the server uses, not the label. The client
finds the definition of the tool by that name.

A `Client` does not close a `ClientSession` that it got from the caller. A
shared `ClientSession` also shares its cookie jar, so do not share it between
credentials of a server that keeps them in cookies.

## Over stdio

`StdioClient.spawn` starts a subprocess and talks to its standard input and
output. Its standard error is left alone, so the server's own logging does not
collide with the protocol stream.

The response line limit defaults to 1 MiB. Pass `limit=...` to `spawn` to
change it, for example `limit=4 * 1024 * 1024` for 4 MiB. A response that
exceeds this limit raises `ValueError`. If you supply a reader directly to
`StdioClient`, configure the limit on that reader instead.

Given a server written as in [stdio](../deployment/transports.md#stdio), this
is the whole of a client for it:

<!-- name: async test_client_stdio; fixtures: __name__, stdio_server -->
```python
import asyncio
import sys

from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.client.stdio import StdioClient


async def main(script: str):
    adapter = AdapterSet.default().by_version["2026-07-28"]
    async with StdioClient.spawn(sys.executable, script, adapter=adapter) as client:
        await client.initialize()
        result = await client.call_tool("add", {"a": 2, "b": 3})
        print(result.content[0].text)
        return result


if __name__ == "__main__":
    asyncio.run(main("server.py"))
```

Run against the server this page's tests build, it answers `5`:

<!-- name: async test_client_stdio -->
```python
result = await main(stdio_server)
assert result.content[0].text == "5"
```

Everything above works there except `listen` on a revision that reads
notifications on a separate stream: stdio has only one channel, and the client
says so rather than pretending. See [Transports](../deployment/transports.md).
