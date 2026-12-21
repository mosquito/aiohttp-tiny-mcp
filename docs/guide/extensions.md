# Extensions and skills

Use `Extension` to bundle custom request methods, capability settings,
resources, and tools. Install it with `registry.extension(extension)` before
serving requests. The same registration works over Streamable HTTP and stdio.

A method is callable by its name on each revision, and `server/discover`
advertises the extension on MCP `2026-07-28`. A resource keeps its declared
address for each client. A tool is for a client that cannot call the methods.

See [Extensions for each client](extension-compatibility.md) for the rule that
selects the tools, and for the `extensions` option of a connection.

[Code Mode](code-mode.md) is a bundled extension. It runs one sandboxed Python
program that calls the registered tools.

## Declare an extension

Handlers receive validated Pydantic arguments and can request dependencies,
including `Exchange`, as tools do. Return a result object, not a tool result.

<!-- name: async test_extension -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Extension, Registry
from aiohttp_tiny_mcp.testing import connect


class Lookup(BaseModel):
    name: str


extension = Extension("example.org/catalog", capabilities={"lookup": True})


@extension.method("catalog/lookup")
async def lookup(args: Lookup) -> dict:
    return {"entry": {"name": args.name}}


registry = Registry("catalog", "1.0")
registry.extension(extension)

async with connect(registry, adapter="2026-07-28") as client:
    discovery = await client.initialize()
    assert discovery["capabilities"]["extensions"]["example.org/catalog"] == {"lookup": True}
    result = await client.request_method("catalog/lookup", {"name": "deploy"})
    assert result["entry"] == {"name": "deploy"}
    assert result["resultType"] == "complete"
```

`extension.method("catalog/lookup", lookup)` is the equivalent direct call.
A client states the extensions that it supports with
[`Client(extensions=...)`](client.md#declaring-extensions).
Register dependency providers before installing the extension. Installation
rejects duplicate identifiers, conflicting methods or resources, missing
providers, and attempts to replace base protocol methods. It checks all
declarations before changing the registry.

Configure the extension before installation. Each registry takes a snapshot
of its declarations, so one extension can be installed in several registries.
Without `min_revision`, the extension serves each revision. A value hides its
methods, its tools and its capability declaration from earlier revisions.

## Results and errors

Return a dictionary, a Pydantic model, or a subclass of
`aiohttp_tiny_mcp.protocol.models.ResultModel`. For cacheable methods, subclass
`CacheableResult`; the adapter supplies `ttlMs: 0` and `cacheScope: "private"`
unless the handler sets them. The adapter also supplies `resultType` and server
identity metadata.

Invalid handler arguments produce JSON-RPC error `-32602`. To report a specific
protocol failure, raise `Rejected(Failure(...))` from `aiohttp_tiny_mcp.protocol.core`.
Unexpected exceptions produce `-32603`. An extension request needs an id.

The argument model receives method fields, including `inputResponses` and
`requestState`. Read protocol metadata through `Exchange` and the restored
state on a retry through `Exchange.state`.

Use an injected `Principal` for [method-specific authorization](auth.md#handler-permissions).

## Receive a notification

Register a handler before you install the extension. The handler receives
validated arguments and can use the same dependencies as a request handler.

```{code-block} python
received = set()


class Receipt(BaseModel):
    number: int


@extension.on_notification("notifications/catalog/ack")
async def acknowledge(args: Receipt) -> None:
    received.add(args.number)
```

Send the notification with
`await client.notify("notifications/catalog/ack", {"number": 7})`.
The server sends no JSON-RPC reply, even for invalid arguments. Use a request
if the client needs confirmation. Use `extension.notification()` to declare
broadcasts from the server.

## Bundle resources

Register fixed resources or URI templates with `extension.resource()`. It takes
the arguments of `registry.resource()`. Each client on each revision gets the
resource with the address that you declare.

<!-- name: async test_extension_resources -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Extension, Registry
from aiohttp_tiny_mcp.testing import connect


class Nothing(BaseModel):
    pass


extension = Extension("example.org/manual")


@extension.resource("manual://start.md", mime_type="text/markdown")
async def start(args: Nothing) -> str:
    return "# Start\nCall the existing deployment tool.\n"


registry = Registry("manual", "1.0")
registry.extension(extension)

for revision in ("2026-07-28", "2025-11-25", "2024-11-05"):
    async with connect(registry, adapter=revision) as client:
        assert [item.uri for item in await client.list_resources()] == ["manual://start.md"]
        resource = await client.read_resource("manual://start.md")
        assert resource.contents[0].text.startswith("# Start")
```

## Call a method on an older revision

A method needs no second declaration for an older revision. A client that is
written as code sends the same request on each revision. The same handler
runs, with argument validation and dependency injection.

<!-- name: async test_extension_method_on_each_revision -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Extension, Registry
from aiohttp_tiny_mcp.testing import connect


class Lookup(BaseModel):
    name: str


extension = Extension("example.org/catalog")


@extension.method("catalog/lookup")
async def lookup(args: Lookup) -> dict:
    return {"entry": {"name": args.name}}


registry = Registry("catalog", "1")
registry.extension(extension)

async with connect(registry, adapter="2025-11-25") as client:
    result = await client.request_method("catalog/lookup", {"name": "deploy"})
    assert result["entry"]["name"] == "deploy"
```

An older revision cannot declare an extension in its handshake. The client
learns the method names from the documentation of the server.

## Give tools to a host with a model

A host with a model sends only the methods of its revision, thus the model
cannot call `catalog/lookup`. Declare a tool for it with `extension.tool()`,
which takes the arguments of `registry.tool()`:

<!-- name: async test_extension_method_on_each_revision -->
```python
@extension.tool(name="catalog_lookup")
async def lookup_tool(args: Lookup) -> dict:
    """Find one entry of the catalog by its name."""
    return await lookup(args)


with_tool = Registry("catalog", "1")
with_tool.extension(extension)

async with connect(with_tool, adapter="2025-11-25") as client:
    assert "catalog_lookup" in {tool.name for tool in await client.list_tools()}
    found = await client.call_tool("catalog_lookup", {"name": "deploy"})
    assert found.structured_content == {"entry": {"name": "deploy"}}
```

A revision without native extensions always shows the tool. On `2026-07-28`
the tool is shown to a client that did not declare the extension. See
[Tools for a client without the methods](extension-compatibility.md#tools-for-a-client-without-the-methods).

## Load skills from a directory

Install the optional YAML dependency:

```bash
uv add 'aiohttp-tiny-mcp[skills]'
```

Use a directory containing one skill or a tree of skills:

```text
skills/deploy/SKILL.md
skills/deploy/references/deployment.md
skills/deploy/scripts/deploy.py
```

Create the files, then pass their root to `Skills.from_directory()`. This example
uses pytest's `tmp_path`; an application can pass `"skills"` instead.

<!-- name: async test_extension_skills; fixtures: tmp_path -->
```python
from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.extensions.skills import Skills
from aiohttp_tiny_mcp.testing import connect

directory = tmp_path / "skills" / "deploy"
directory.mkdir(parents=True)
(directory / "SKILL.md").write_text(
    "---\nname: deploy\ndescription: Deploy the application and verify its health.\n"
    "---\nUse the deployment tool, then check its health result.\n",
    encoding="utf-8",
)

registry = Registry("deployment", "1.0", page_size=1)
registry.extension(Skills.from_directory(tmp_path / "skills"))

async with connect(registry, adapter="2026-07-28") as client:
    discovered = await client.initialize()
    assert "io.modelcontextprotocol/skills" in discovered["capabilities"]["extensions"]
    listing = await client.request_method("skills/list")
    skill = listing["skills"][0]
    assert skill["uri"] == "skill://deploy/SKILL.md"
    detail = await client.request_method("skills/get", {"uri": skill["uri"]})
    assert detail["skill"] == skill
    content = await client.read_resource(skill["uri"])
    assert content.contents[0].text.startswith("---\n")
```

The loader implements the
[MCP Skills extension](https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/stable/skills.mdx).
It preserves JSON-compatible frontmatter fields and publishes a complete file
manifest with SHA-256 digests and byte sizes. Nested skills have separate entries;
their files also belong to the enclosing skill's manifest. `page_size` controls
`skills/list` pagination and defaults to 100. Pass `nextCursor` back as `cursor`.

Files are read once at startup. Resource reads and digests use the same bytes,
including line endings. UTF-8 files use text contents; other files use base64
blob contents. Recreate the extension and registry to publish changed files.
The loader rejects symlinks, special files, invalid frontmatter, and skills
exceeding 512 files or 16 MiB. Only files inside discovered skill directories
are published, including hidden files.

The loader also publishes ordinary resources, for a client that does not use
the extension methods:

| Address | Content | Listed in |
| --- | --- | --- |
| `skills://list` | All skills: the frontmatter and the addresses of each | `resources/list` |
| `skill://deploy` | One skill: the frontmatter and its files with address, size and digest | `resources/list`, with the name and the description of the skill |
| `skill://deploy/{+path}` | One file of the skill, such as `skill://deploy/SKILL.md` | `resources/templates/list` |

The two listings are JSON. `skills://list` and the JSON content of a skill
root are conventions of this package; the file addresses come from the Skills
specification. Automatic skill loading depends on the client.

The loader advertises `directoryRead: true`. Call
`await client.request_method("resources/directory/read", {"uri": "skill://deploy"})`
to list the direct children in `resources`. Use a directory URI without a final
slash. For each child with `mimeType: "inode/directory"`, call the method again
with that child's URI. The same snapshot and `page_size` apply. To get the next
page, pass `nextCursor` as `cursor` with the same URI.

Serving a script publishes its contents. It never executes it. Keep server-side
actions in existing MCP tools and let the client decide how to load instructions.

## List skills on older MCP revisions

An older revision has the same resources. A client reads `skills://list`,
selects a skill by its description, reads the root of that skill, and then
reads the files. A client that is written as code can also call `skills/list`
and `skills/get` by name. Continue the directory example above:

<!-- name: async test_extension_skills -->
```python
import json

for revision in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
    async with connect(registry, adapter=revision) as client:
        listed = {item.uri: item for item in await client.list_resources()}
        assert set(listed) == {"skills://list", "skill://deploy"}
        assert listed["skill://deploy"].description.startswith("Deploy the application")

        catalogue = json.loads((await client.read_resource("skills://list")).contents[0].text)
        (entry,) = catalogue["skills"]
        assert entry["frontmatter"]["name"] == "deploy"
        assert entry["root"] == "skill://deploy"

        root = json.loads((await client.read_resource(entry["root"])).contents[0].text)
        assert [file["uri"] for file in root["resources"]] == ["skill://deploy/SKILL.md"]
        document = await client.read_resource(entry["uri"])
        assert "name: deploy" in document.contents[0].text

        page = await client.request_method("skills/list")
        assert page["skills"][0]["uri"] == entry["uri"]
```

In the [console](console.md#extensions-and-skills), an older revision shows
these resources under **Resources** and **Resource templates**. It has no
**Extensions** or **Skills** group.

## Broadcasts

A server that learns something every client should hear -- a task closed, a
note edited, by someone else -- sends it once with `registry.broadcast`. Only
methods an extension declared may be sent, so a client can learn them from the
extension's capability block and ask for the ones it wants.

<!-- name: async test_extension_broadcast; fixtures: serve -->
```python
import asyncio

from aiohttp_tiny_mcp import Client, Extension, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

TASK_CHANGED = "notifications/backlog/task"

registry = Registry("backlog", "1.0")
registry.extension(Extension("example.org/backlog", notifications=[TASK_CHANGED]))

url = await serve(registry)
async with Client(url, AdapterSet.default().by_version["2026-07-28"]) as client:
    discovery = await client.initialize()
    block = discovery["capabilities"]["extensions"]["example.org/backlog"]
    assert block["notifications"] == {TASK_CHANGED: None}

    stream = client.listen(methods=[TASK_CHANGED])
    heard = asyncio.ensure_future(stream.__anext__())
    while not client.accepted:  # the server has taken its place on the topic
        await asyncio.sleep(0.01)
    assert client.accepted == {"methods": [TASK_CHANGED]}

    await registry.broadcast(TASK_CHANGED, {"id": 12, "status": "done"})
    change = await heard
    await stream.aclose()

assert change["method"] == TASK_CHANGED
assert change["params"]["id"] == 12
```

`broadcast` returns the hub id the event was stored under, and raises
`ValueError` for a method no installed extension declared. Names must start
with `notifications/` and may not be one the protocol owns, such as
`notifications/tools/list_changed`.

### Multicast: the topics of one method

A server with many projects, rooms, or documents does not want every
listener to hear about all of them. Declare the method with the params field
that carries its topic, and a listener names the topics it wants. The event
itself does not change: the topic is a field the notification carries anyway.

<!-- name: async test_extension_multicast; fixtures: serve -->
```python
import asyncio

from aiohttp_tiny_mcp import Client, Extension, MethodFilter, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

TASK_CHANGED = "notifications/backlog/task"

registry = Registry("backlog", "1.0")
registry.extension(Extension("example.org/backlog", notifications={TASK_CHANGED: "project"}))


async def watch(client, methods, count):
    """The ids of the first `count` events this listener is sent."""
    heard = []
    stream = client.listen(methods=methods)
    async for change in stream:
        heard.append(change["params"]["id"])
        if len(heard) == count:
            break
    await stream.aclose()
    return heard


url = await serve(registry)
adapter = AdapterSet.default().by_version["2026-07-28"]
async with Client(url, adapter) as one, Client(url, adapter) as every:
    only_one = asyncio.ensure_future(
        watch(one, [MethodFilter(method=TASK_CHANGED, topics=["one"])], 1)
    )
    all_of_them = asyncio.ensure_future(watch(every, [TASK_CHANGED], 2))
    while not (one.accepted and every.accepted):
        await asyncio.sleep(0.01)
    assert one.accepted == {"methods": [{"method": TASK_CHANGED, "topics": ["one"]}]}

    await registry.broadcast(TASK_CHANGED, {"id": 1, "project": "other"})
    await registry.broadcast(TASK_CHANGED, {"id": 2, "project": "one"})
    assert await only_one == [2]
    assert await all_of_them == [1, 2]
```

A declaration is a mapping from method to topic field; `None`, or the plain
list form above, keeps a method a broadcast that every listener of it gets.
`broadcast` of a multicast without its topic field, or with one that is not a
string, raises `ValueError` and sends nothing. A bare method name in `methods`
asks for every topic and outranks a filter for the same method; filters for
one method merge their topics; a filter on a plain broadcast keeps the method
and drops the topics, as the acknowledgment shows. Older revisions get every
topic: their stream cannot choose.

The capability block carries the same mapping under `notifications`, so a
client can see which field to filter on.

### A listen key: the extension selects the topics

A multicast is open: each listener gets each topic that it names. When the
extension must decide which topics a listener can get, declare the method
with a listen key. The listener then sends its topics below that key in
`subscriptions/listen`, and `accept` returns the topics that this listener
gets. The acknowledgement carries them below the same key.

<!-- name: async test_extension_listen_key; fixtures: serve -->
```python
import asyncio

from aiohttp_tiny_mcp import Client, Exchange, Extension, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

MESSAGE = "notifications/chat/message"


async def rooms_of_the_caller(rooms: list[str], ex: Exchange) -> list[str]:
    """Keep the rooms that this caller can read."""
    return [room for room in rooms if not room.startswith("private-")]


chat = Extension("example.org/chat")
chat.notification(MESSAGE, topic="room", listen="rooms", accept=rooms_of_the_caller)

registry = Registry("chat", "1.0")
registry.extension(chat)

url = await serve(registry)
adapter = AdapterSet.default().by_version["2026-07-28"]
async with Client(url, adapter) as client:
    stream = client.listen(extra={"rooms": ["general", "private-board"]})
    reading = asyncio.ensure_future(stream.__anext__())
    while not client.accepted:
        await asyncio.sleep(0.01)
    assert client.accepted == {"rooms": ["general"]}

    await registry.broadcast(MESSAGE, {"room": "private-board", "text": "secret"})
    await registry.broadcast(MESSAGE, {"room": "general", "text": "hello"})
    change = await reading
    await stream.aclose()

assert change["params"]["text"] == "hello"
```

`accept` can raise `Rejected` to refuse the request. A method with a listen
key is available through that key only: its name in `methods` is dropped, the
capability block does not list it, and the streams of the older revisions do
not carry it. The [Tasks extension](tasks.md) declares `taskIds` in this way.

On `2026-07-28` a `subscriptions/listen` request names the broadcasts it wants
in `methods`; the acknowledgment echoes the ones the server declares, and the
rest are dropped. Older revisions cannot choose: their `GET` stream, and the
per-client stream of the 2024-11-05 transport, carry every declared broadcast. On every
revision a broadcast arrives as an ordinary notification, so
`on_notification` and `listen` see it the same way they see a list change.

The event goes through the hub, so it reaches a listener served by another
worker, and a legacy stream that reconnects with `Last-Event-ID` is replayed
what it missed. See [Notifications](notifications.md) for the delivery rules
the broadcasts share with list changes.

## Dynamic skills

`Skills.from_directory()` reads files once. For instructions generated on each
request, use async `Extension` handlers instead. See
[Dynamic skills](dynamic-skills.md) for a complete example, cache settings,
and the limits of changing the catalog at runtime.

## What the generic API provides

`Extension` provides capability advertisement, method dispatch, Pydantic argument
validation, dependency injection, and the registration of resources and tools.
On older revisions, the viewer displays the resources and the tools without
interpreting them as extensions.

Tasks have their own implementation; see [Tasks](tasks.md). For the other
extensions, registering an identifier does not implement the behavior:

| Extension | Additional work required |
| --- | --- |
| [Apps](https://modelcontextprotocol.io/extensions/apps/overview) | HTML resources, tool UI metadata, CSP, and a host bridge. The viewer does not implement an Apps iframe host; the tool decorator has no `_meta` registration option. |
| [OAuth Client Credentials](https://modelcontextprotocol.io/extensions/auth/oauth-client-credentials) | An authorization server, client registration, token acquisition/renewal, and token validation. The library's HTTP authorization hooks do not implement the grant. |
| [Enterprise-Managed Authorization](https://modelcontextprotocol.io/extensions/auth/enterprise-managed-authorization) | IdP trust, ID-JAG issuance/exchange, identity mapping, and policy enforcement. Capability declarations do not perform those flows. |

For the library's endpoint authentication API, see the
[authentication guide](auth.md). Advertising an OAuth extension does not
configure an authentication policy.

Use `Exchange` to inspect client capabilities and request metadata. Method
argument models can declare `inputResponses` and other extension-specific fields. The viewer does not declare Tasks, Apps, or
enterprise authentication support merely because the server advertises them.
