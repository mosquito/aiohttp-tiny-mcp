"""An extension reaches each client: methods by name, resources by address, tools by rule."""

from __future__ import annotations

import sys

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Extension, Hint, Registry
from aiohttp_tiny_mcp.client.stdio import StdioClient
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.testing import every_revision, pick, serving

pytestmark = pytest.mark.timeout(10)

MODERN = "2026-07-28"
ALL = [adapter.version for adapter in AdapterSet.default().adapters]
# The revisions that the HTTP client speaks over Streamable HTTP.
OVER_HTTP = [version for version in ALL if version != "2024-11-05"]
OLDER = [version for version in OVER_HTTP if version != MODERN]
JOBS = "example.org/jobs"


class JobRef(BaseModel):
    job: str


class Nothing(BaseModel):
    pass


def jobs_extension(**settings) -> Extension:
    extension = Extension(JOBS, **settings)

    @extension.method("jobs/status")
    async def status(args: JobRef) -> dict:
        return {"job": args.job, "state": "done"}

    @extension.resource("jobs://queue", mime_type="text/plain")
    async def queue(args: Nothing) -> str:
        return "empty"

    @extension.resource("jobs://logs/{job}")
    async def logs(args: JobRef) -> str:
        return f"log of {args.job}"

    @extension.tool(name="jobs_status", annotations=Hint.READ_ONLY)
    async def status_tool(args: JobRef) -> dict:
        """Get the state of a job."""
        return await status(args)

    return extension


def registry(**settings) -> Registry:
    built = Registry("jobs", "1")
    built.extension(jobs_extension(**settings))

    @built.tool
    async def plain(args: Nothing) -> str:
        return "done"

    return built


async def opened(url: str, version: str, **settings) -> Client:
    client = Client(url, pick(version), **settings)
    await client.__aenter__()
    if version != MODERN:
        await client.initialize()
    return client


# --- Methods ----------------------------------------------------------------


async def test_a_method_is_callable_by_its_name_on_each_revision():
    async def call(client):
        return await client.request_method("jobs/status", {"job": "a"})

    seen = await every_revision(registry(), call)
    assert set(seen) == set(ALL)
    for version, result in seen.items():
        assert result["job"] == "a", version
        assert result["state"] == "done", version


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_a_method_is_callable_over_http_on_each_revision(version):
    async with serving(registry()) as url:
        client = await opened(url, version)
        try:
            result = await client.request_method("jobs/status", {"job": "b"})
            assert (result["job"], result["state"]) == ("b", "done")
            with pytest.raises(ClientError) as invalid:
                await client.request_method("jobs/status", {})
            assert invalid.value.code == -32602
            with pytest.raises(ClientError) as unknown:
                await client.request_method("jobs/missing", {})
            assert unknown.value.code == -32601
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_a_lower_limit_hides_the_extension_from_an_older_revision(version):
    async with serving(registry(min_revision=MODERN)) as url:
        client = await opened(url, version)
        try:
            names = {tool.name for tool in await client.list_tools()}
            if version == MODERN:
                assert (await client.request_method("jobs/status", {"job": "c"}))["job"] == "c"
                assert "jobs_status" in names
            else:
                with pytest.raises(ClientError) as unknown:
                    await client.request_method("jobs/status", {"job": "c"})
                assert unknown.value.code == -32601
                assert "jobs_status" not in names
                with pytest.raises(ClientError, match="unknown tool"):
                    await client.call_tool("jobs_status", {"job": "c"})
        finally:
            await client.__aexit__(None, None, None)


async def test_only_a_revision_with_native_extensions_declares_the_extension():
    async with serving(registry()) as url:
        modern = await opened(url, MODERN)
        try:
            found = await modern.request_method("server/discover")
            assert found["capabilities"]["extensions"] == {JOBS: {}}
        finally:
            await modern.__aexit__(None, None, None)
        async with Client(url, pick("2025-11-25")) as older:
            handshake = await older.initialize()
            assert "extensions" not in handshake["capabilities"]


@pytest.mark.parametrize(
    ("option", "declared"),
    [("", True), ("?extensions=native", True), ("?extensions=core", False)],
)
async def test_the_core_option_removes_the_declaration(option, declared):
    async with serving(registry()) as url:
        client = await opened(url + option, MODERN, extensions={JOBS: {}})
        try:
            found = await client.request_method("server/discover")
            assert ("extensions" in found["capabilities"]) is declared
            # A method stays callable by its name in each form.
            assert (await client.request_method("jobs/status", {"job": "g"}))["job"] == "g"
        finally:
            await client.__aexit__(None, None, None)


async def test_a_server_with_extension_tools_only_declares_tools():
    built = Registry("jobs", "1")
    built.extension(jobs_extension())
    async with serving(built) as url:
        for option, shown in (
            ("", True),
            ("?extensions=core", True),
            ("?extensions=native", False),
        ):
            client = await opened(url + option, MODERN)
            try:
                found = await client.request_method("server/discover")
                assert ("tools" in found["capabilities"]) is shown, option
            finally:
                await client.__aexit__(None, None, None)
        async with Client(url, pick("2025-11-25")) as older:
            assert "tools" in (await older.initialize())["capabilities"]


# --- Resources --------------------------------------------------------------


@pytest.mark.parametrize("version", OVER_HTTP)
@pytest.mark.parametrize("option", ["", "?extensions=native", "?extensions=core"])
async def test_each_client_gets_the_resources_with_their_declared_addresses(version, option):
    async with serving(registry()) as url:
        client = await opened(url + option, version)
        try:
            assert [item.uri for item in await client.list_resources()] == ["jobs://queue"]
            templates = [item.uri_template for item in await client.list_resource_templates()]
            assert templates == ["jobs://logs/{job}"]
            assert (await client.read_resource("jobs://queue")).contents[0].text == "empty"
            read = await client.read_resource("jobs://logs/a")
            assert read.contents[0].text == "log of a"
            assert read.contents[0].uri == "jobs://logs/a"
        finally:
            await client.__aexit__(None, None, None)


async def test_the_resource_tools_list_the_declared_addresses():
    import json

    async with serving(registry()) as url:
        client = await opened(url + "?resources=tool", "2025-11-25")
        try:
            listed = await client.call_tool("mcp_resources_list", {})
            items = json.loads(listed.content[0].text)["items"]
            assert [item.get("uri") or item.get("uriTemplate") for item in items] == [
                "jobs://queue",
                "jobs://logs/{job}",
            ]
        finally:
            await client.__aexit__(None, None, None)


# --- Tools ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("option", "declared", "shown"),
    [
        ("", False, True),
        ("", True, False),
        ("?extensions=core", False, True),
        ("?extensions=core", True, True),
        ("?extensions=native", False, False),
        ("?extensions=native", True, False),
    ],
)
async def test_the_option_and_the_declaration_select_the_tools(option, declared, shown):
    settings = {"extensions": {JOBS: {}}} if declared else {}
    async with serving(registry()) as url:
        client = await opened(url + option, MODERN, **settings)
        try:
            names = {tool.name for tool in await client.list_tools()}
            assert ("jobs_status" in names) is shown
            assert "plain" in names
            if shown:
                result = await client.call_tool("jobs_status", {"job": "d"})
                assert result.structured_content == {"job": "d", "state": "done"}
            else:
                with pytest.raises(ClientError, match="unknown tool: jobs_status"):
                    await client.call_tool("jobs_status", {"job": "d"})
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", OLDER)
@pytest.mark.parametrize("option", ["", "?extensions=native", "?extensions=core"])
async def test_an_older_revision_always_gets_the_tools(version, option):
    async with serving(registry()) as url:
        client = await opened(url + option, version, extensions={JOBS: {}})
        try:
            tools = {tool.name: tool for tool in await client.list_tools()}
            assert tools["jobs_status"].description == "Get the state of a job."
            assert tools["jobs_status"].annotations == {"readOnlyHint": True}
            result = await client.call_tool("jobs_status", {"job": "e"})
            assert '"state": "done"' in result.content[0].text
        finally:
            await client.__aexit__(None, None, None)


async def test_each_revision_gets_the_tools_in_memory():
    async def call(client):
        return await client.call_tool("jobs_status", {"job": "f"})

    seen = await every_revision(registry(), call)
    assert set(seen) == set(ALL)
    for version, result in seen.items():
        assert '"job": "f"' in result.content[0].text, version


async def test_the_declaration_of_a_different_extension_does_not_hide_the_tools():
    async with serving(registry()) as url:
        client = await opened(url, MODERN, extensions={"example.org/other": {}})
        try:
            assert "jobs_status" in {tool.name for tool in await client.list_tools()}
        finally:
            await client.__aexit__(None, None, None)


async def test_a_tool_list_that_depends_on_the_client_is_not_cached():
    async with serving(registry()) as url:
        client = await opened(url, MODERN)
        try:
            listed = await client.request_method("tools/list")
            assert (listed["ttlMs"], listed["cacheScope"]) == (0, "private")
        finally:
            await client.__aexit__(None, None, None)

    plain = Registry("plain", "1")
    without = Extension("example.org/notes")

    @without.method("notes/count")
    async def count(args: Nothing) -> dict:
        return {"count": 0}

    plain.extension(without)
    from aiohttp_tiny_mcp.server.caching import CacheHint

    plain.cache_hints = {"tools/list": CacheHint(cache_ttl=60, scope="public")}
    async with serving(plain) as url:
        client = await opened(url, MODERN)
        try:
            listed = await client.request_method("tools/list")
            assert (listed["ttlMs"], listed["cacheScope"]) == (60_000, "public")
        finally:
            await client.__aexit__(None, None, None)


async def test_an_unknown_value_of_the_option_is_refused():
    async with serving(registry()) as url:
        client = await opened(url + "?extensions=bogus", MODERN)
        try:
            with pytest.raises(ClientError):
                await client.request_method("tools/list")
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize(
    ("extensions", "shown"), [(None, False), ("native", False), ("core", True)]
)
async def test_run_stdio_takes_the_option(tmp_path, extensions, shown):
    script = tmp_path / "stdio_forms.py"
    script.write_text(
        f"""import asyncio
from pydantic import BaseModel
from aiohttp_tiny_mcp import Extension, Registry, run_stdio

class JobRef(BaseModel):
    job: str

extension = Extension("{JOBS}")

@extension.tool(name="jobs_status")
async def status(args: JobRef) -> str:
    return args.job

registry = Registry("jobs", "1")
registry.extension(extension)
asyncio.run(run_stdio(registry, extensions={extensions!r}))
"""
    )
    async with StdioClient.spawn(
        sys.executable, str(script), adapter=pick(MODERN), extensions={JOBS: {}}
    ) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert ("jobs_status" in names) is shown


# --- Registration -----------------------------------------------------------


async def handler(args: Nothing) -> str:
    return "mine"


def test_the_name_of_an_extension_tool_is_reserved():
    first = Registry("jobs", "1")
    first.extension(jobs_extension())
    with pytest.raises(ValueError, match="duplicate tool: jobs_status"):
        first.tool(handler, name="jobs_status")

    second = Registry("jobs", "1")
    second.tool(handler, name="jobs_status")
    with pytest.raises(ValueError, match="duplicate tool: jobs_status"):
        second.extension(jobs_extension())
    assert JOBS not in second.extensions
    assert "jobs://queue" not in second.resources_fixed


def test_two_extensions_cannot_declare_the_same_tool():
    built = Registry("jobs", "1")
    built.extension(jobs_extension())
    other = Extension("example.org/other")
    other.tool(handler, name="jobs_status")
    with pytest.raises(ValueError, match="duplicate tool: jobs_status"):
        built.extension(other)
    assert "example.org/other" not in built.extensions


def test_an_extension_cannot_take_the_name_of_a_resource_tool():
    extension = Extension("example.org/other")
    extension.tool(handler, name="mcp_resources_list")
    with pytest.raises(ValueError, match="reserved for the resource tool interface"):
        Registry("jobs", "1").extension(extension)
    Registry("jobs", "1", resource_tools=False).extension(extension)


def test_an_extension_tool_follows_the_rules_of_a_tool():
    extension = Extension("example.org/other")
    extension.tool(handler, name="one")
    with pytest.raises(ValueError, match="duplicate extension tool: one"):
        extension.tool(handler, name="one")
    with pytest.raises(ValueError):
        extension.tool(handler, name="not a valid name")

    scoped = Extension("example.org/scoped")
    scoped.tool(handler, name="guarded", scopes={"jobs:read"})
    with pytest.raises(TypeError, match="scopes were declared.*no auth="):
        Registry("jobs", "1").extension(scoped)


def test_the_registry_keeps_its_own_copy_of_the_tools():
    extension = jobs_extension()
    built = Registry("jobs", "1")
    built.extension(extension)
    extension.tools.clear()
    assert list(built.extensions[JOBS].tools) == ["jobs_status"]
    assert built.extension_tools["jobs_status"][0] == JOBS


def test_an_extension_serves_each_revision_without_a_lower_limit():
    spec = Extension("example.org/other").snapshot()
    assert spec.min_revision is None
    assert all(spec.serves(version) for version in ALL)
    limited = Extension("example.org/limited", min_revision="2025-11-25").snapshot()
    assert [version for version in ALL if limited.serves(version)] == ["2026-07-28", "2025-11-25"]
