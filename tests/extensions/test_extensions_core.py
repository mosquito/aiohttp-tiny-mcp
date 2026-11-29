"""The `extensions` option selects the form in which a connection gets extensions."""

import json
import sys
from urllib.parse import quote

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Extension, Registry
from aiohttp_tiny_mcp.client.stdio import StdioClient
from aiohttp_tiny_mcp.extensions.skills import SKILLS_EXTENSION, Skills
from aiohttp_tiny_mcp.server.caching import CacheHint
from aiohttp_tiny_mcp.testing import pick, serving

MODERN = "2026-07-28"
OLDER = "2025-11-25"
PREFIX = "mcp-extensions://example.org/manual/"
DECLARED = "manual://start.md"
ALIAS = PREFIX + "start.md"
CACHED = ("resources/list", "resources/templates/list", "resources/read")


class Nothing(BaseModel):
    pass


class Lookup(BaseModel):
    name: str


def manual(*, with_file: bool = True) -> Registry:
    registry = Registry(
        "manual",
        "1",
        cache_hints={method: CacheHint(cache_ttl=60, scope="public") for method in CACHED},
    )
    extension = Extension("example.org/manual")

    if with_file:

        @extension.resource(DECLARED, mime_type="text/markdown")
        async def start(args: Nothing) -> str:
            return "# Start\n"

    @extension.method("manual/lookup")
    async def lookup(args: Lookup) -> dict:
        return {"entry": {"name": args.name, "uri": DECLARED}}

    registry.extension(extension)
    return registry


async def catalogue(client: Client) -> tuple[set[str], set[str]]:
    listing = await client.request_method("resources/list")
    templates = await client.request_method("resources/templates/list")
    return (
        {item["uri"] for item in listing["resources"]},
        {item["uriTemplate"] for item in templates["resourceTemplates"]},
    )


async def test_core_gives_a_modern_client_the_catalogue_of_an_older_revision():
    async with serving(manual()) as url:
        async with Client(url, pick(OLDER)) as older:
            await older.initialize()
            expected = await catalogue(older)
        async with Client(url + "?extensions=core", pick(MODERN)) as client:
            assert await catalogue(client) == expected
    assert expected == (
        {ALIAS, PREFIX + "manifest.json"},
        {PREFIX + "manual/lookup?params={params}"},
    )


@pytest.mark.parametrize("query", ["", "?extensions=native"])
async def test_native_is_the_default_on_a_modern_revision(query):
    async with serving(manual()) as url, Client(url + query, pick(MODERN)) as client:
        assert await catalogue(client) == ({DECLARED}, set())
        with pytest.raises(ClientError):
            await client.read_resource(ALIAS)
        with pytest.raises(ClientError):
            await client.read_resource(PREFIX + "manifest.json")


async def test_core_reads_the_alias_the_manifest_and_a_method_route():
    async with serving(manual()) as url:
        async with Client(url + "?extensions=core", pick(MODERN)) as client:
            assert (await client.read_resource(ALIAS)).contents[0].text == "# Start\n"
            manifest = await client.read_resource(PREFIX + "manifest.json")
            assert set(json.loads(manifest.contents[0].text)["methodResources"]) == {
                "manual/lookup"
            }
            params = quote(json.dumps({"name": "deploy"}), safe="")
            found = await client.read_resource(PREFIX + "manual/lookup?params=" + params)
            assert json.loads(found.contents[0].text) == {"entry": {"name": "deploy", "uri": ALIAS}}


async def test_core_keeps_the_declared_address_readable_and_the_method_callable():
    async with serving(manual()) as url:
        async with Client(url + "?extensions=core", pick(MODERN)) as client:
            assert (await client.read_resource(DECLARED)).contents[0].text == "# Start\n"
            result = await client.request_method("manual/lookup", {"name": "deploy"})
            assert result["entry"] == {"name": "deploy", "uri": DECLARED}


async def test_core_keeps_the_cache_hints_of_the_registry():
    async with serving(manual()) as url:
        async with Client(url + "?extensions=core", pick(MODERN)) as client:
            for method in ("resources/list", "resources/templates/list"):
                result = await client.request_method(method)
                assert (result["ttlMs"], result["cacheScope"]) == (60_000, "public")
            file = await client.read_resource(ALIAS)
            assert (file.ttl_ms, file.cache_scope) == (60_000, "public")


async def test_core_declares_resources_for_an_extension_that_has_only_methods():
    async with serving(manual(with_file=False)) as url:
        async with Client(url, pick(MODERN)) as client:
            assert "resources" not in (await client.initialize())["capabilities"]
        async with Client(url + "?extensions=core", pick(MODERN)) as client:
            capabilities = (await client.initialize())["capabilities"]
            assert capabilities["resources"] == {"listChanged": True, "subscribe": True}
            assert (await catalogue(client))[0] == {PREFIX + "manifest.json"}


@pytest.mark.parametrize("mode", ["native", "core"])
async def test_the_option_changes_nothing_on_an_older_revision(mode):
    async with serving(manual()) as url:
        async with Client(url, pick(OLDER)) as plain:
            await plain.initialize()
            expected = await catalogue(plain)
        async with Client(url + "?extensions=" + mode, pick(OLDER)) as client:
            await client.initialize()
            assert await catalogue(client) == expected
            with pytest.raises(ClientError):
                await client.read_resource(DECLARED)


async def test_core_lists_the_same_addresses_through_the_resource_tools():
    async with serving(manual()) as url:
        async with Client(url + "?extensions=core&resources=tool", pick(MODERN)) as client:
            listed = await client.call_tool("mcp_resources_list", {})
            items = json.loads(listed.content[0].text)["items"]
            assert {item.get("uri") or item.get("uriTemplate") for item in items} == {
                ALIAS,
                PREFIX + "manifest.json",
                PREFIX + "manual/lookup?params={params}",
            }
            result = await client.call_tool("mcp_resources_read", {"uri": ALIAS})
            assert json.loads(result.content[0].text)["contents"][0]["text"] == "# Start\n"


async def test_an_unknown_value_is_refused():
    async with serving(manual()) as url:
        async with Client(url + "?extensions=tool", pick(MODERN)) as client:
            with pytest.raises(ClientError):
                await client.request_method("resources/list")


async def test_core_publishes_the_skills_catalogue_as_resources(tmp_path):
    directory = tmp_path / "deploy"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: Deploy a release.\n---\nCheck the release.\n"
    )
    registry = Registry("skills", "1")
    registry.extension(Skills.from_directory(tmp_path))
    prefix = f"mcp-extensions://{SKILLS_EXTENSION}/"
    async with serving(registry) as url:
        async with Client(url + "?extensions=core", pick(MODERN)) as client:
            fixed, templates = await catalogue(client)
            assert fixed == {
                prefix + "manifest.json",
                prefix + "skills/list",
                prefix + "deploy/SKILL.md",
            }
            assert templates == {
                prefix + "skills/list?params={params}",
                prefix + "skills/get?params={params}",
            }
            listing = await client.read_resource(prefix + "skills/list")
            skills = json.loads(listing.contents[0].text)["skills"]
            assert [skill["uri"] for skill in skills] == [prefix + "deploy/SKILL.md"]
            file = await client.read_resource("skill://deploy/SKILL.md")
            assert file.contents[0].text.endswith("Check the release.\n")


@pytest.mark.parametrize("extensions", [None, "native", "core"])
async def test_run_stdio_selects_the_form_of_the_extensions(tmp_path, extensions):
    script = tmp_path / "stdio_extensions.py"
    script.write_text(
        f"""import asyncio
from pydantic import BaseModel
from aiohttp_tiny_mcp import Extension, Registry, run_stdio

class Empty(BaseModel):
    pass

extension = Extension("example.org/manual")

@extension.resource("manual://start.md")
async def start(args: Empty) -> str:
    return "start"

registry = Registry("test", "1")
registry.extension(extension)
asyncio.run(run_stdio(registry, extensions={extensions!r}))
"""
    )
    async with StdioClient.spawn(sys.executable, str(script), adapter=pick(MODERN)) as client:
        listed = {item.uri for item in await client.list_resources()}
        if extensions == "core":
            assert listed == {ALIAS, PREFIX + "manifest.json"}
        else:
            assert listed == {DECLARED}
        assert (await client.read_resource(DECLARED)).contents[0].text == "start"


async def test_core_lets_the_resource_tools_find_skills_behind_a_template():
    registry = Registry("live", "1")
    extension = Extension(SKILLS_EXTENSION)

    @extension.resource("skill://{name}/SKILL.md")
    async def read(args: Lookup) -> str:
        return f"Instructions for {args.name}"

    @extension.method("skills/list")
    async def listing(args: Nothing) -> dict:
        return {"skills": [{"uri": "skill://deploy/SKILL.md"}]}

    registry.extension(extension)
    prefix = f"mcp-extensions://{SKILLS_EXTENSION}/"
    async with serving(registry) as url:
        async with Client(url + "?extensions=core&resources=tool", pick(MODERN)) as client:
            listed = await client.call_tool("mcp_resources_list", {})
            items = json.loads(listed.content[0].text)["items"]
            assert {"uri": prefix + "skills/list"} in [{"uri": item.get("uri")} for item in items]
            found = await client.call_tool("mcp_resources_read", {"uri": prefix + "skills/list"})
            entries = json.loads(json.loads(found.content[0].text)["contents"][0]["text"])
            uri = entries["skills"][0]["uri"]
            assert uri == prefix + "deploy/SKILL.md"
            result = await client.call_tool("mcp_resources_read", {"uri": uri})
            text = json.loads(result.content[0].text)["contents"][0]["text"]
            assert text == "Instructions for deploy"
