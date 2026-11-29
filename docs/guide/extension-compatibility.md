# Extensions for each client

An application registers an `Extension` one time. The extension has three
parts, and each part reaches a client in its own way:

| Part | How a client uses it | Which clients |
| --- | --- | --- |
| Methods | A JSON-RPC request with the name of the method | A client written as code, on each revision |
| Resources | `resources/list` and `resources/read`, with the declared address | Each client |
| Tools | `tools/list` and `tools/call` | A client that cannot call the methods |

There is no automatic conversion between the parts. The author of the
extension decides which operations a host with a model gets, and declares them
as resources or tools.

## Methods on each revision

A method is callable by its name on each revision. The request and the result
have the same shape everywhere.

<!-- name: async test_extension_forms -->
```python
from pydantic import BaseModel

from aiohttp_tiny_mcp import Extension, Hint, Registry
from aiohttp_tiny_mcp.testing import connect


class JobRef(BaseModel):
    job: str


class Nothing(BaseModel):
    pass


jobs = Extension("example.org/jobs")


@jobs.method("jobs/status")
async def status(args: JobRef) -> dict:
    return {"job": args.job, "state": "done"}


@jobs.resource("jobs://queue", mime_type="text/plain")
async def queue(args: Nothing) -> str:
    return "empty"


@jobs.tool(name="jobs_status", annotations=Hint.READ_ONLY)
async def status_tool(args: JobRef) -> dict:
    """Get the state of a job."""
    return await status(args)


registry = Registry("jobs", "1.0")
registry.extension(jobs)

for revision in ("2026-07-28", "2025-11-25", "2025-03-26"):
    async with connect(registry, adapter=revision) as client:
        result = await client.request_method("jobs/status", {"job": "a"})
        assert result["state"] == "done"
```

Only `2026-07-28` has a place to declare an extension: `server/discover`
lists it under `capabilities.extensions`. An older revision has no such
field, thus a client of that revision learns the method names from the
documentation of the server.

A host with a model sends only the methods of its revision. The model in it
cannot send a custom request. For that host, declare resources or tools.

## Resources keep their addresses

A resource of an extension is an ordinary resource. Each client on each
revision lists it and reads it with the address that the extension declared.

<!-- name: async test_extension_forms -->
```python
async with connect(registry, adapter="2025-11-25") as client:
    assert [item.uri for item in await client.list_resources()] == ["jobs://queue"]
    assert (await client.read_resource("jobs://queue")).contents[0].text == "empty"
```

A client that has only tools reads the same addresses through the
[resource tools](resources.md#access-through-tools).

## Tools for a client without the methods

`extension.tool()` takes the arguments of `registry.tool()`. The registry
reserves the name when it installs the extension. The package makes no link
between a method and a tool: declare the operations that a model needs, with
names and descriptions for a model.

A request gets the tools of an extension by this rule:

| Request | Tools of the extension |
| --- | --- |
| A revision with a handshake | shown |
| `2026-07-28`, the client declares this extension | hidden |
| `2026-07-28`, no declaration | shown |
| `2026-07-28` with `?extensions=core` | shown |
| `2026-07-28` with `?extensions=native` | hidden |

<!-- name: async test_extension_forms; fixtures: serve -->
```python
from aiohttp_tiny_mcp import Client
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

url = await serve(registry)
modern = AdapterSet.default().by_version["2026-07-28"]


async def tool_names(address: str, **settings) -> set[str]:
    async with Client(address, modern, **settings) as client:
        return {tool.name for tool in await client.list_tools()}


declared = {"extensions": {"example.org/jobs": {}}}
assert await tool_names(url) == {"jobs_status"}
assert await tool_names(url, **declared) == set()
assert await tool_names(url + "?extensions=core", **declared) == {"jobs_status"}
assert await tool_names(url + "?extensions=native") == set()

older = AdapterSet.default().by_version["2025-11-25"]
async with Client(url, older) as client:
    await client.initialize()
    result = await client.call_tool("jobs_status", {"job": "b"})
    assert result.structured_content == {"job": "b", "state": "done"}
```

The rule applies to each extension separately. A client that declares one
extension still gets the tools of the other extensions.

## The `extensions` option

The option of the connection selects the form on `2026-07-28`:

| Endpoint query | Declaration in `server/discover` | Native results | Tools of the extensions |
| --- | --- | --- | --- |
| No `extensions` parameter | yes | by the declaration of the client | when the client did not declare |
| `?extensions=native` | yes | by the declaration of the client | no |
| `?extensions=core` | no | no | yes |

With `core`, the server treats the client as a client without extensions, as
on an older revision: `server/discover` declares no extension, and the client
gets the resources and the tools. A method stays callable by its name.

An unknown value returns HTTP 400. The option has no effect on an older
revision. Over stdio, pass `extensions="core"` or `extensions="native"` to
[the launch function](../deployment/transports.md#stdio).

The tool list on `2026-07-28` depends on the declarations of the client. When
an installed extension has tools, `tools/list` carries `ttlMs: 0` and
`cacheScope: "private"`.

## Limit an extension to newer revisions

`Extension(name, min_revision="2026-07-28")` hides the methods and the tools
of the extension from a client of an earlier revision. Without `min_revision`,
the extension serves each revision.
