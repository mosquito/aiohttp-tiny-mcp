"""A connection selects how it gets prompts: native, as resources, or as tools."""

from __future__ import annotations

import json

import pytest
from aiohttp import web
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Exchange, Icons, Registry, elicit
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.server.resource_tools import prompt_address
from aiohttp_tiny_mcp.testing import answering, pick, serving

pytestmark = pytest.mark.timeout(10)

MODERN = "2026-07-28"
ALL = [adapter.version for adapter in AdapterSet.default().adapters]
# The revisions that the HTTP client speaks over Streamable HTTP.
OVER_HTTP = [version for version in ALL if version != "2024-11-05"]
WITH_ICONS = {"2026-07-28", "2025-11-25"}


class Nothing(BaseModel):
    pass


class Review(BaseModel):
    language: str
    focus: str = "style"


def registry(**settings) -> Registry:
    built = Registry("prompts", "1", **settings)

    @built.prompt(icons=[Icons.CODE])
    async def review(args: Review) -> str:
        """Ask for a code review."""
        return f"Review this {args.language} code for {args.focus}."

    @built.prompt
    async def greeting(args: Nothing) -> str:
        """Say hello."""
        return "Hello."

    @built.resource("config://app")
    async def config(args: Nothing) -> str:
        return "config"

    return built


async def opened(url: str, version: str) -> Client:
    client = Client(url, pick(version))
    await client.__aenter__()
    if version != MODERN:
        await client.initialize()
    return client


def text_of(read) -> str:
    return json.loads(read.contents[0].text)["messages"][0]["content"]["text"]


# --- The native form is the default ------------------------------------------


@pytest.mark.parametrize("version", OVER_HTTP)
@pytest.mark.parametrize("option", ["", "?prompts=native"])
async def test_the_default_form_is_native(version, option):
    async with serving(registry()) as url:
        client = await opened(url + option, version)
        try:
            assert {prompt.name for prompt in await client.list_prompts()} == {"greeting", "review"}
            got = await client.get_prompt("review", {"language": "go"})
            assert got.messages[0].content.text == "Review this go code for style."
            assert [item.uri for item in await client.list_resources()] == ["config://app"]
            assert await client.list_resource_templates() == []
            assert not {tool.name for tool in await client.list_tools()}
        finally:
            await client.__aexit__(None, None, None)


# --- Prompts as resources ----------------------------------------------------


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_the_resource_form_gives_prompt_addresses(version):
    async with serving(registry()) as url:
        client = await opened(url + "?prompts=resource", version)
        try:
            resources = {item.uri: item for item in await client.list_resources()}
            assert set(resources) == {"config://app", "prompt://greeting"}
            assert resources["prompt://greeting"].description == "Say hello."
            (template,) = await client.list_resource_templates()
            assert template.uri_template == "prompt://review?language={language}&focus={focus}"
            assert template.description == (
                "Ask for a code review. Optional: focus; leave an optional pair out."
            )
            if version in WITH_ICONS:
                assert resources["prompt://greeting"].icons
                assert template.icons

            assert text_of(await client.read_resource("prompt://greeting")) == "Hello."
            full = await client.read_resource("prompt://review?language=go&focus=errors")
            assert text_of(full) == "Review this go code for errors."
            assert full.contents[0].mime_type == "application/json"
            # An optional argument is left out, and the order of the pairs is free.
            short = await client.read_resource("prompt://review?language=go")
            assert text_of(short) == "Review this go code for style."
            swapped = await client.read_resource("prompt://review?focus=speed&language=c%2B%2B")
            assert text_of(swapped) == "Review this c++ code for speed."
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_the_resource_form_alone_removes_the_native_prompts(version):
    async with serving(registry()) as url:
        client = await opened(url + "?prompts=resource", version)
        try:
            with pytest.raises(ClientError, match="native prompts are disabled") as refused:
                await client.request_method("prompts/list")
            assert refused.value.code == -32601
            with pytest.raises(ClientError, match="native prompts are disabled"):
                await client.request_method("prompts/get", {"name": "greeting"}, name="greeting")
        finally:
            await client.__aexit__(None, None, None)
        both = await opened(url + "?prompts=resource&prompts=native", version)
        try:
            assert len(await both.list_prompts()) == 2
            assert "prompt://greeting" in {item.uri for item in await both.list_resources()}
        finally:
            await both.__aexit__(None, None, None)


@pytest.mark.parametrize(
    ("option", "prompts", "resources", "tools"),
    [
        ("", True, True, False),
        ("?prompts=resource", False, True, False),
        ("?prompts=tool", False, True, True),
        ("?prompts=tool&prompts=native", True, True, True),
        ("?prompts=resource&resources=tool", False, False, True),
    ],
)
async def test_the_capabilities_follow_the_forms(option, prompts, resources, tools):
    async with serving(registry()) as url:
        for version in (MODERN, "2025-11-25"):
            async with Client(url + option, pick(version)) as client:
                found = (await client.initialize())["capabilities"]
                assert ("prompts" in found) is prompts, version
                assert ("resources" in found) is resources, version
                assert ("tools" in found) is tools, version


async def test_a_server_with_prompts_only_declares_resources_for_the_resource_form():
    built = Registry("prompts", "1")

    @built.prompt
    async def greeting(args: Nothing) -> str:
        return "Hello."

    async with serving(built) as url:
        async with Client(url + "?prompts=resource", pick(MODERN)) as client:
            assert "resources" in (await client.initialize())["capabilities"]
            assert text_of(await client.read_resource("prompt://greeting")) == "Hello."


@pytest.mark.parametrize(
    "address",
    [
        "prompt://missing",
        "prompt://review",
        "prompt://review?language=go&language=c",
        "prompt://review/extra?language=go",
        "prompt:///review?language=go",
    ],
)
async def test_a_wrong_prompt_address_is_refused(address):
    async with serving(registry()) as url:
        client = await opened(url + "?prompts=resource", MODERN)
        try:
            with pytest.raises(ClientError):
                await client.read_resource(address)
        finally:
            await client.__aexit__(None, None, None)


async def test_a_prompt_address_is_not_readable_without_the_resource_form():
    async with serving(registry()) as url:
        for option in ("", "?prompts=tool"):
            client = await opened(url + option, MODERN)
            try:
                with pytest.raises(ClientError, match="resource not found"):
                    await client.read_resource("prompt://greeting")
            finally:
                await client.__aexit__(None, None, None)


def test_an_address_gives_the_name_and_the_arguments():
    assert prompt_address("prompt://greeting") == ("greeting", {})
    assert prompt_address("prompt://review?language=go&focus=") == (
        "review",
        {"language": "go", "focus": ""},
    )
    assert prompt_address("prompt://a%20b?text=one%20two%26three") == (
        "a b",
        {"text": "one two&three"},
    )


# --- Prompts through the resource tools --------------------------------------


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_the_resource_tools_list_prompts_only_with_the_resource_form(version):
    async with serving(registry()) as url:
        without = await opened(url + "?resources=tool", version)
        try:
            listed = await without.call_tool("mcp_resources_list", {})
            items = json.loads(listed.content[0].text)["items"]
            assert [item.get("uri") or item.get("uriTemplate") for item in items] == [
                "config://app"
            ]
        finally:
            await without.__aexit__(None, None, None)
        client = await opened(url + "?resources=tool&prompts=resource", version)
        try:
            listed = await client.call_tool("mcp_resources_list", {})
            items = json.loads(listed.content[0].text)["items"]
            assert [item.get("uri") or item.get("uriTemplate") for item in items] == [
                "config://app",
                "prompt://greeting",
                "prompt://review?language={language}&focus={focus}",
            ]
            read = await client.call_tool(
                "mcp_resources_read", {"uri": "prompt://review?language=go"}
            )
            body = json.loads(read.content[0].text)
            assert body["messages"][0]["content"]["text"] == "Review this go code for style."
        finally:
            await client.__aexit__(None, None, None)


# --- Prompts as tools --------------------------------------------------------


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_the_tool_form_gives_the_prompt_tools(version):
    async with serving(registry()) as url:
        client = await opened(url + "?prompts=tool", version)
        try:
            tools = {tool.name: tool for tool in await client.list_tools()}
            assert set(tools) == {"mcp_prompts_list", "mcp_prompts_get"}
            assert tools["mcp_prompts_list"].annotations == {"readOnlyHint": True}
            if version in WITH_ICONS:
                assert tools["mcp_prompts_list"].icons
                assert tools["mcp_prompts_get"].icons

            listed = json.loads((await client.call_tool("mcp_prompts_list", {})).content[0].text)
            assert listed == {
                "items": [
                    {"name": "greeting", "description": "Say hello.", "arguments": []},
                    {
                        "name": "review",
                        "description": "Ask for a code review.",
                        "arguments": [
                            {"name": "language", "required": True},
                            {"name": "focus", "required": False},
                        ],
                    },
                ]
            }
            filtered = await client.call_tool("mcp_prompts_list", {"query": "REV"})
            assert [item["name"] for item in json.loads(filtered.content[0].text)["items"]] == [
                "review"
            ]

            got = await client.call_tool(
                "mcp_prompts_get", {"name": "review", "arguments": {"language": "go"}}
            )
            assert got.is_error is False
            body = json.loads(got.content[0].text)
            assert body["messages"][0]["content"]["text"] == "Review this go code for style."
            plain = await client.call_tool("mcp_prompts_get", {"name": "greeting"})
            assert json.loads(plain.content[0].text)["messages"][0]["content"]["text"] == "Hello."

            for arguments in ({"name": "missing"}, {"name": "review"}):
                failed = await client.call_tool("mcp_prompts_get", arguments)
                assert failed.is_error is True
            with pytest.raises(ClientError, match="native prompts are disabled"):
                await client.request_method("prompts/list")
        finally:
            await client.__aexit__(None, None, None)


async def test_the_prompt_tool_pages_its_list():
    async with serving(registry(page_size=1)) as url:
        client = await opened(url + "?prompts=tool", "2025-11-25")
        try:
            first = json.loads((await client.call_tool("mcp_prompts_list", {})).content[0].text)
            assert [item["name"] for item in first["items"]] == ["greeting"]
            second = json.loads(
                (await client.call_tool("mcp_prompts_list", {"cursor": first["nextCursor"]}))
                .content[0]
                .text
            )
            assert [item["name"] for item in second["items"]] == ["review"]
            assert "nextCursor" not in second
        finally:
            await client.__aexit__(None, None, None)


class Topic(BaseModel):
    name: str


@pytest.mark.parametrize("version", OVER_HTTP)
@pytest.mark.parametrize(
    ("option", "tool", "arguments"),
    [
        ("?prompts=tool", "mcp_prompts_get", {"name": "topic"}),
        ("?prompts=resource&resources=tool", "mcp_resources_read", {"uri": "prompt://topic"}),
    ],
)
async def test_a_prompt_that_asks_gets_its_answer_through_a_tool(version, option, tool, arguments):
    built = Registry("prompts", "1")

    @built.prompt
    async def topic(args: Nothing, ex: Exchange) -> str:
        answer = await ex.ask("topic", elicit("Choose a topic", Topic.model_json_schema()))
        return f"Review {answer.content['name']}"

    async with serving(built) as url:
        async with Client(
            url + option, pick(version), on_ask=answering({"topic": {"name": "Python"}})
        ) as client:
            await client.initialize()
            got = await client.call_tool(tool, arguments)
            assert got.is_error is False
            body = json.loads(got.content[0].text)
            assert body["messages"][0]["content"]["text"] == "Review Python"


# --- The option --------------------------------------------------------------


@pytest.mark.parametrize("option", ["?prompts=bogus", "?prompts=", "?prompts=tool&prompts=other"])
async def test_an_unknown_value_is_refused(option):
    async with serving(registry()) as url:
        async with Client(url + option, pick(MODERN)) as client:
            with pytest.raises(ClientError) as refused:
                await client.request_method("tools/list")
            assert refused.value.data == {"status": 400}


async def test_without_the_compatibility_tools_the_option_has_no_effect():
    built = registry(resource_tools=False)

    async def mine(args: Nothing) -> str:
        return "mine"

    built.tool(mine, name="mcp_prompts_get")
    built.resource("prompt://own", mine)
    async with serving(built) as url:
        client = await opened(url + "?prompts=tool&prompts=resource", MODERN)
        try:
            assert len(await client.list_prompts()) == 2
            assert {tool.name for tool in await client.list_tools()} == {"mcp_prompts_get"}
            assert {item.uri for item in await client.list_resources()} == {
                "config://app",
                "prompt://own",
            }
        finally:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("name", ["mcp_prompts_list", "mcp_prompts_get"])
def test_the_names_of_the_prompt_tools_are_reserved(name):
    async def handler(args: Nothing) -> str:
        return "mine"

    with pytest.raises(ValueError, match="reserved for the prompt tool interface"):
        Registry("prompts", "1").tool(handler, name=name)


def test_the_prompt_scheme_is_reserved():
    async def handler(args: Nothing) -> str:
        return "mine"

    with pytest.raises(ValueError, match="reserved scheme prompt:"):
        Registry("prompts", "1").resource("prompt://own", handler)


async def test_the_sse_transport_carries_the_option_to_its_post_address():
    from aiohttp.test_utils import TestClient, TestServer

    from aiohttp_tiny_mcp.server.sse import SseEndpoint

    app = web.Application()
    SseEndpoint(registry()).setup(app)
    async with TestClient(TestServer(app)) as http:
        async with http.get("/sse?prompts=tool&prompts=native") as stream:
            assert stream.status == 200
            line = b""
            while not line.startswith(b"data:"):
                line = await stream.content.readline()
            address = line.decode().removeprefix("data:").strip()
            assert "prompts=tool" in address
            assert "prompts=native" in address
        async with http.get("/sse?prompts=bogus") as refused:
            assert refused.status == 400
